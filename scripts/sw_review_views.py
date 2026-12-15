"""审查截图的视角、缩放到组件、隐藏其余组件，以及截图前后的状态保存与恢复（issue #35）。

本模块不依赖 pywin32，导入时也不导入 sw_review：COM 对象一律按“属性或方法都可能”的方式读取，
没在真机验证过的调用都集中在 ``ViewOps`` 的默认实现里，测试时可整体替换。

截图会动的状态有三类，截完（含中途抛错）一律恢复，恢复不了的要写进返回值，不能静默：
    1. 视图方向、缩放、平移：ModelView.Orientation3 / Scale2 / Translation3；
    2. 组件显隐：IComponent2.Visible（只在 hide_others 时改）；
    3. 用户偏好：``GUARDED_PREFERENCES`` 里的几项（截图本身不改，防着别处改了没还原）。
"""
from __future__ import annotations

import difflib
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# 截图前后核对的用户偏好：(编号, 类型)。691 = 3D Interconnect，220 = 按零件导入多实体，579 = 中性装配结构映射，
# 编号来源见 sw_step_bodies.IMPORT_OPTIONS。截图本身不会改它们；若以后截图流程要改别的偏好，在这里追加一行。
GUARDED_PREFERENCES: Tuple[Tuple[int, str], ...] = ((691, "toggle"), (220, "toggle"), (579, "int"))

SW_DOC_ASSEMBLY = 2
SW_COMPONENT_HIDDEN = 0
SW_COMPONENT_VISIBLE = 1
CANDIDATE_LIMIT = 5
_NUMBER_TOL = 1e-6


def _member(obj: Any, name: str, *args: Any) -> Any:
    """读取 COM 成员：dynamic.Dispatch 下同一成员可能是属性也可能是方法。"""
    member = getattr(obj, name)
    if args:
        return member(*args)
    if not callable(member):
        return member
    try:
        return member()
    except Exception as exc:  # 属性被当成方法调用时 pywin32 报 Member not found
        message = str(exc)
        if "-2147352573" in message or "Member not found" in message or "找不到成员" in message:
            return member
        raise


def _empty_dispatch() -> Any:
    """空的 IDispatch 参数（SelectData 传 None 会 Type mismatch）；延迟导入，离线测试不需要 pywin32。"""
    from scripts.sw_component_state import _empty_dispatch as make  # noqa: PLC0415
    return make()


def _numbers(value: Any) -> Optional[List[float]]:
    """把 COM 返回的数组 / 元组转成浮点列表；不是序列返回 None。"""
    if value is None or isinstance(value, (str, bytes)):
        return None
    try:
        return [float(v) for v in value]
    except TypeError:
        return None


def _same_numbers(first: Sequence[float], second: Sequence[float]) -> bool:
    return len(first) == len(second) and all(
        math.isclose(a, b, rel_tol=_NUMBER_TOL, abs_tol=_NUMBER_TOL) for a, b in zip(first, second)
    )


def _make_math(sw: Any, method: str, values: Sequence[float]) -> Any:
    """用 MathUtility 按数组新建 MathTransform / MathVector。

    真机待验证：带参方法要 _FlagAsMethod，参数用 SAFEARRAY(double)（做法同 sw_assembly.create_math_transform）。
    """
    import pythoncom  # noqa: PLC0415  仅真机路径需要
    from win32com.client import VARIANT  # noqa: PLC0415
    utility = _member(sw, "GetMathUtility")
    if hasattr(utility, "_FlagAsMethod"):
        utility._FlagAsMethod(method)
    made = getattr(utility, method)(VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, tuple(float(v) for v in values)))
    if made is None:
        raise RuntimeError(f"MathUtility.{method} 返回空")
    return made


@dataclass
class ViewOps:
    """会读写 SolidWorks 状态的 COM 调用；默认实现真机待验证，测试里整体替换。"""

    # 读视图状态：返回 {"orientation_data": [16 个数], "scale": float, "translation_data": [3 个数]}，
    # 都是复制出来的数，不留 COM 对象（它们可能是活对象）；取不到活动视图返回 None，某项读不到抛错。
    # 真机待验证：IModelDoc2.ActiveView 的 Orientation3（MathTransform）/ Scale2 / Translation3（MathVector），
    # 两个对象都读 ArrayData
    read_view: Callable[[Any], Optional[Dict[str, Any]]] = None  # type: ignore[assignment]
    # 写回视图状态：(sw, model, state)。sw.GetMathUtility() 的 CreateTransform / CreateVector 重建后，
    # 按 Orientation3 → Scale2 → Translation3 的顺序写（318 真机确认，顺序反了平移会被缩放带偏）
    write_view: Callable[[Any, Any, Dict[str, Any]], None] = None  # type: ignore[assignment]
    # 偏好读写：kind 是 "toggle" 或 "int"。真机待验证：ISldWorks.Get/SetUserPreferenceToggle / IntegerValue
    read_preference: Callable[[Any, int, str], Any] = None  # type: ignore[assignment]
    write_preference: Callable[[Any, int, str, Any], None] = None  # type: ignore[assignment]
    # 选中一组组件。真机待验证：IComponent2.Select4(append, 空 Dispatch, False)，失败再试 Extension.SelectByID2
    select_components: Callable[[Any, Sequence[Any]], None] = None  # type: ignore[assignment]
    # 缩放到选中。真机待验证：IModelDoc2.ViewZoomToSelection
    zoom_to_selection: Callable[[Any], None] = None  # type: ignore[assignment]
    # 写组件显隐：直接写 IComponent2.Visible（318 真机确认，见 sw_component_state）
    set_visible: Callable[[Any, bool], None] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.read_view is None:
            def read_view(model: Any) -> Optional[Dict[str, Any]]:
                view = getattr(model, "ActiveView", None)
                if view is None:
                    return None
                state: Dict[str, Any] = {}
                for key, member, size in (("orientation_data", "Orientation3", 16), ("translation_data", "Translation3", 3)):
                    try:
                        obj = _member(view, member)
                        data = _numbers(_member(obj, "ArrayData")) if obj is not None else None
                    except Exception:
                        data = None
                    if data is None or len(data) != size:
                        raise RuntimeError(f"读不到 {member} 的 ArrayData")
                    state[key] = data
                state["scale"] = float(_member(view, "Scale2"))
                return state
            self.read_view = read_view
        if self.write_view is None:
            def write_view(sw: Any, model: Any, state: Dict[str, Any]) -> None:
                view = model.ActiveView
                # 顺序要紧：写 Scale2 会改动当前平移（318 实测，先平移后缩放时回读的平移 = 原值 × 缩放），
                # 所以先方向、再缩放、最后平移
                view.Orientation3 = _make_math(sw, "CreateTransform", state["orientation_data"])
                view.Scale2 = state["scale"]
                view.Translation3 = _make_math(sw, "CreateVector", state["translation_data"])
            self.write_view = write_view
        if self.read_preference is None:
            def read_preference(sw: Any, preference: int, kind: str) -> Any:
                if kind == "toggle":
                    return bool(sw.GetUserPreferenceToggle(preference))
                return int(sw.GetUserPreferenceIntegerValue(preference))
            self.read_preference = read_preference
        if self.write_preference is None:
            def write_preference(sw: Any, preference: int, kind: str, value: Any) -> None:
                if kind == "toggle":
                    sw.SetUserPreferenceToggle(preference, bool(value))
                else:
                    sw.SetUserPreferenceIntegerValue(preference, int(value))
            self.write_preference = write_preference
        if self.select_components is None:
            def select_components(model: Any, components: Sequence[Any]) -> None:
                model.ClearSelection2(True)
                for index, comp in enumerate(components):
                    append = index > 0
                    if bool(comp.Select4(append, _empty_dispatch(), False)):
                        continue
                    name = _member(comp, "Name2")
                    if not bool(model.Extension.SelectByID2(name, "COMPONENT", 0, 0, 0, append, 0, _empty_dispatch(), 0)):
                        raise RuntimeError(f"无法选中组件: {name}")
            self.select_components = select_components
        if self.zoom_to_selection is None:
            self.zoom_to_selection = lambda model: _member(model, "ViewZoomToSelection")
        if self.set_visible is None:
            def set_visible(comp: Any, visible: bool) -> None:
                comp.Visible = SW_COMPONENT_VISIBLE if visible else SW_COMPONENT_HIDDEN
            self.set_visible = set_visible


def top_level_name(name: str) -> str:
    """嵌套组件名里的顶层组件名（``SUB-1/K-1`` → ``SUB-1``）。"""
    return str(name).split("/", 1)[0]


def _all_components(model: Any, top_level_only: bool) -> List[Any]:
    return list(_member(model, "GetComponents", top_level_only) or [])


def resolve_components(model: Any, names: Sequence[str]) -> List[Tuple[str, Any]]:
    """按名字找组件（含子装配体内的），返回 [(实际名, 组件)]。

    先精确匹配，再不区分大小写；找不到的名字一并报错，附最近的几个候选名。
    """
    if int(_member(model, "GetType")) != SW_DOC_ASSEMBLY:
        raise RuntimeError("zoom_to_components / hide_others 只支持装配体")
    comps = _all_components(model, False)
    by_name = {str(_member(c, "Name2")): c for c in comps}
    lowered: Dict[str, List[str]] = {}
    for actual in by_name:
        lowered.setdefault(actual.lower(), []).append(actual)
    resolved: List[Tuple[str, Any]] = []
    problems: List[str] = []
    for name in names:
        if name in by_name:
            resolved.append((name, by_name[name]))
            continue
        same = lowered.get(name.lower(), [])
        if len(same) == 1:
            resolved.append((same[0], by_name[same[0]]))
            continue
        if len(same) > 1:
            problems.append(f"组件名 {name!r} 有多个同名候选：{'、'.join(same[:CANDIDATE_LIMIT])}")
            continue
        pool = list(by_name)
        near = [n for n in pool if name.lower() in n.lower() or n.lower() in name.lower()]
        near += [n for n in difflib.get_close_matches(name, pool, n=CANDIDATE_LIMIT, cutoff=0.3) if n not in near]
        problems.append(f"未找到组件 {name!r}，最近的候选: {'、'.join(near[:CANDIDATE_LIMIT]) or '无'}")
    if problems:
        raise RuntimeError("；".join(problems))
    seen = set()
    unique = []
    for actual, comp in resolved:
        if actual not in seen:
            seen.add(actual)
            unique.append((actual, comp))
    return unique


@dataclass
class ReviewStateGuard:
    """截图前记下视图、显隐、偏好；``restore`` 一律尝试全部恢复并回读核对，返回每一项的结果。"""

    sw: Any
    model: Any
    ops: ViewOps
    view: Optional[Dict[str, Any]] = None
    view_error: Optional[str] = None
    preferences: Dict[int, Tuple[str, Any]] = field(default_factory=dict)
    pref_errors: Dict[int, str] = field(default_factory=dict)
    visibility: List[Tuple[str, Any, int]] = field(default_factory=list)
    save_flag_before: Optional[bool] = None

    def _save_flag(self) -> Optional[bool]:
        """文档是否有未保存修改（GetSaveFlag）；读不到返回 None。真机待验证：属性或方法形态。"""
        try:
            return bool(_member(self.model, "GetSaveFlag"))
        except Exception:
            return None

    def snapshot(self) -> None:
        self.save_flag_before = self._save_flag()
        try:
            self.view = self.ops.read_view(self.model)
            if self.view is None:
                self.view_error = "读不到活动视图"
        except Exception as exc:  # 读不到也要继续截图，但恢复时要报“没恢复”
            self.view_error = f"读视图状态失败: {exc}"
        for preference, kind in GUARDED_PREFERENCES:
            try:
                self.preferences[preference] = (kind, self.ops.read_preference(self.sw, preference, kind))
            except Exception as exc:
                self.pref_errors[preference] = f"读取失败: {exc}"

    def hide_all_except(self, keep_top_level: Sequence[str]) -> List[str]:
        """隐藏 keep_top_level 之外的顶层组件，先记下各自原来的显隐；返回被隐藏的组件名。"""
        keep = set(keep_top_level)
        hidden: List[str] = []
        for comp in _all_components(self.model, True):
            name = str(_member(comp, "Name2"))
            if name in keep:
                continue
            original = int(_member(comp, "Visible"))
            # 先记再改：中途抛错时 restore 也知道要还原它
            self.visibility.append((name, comp, original))
            if original != SW_COMPONENT_HIDDEN:
                self.ops.set_visible(comp, False)
                hidden.append(name)
        return hidden

    def restore(self) -> Dict[str, Any]:
        """恢复并回读；返回 {"view": ..., "visibility": ..., "preferences": ..., "failures": [...]}。"""
        failures: List[str] = []
        result: Dict[str, Any] = {}

        # 显隐
        bad = []
        for name, comp, original in self.visibility:
            try:
                if int(_member(comp, "Visible")) != original:
                    self.ops.set_visible(comp, original != SW_COMPONENT_HIDDEN)
                if int(_member(comp, "Visible")) != original:
                    bad.append(name)
            except Exception as exc:
                bad.append(f"{name}（{exc}）")
        if bad:
            failures.append("组件显隐未恢复: " + "、".join(bad))
        result["visibility"] = ("failed" if bad else "restored") if self.visibility else "unchanged"

        # 偏好
        pref_report: Dict[str, str] = {}
        for preference, (kind, original) in self.preferences.items():
            try:
                if self.ops.read_preference(self.sw, preference, kind) != original:
                    self.ops.write_preference(self.sw, preference, kind, original)
                    if self.ops.read_preference(self.sw, preference, kind) != original:
                        raise RuntimeError("回读与原值不符")
                    pref_report[str(preference)] = "restored"
                else:
                    pref_report[str(preference)] = "unchanged"
            except Exception as exc:
                pref_report[str(preference)] = "failed"
                failures.append(f"用户偏好 {preference} 未恢复: {exc}")
        for preference, message in self.pref_errors.items():
            pref_report[str(preference)] = "failed"
            failures.append(f"用户偏好 {preference} 无法确认是否已恢复: {message}")
        result["preferences"] = pref_report

        # 视图
        if self.view is None:
            result["view"] = "failed"
            failures.append(f"视图方向和缩放未恢复: {self.view_error or '没有记下原状态'}")
        else:
            try:
                self.ops.write_view(self.sw, self.model, self.view)
                _member(self.model, "GraphicsRedraw2")
                now = self.ops.read_view(self.model) or {}
                # 回读缺项一律算不一致，不能跳过核对
                same = (
                    now.get("scale") is not None
                    and math.isclose(now["scale"], self.view["scale"], rel_tol=_NUMBER_TOL, abs_tol=_NUMBER_TOL)
                    and _same_numbers(now.get("orientation_data") or [], self.view["orientation_data"])
                    and _same_numbers(now.get("translation_data") or [], self.view["translation_data"])
                )
                if not same:
                    raise RuntimeError("回读的方向、缩放或平移与原值不符")
                result["view"] = "restored"
            except Exception as exc:
                result["view"] = "failed"
                failures.append(f"视图方向和缩放未恢复: {exc}")
        result["save_flag"] = {"before": self.save_flag_before, "after": self._save_flag()}
        result["failures"] = failures
        return result


def validate_views(model: Any, views: Sequence[str]) -> None:
    """views 里的名字必须是标准视角或模型里的命名视图，否则在动任何状态之前报错并列出可用名字。"""
    from scripts import sw_review  # noqa: PLC0415

    try:
        named = [str(n) for n in (_member(model, "GetModelViewNames") or [])]
    except Exception:
        named = []
    standard = list(sw_review.STANDARD_VIEWS)
    bad = [v for v in views if v.lower() not in sw_review.STANDARD_VIEWS and v not in named]
    if bad:
        raise RuntimeError(
            f"未知视角 {'、'.join(repr(v) for v in bad)}。标准视角: {'、'.join(standard)}；"
            f"命名视图: {'、'.join(named[:20]) or '无'}")


def make_preview_saver(views: Optional[Sequence[str]], targets: Sequence[Any], width: Optional[int],
                       height: Optional[int], ops: ViewOps) -> Callable[[Any, Any, str], List[str]]:
    """生成给 ``sw_review.run_review(preview_saver=...)`` 用的截图函数。

    targets 非空：每个视角先摆好方向，再选中这些组件并 ViewZoomToSelection，不做缩放到适合窗口。
    """
    from scripts import sw_review  # noqa: PLC0415  延迟导入：sw_review 导入时要 pywin32 依赖检查

    requested_views = list(views) if views else []
    zoom_fn = None
    if targets:
        def zoom_fn(model: Any) -> None:
            ops.select_components(model, list(targets))
            ops.zoom_to_selection(model)

    def saver(model: Any, output_dir: Any, basename: str, budget: Any = None,
              views: Optional[Sequence[str]] = None, size: Optional[Sequence[int]] = None) -> List[str]:
        # 只有大件降级时 build_review_report 才传 views / size：视角取自己请求的与之交集（没有交集留第一个），
        # 分辨率取较小值；没降级就完全按创建 saver 时的参数。
        use_views = requested_views
        if views is not None:
            use_views = [v for v in requested_views if v in views] or (requested_views[:1] or list(views))
        use_w, use_h = width or 1600, height or 1000
        if size:
            use_w, use_h = min(use_w, size[0]), min(use_h, size[1])
        return sw_review.save_review_previews(
            model, output_dir, basename=basename, views=use_views or None,
            width=use_w, height=use_h, zoom_fn=zoom_fn, budget=budget,
        )

    return saver


def run_review_with_state_guard(
    sw: Any,
    model: Any,
    output_dir: Any,
    basename: str,
    *,
    views: Optional[Sequence[str]] = None,
    zoom_to_components: Sequence[str] = (),
    hide_others: bool = False,
    image_width: Optional[int] = None,
    image_height: Optional[int] = None,
    ops: Optional[ViewOps] = None,
    run_review: Optional[Callable[..., Any]] = None,
    budget: Any = None,
) -> Dict[str, Any]:
    """跑审查并在前后保存 / 恢复视图、显隐、偏好。

    返回 {"report", "report_path", "restore", "zoomed_components", "hidden_components"}；
    审查中抛错时恢复照做，恢复失败的项追加在异常信息里再抛出。
    """
    ops = ops or ViewOps()
    if run_review is None:
        from scripts import sw_review  # noqa: PLC0415
        run_review = sw_review.run_review

    # 先校验视角、解析名字：不对就在动任何状态之前报错
    if views:
        validate_views(model, views)
    resolved = resolve_components(model, zoom_to_components) if zoom_to_components else []
    targets = [comp for _name, comp in resolved]

    guard = ReviewStateGuard(sw, model, ops)
    guard.snapshot()
    hidden: List[str] = []
    try:
        if hide_others:
            hidden = guard.hide_all_except({top_level_name(name) for name, _ in resolved})
        saver = make_preview_saver(views, targets, image_width, image_height, ops)
        extra = {"budget": budget} if budget is not None else {}
        if views:
            # 按用户请求的视角判断降级，返回的 degraded 才和实际导出的一致，进度分母也对
            extra["views"] = list(views)
        if image_width or image_height:
            extra["preview_size"] = (image_width or 1600, image_height or 1000)
        report, report_path = run_review(model, output_dir, basename=basename, preview_saver=saver, **extra)
    except Exception as exc:
        restore = guard.restore()
        if restore["failures"]:
            raise RuntimeError(f"{exc}（另有未恢复项: {'；'.join(restore['failures'])}）") from exc
        raise
    restore = guard.restore()
    return {
        "report": report,
        "report_path": report_path,
        "restore": restore,
        "zoomed_components": [name for name, _ in resolved],
        "hidden_components": hidden,
    }
