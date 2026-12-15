"""装配体组件状态：列出组件、改显隐 / 压缩 / 位置（issue #7）。

本模块不依赖 pywin32，COM 对象一律按“属性或方法都可能”的方式读取；
凡未在真机验证过的 COM 调用都集中在 ``ComponentOps`` 的默认实现里，测试时可整体替换。
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

# 平移容差（mm）与旋转容差（矩阵元素绝对误差）
TRANSLATION_TOL_MM = 1e-3
ROTATION_TOL = 1e-6

# swComponentSuppressionState_e：真机待验证
SW_COMPONENT_SUPPRESSED = 0
SW_COMPONENT_FULLY_RESOLVED = 2
# swComponentVisibilityState_e（318 真机确认：隐藏后 Visible 读回 0，显示后读回 1）
SW_COMPONENT_HIDDEN = 0
SW_COMPONENT_VISIBLE = 1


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


def _opt_member(obj: Any, name: str, default: Any = None) -> Any:
    """读取可能不存在的成员；缺失返回默认值。"""
    try:
        return _member(obj, name)
    except AttributeError:
        return default


def _empty_dispatch() -> Any:
    """空的 IDispatch 参数。直接传 None 时 Select4 报 Type mismatch（issue #40，318 真机确认）。

    与 sw_connect.create_empty_dispatch_variant 相同，但不复用：sw_connect 导入时就要 pywin32，
    本模块要能在非 Windows 上离线测试，所以只在真机路径里延迟导入。
    """
    import pythoncom  # noqa: PLC0415  仅真机路径需要
    from win32com.client import VARIANT  # noqa: PLC0415
    return VARIANT(pythoncom.VT_DISPATCH, None)


def _select_component(asm: Any, component: Any) -> None:
    """选中组件：Select4，失败再试 Extension.SelectByID2；SelectData / Callout 都传空 Dispatch。"""
    asm.ClearSelection2(True)
    if bool(component.Select4(False, _empty_dispatch(), False)):
        return
    name = _member(component, "Name2")
    if not bool(asm.Extension.SelectByID2(name, "COMPONENT", 0, 0, 0, False, 0, _empty_dispatch(), 0)):
        raise RuntimeError(f"无法选中组件: {name}")


def is_nested_component(name: str) -> bool:
    """组件是否在子装配体里。

    用名字判断：SolidWorks 把子装配体里的组件命名成 ``顶层名/子组件名<n>``（含 ``/``），
    318 真机已见（issue #53）。没用 GetParent：它在 dynamic.Dispatch 下的行为没验证过。
    """
    return "/" in str(name)


def top_level_name(name: str) -> str:
    """嵌套组件名里的顶层组件名（``SUB-1/K-1`` → ``SUB-1``）。"""
    return str(name).split("/", 1)[0]


def read_is_fixed(component: Any) -> bool:
    """组件是否固定：IComponent2.IsFixed。"""
    return bool(_member(component, "IsFixed"))


def read_mate_names(component: Any) -> List[str]:
    """组件参与的配合名（尽力而为，读不到返回空列表）。真机待验证：IComponent2.GetMates。"""
    try:
        mates = _member(component, "GetMates")
    except Exception:
        return []
    names: List[str] = []
    for mate in list(mates or []):
        name = None
        # IMate2 本身没有 Name：先试配合特征（GetFeature / 作为特征的 Name），再试 GetNameForSelection
        feature = None
        for getter in ("GetFeature", "GetMateFeature"):
            try:
                feature = _member(mate, getter)
            except Exception:
                feature = None
            if feature is not None:
                break
        for source, attr in ((feature, "Name"), (mate, "Name"), (mate, "GetNameForSelection")):
            if source is None:
                continue
            try:
                name = _member(source, attr)
            except Exception:
                name = None
            if name:
                break
        names.append(str(name) if name else "(未命名配合)")
    return names


@dataclass
class ComponentOps:
    """会改动 SolidWorks 状态的 COM 调用；默认实现真机待验证，测试里整体替换。"""

    # 返回当前是否固定：IComponent2.IsFixed（方法或属性都兼容）
    is_fixed: Callable[[Any], bool] = lambda comp: read_is_fixed(comp)
    # 固定 / 取消固定。真机待验证：选中组件后 IAssemblyDoc.FixComponent / UnfixComponent
    set_fixed: Callable[[Any, Any, bool], None] = None  # type: ignore[assignment]
    # 构造 MathTransform。真机待验证：sw.GetMathUtility().CreateTransform(double[16])，需 VARIANT 数组
    make_transform: Callable[[Any, Sequence[float]], Any] = None  # type: ignore[assignment]
    # 赋值变换。真机待验证：component.Transform2 = MathTransform（属性赋值）
    apply_transform: Callable[[Any, Any], None] = None  # type: ignore[assignment]
    # 显隐：直接写 IComponent2.Visible，不走选择，目标装配体不必是激活文档（318 真机确认）
    set_hidden: Callable[[Any, Any, bool], None] = None  # type: ignore[assignment]
    # 压缩 / 解压。真机待验证：IComponent2.SetSuppression2(swComponentSuppressionState_e)
    set_suppressed: Callable[[Any, bool], None] = None  # type: ignore[assignment]
    # 重建。真机待验证：IModelDoc2.EditRebuild3
    rebuild: Callable[[Any], None] = None  # type: ignore[assignment]
    # 删除组件（add_component 变换失败时清理）。真机待验证：选中后 Extension.DeleteSelection2(swDelete_Absorbed|swDelete_Children)
    delete_component: Callable[[Any, Any], None] = None  # type: ignore[assignment]

    # 组件参与的配合名列表（移动没生效时报错用）。真机待验证：IComponent2.GetMates() 返回的 Mate2
    # 取名字（Name，或经所属 Feature）；读不到就返回空列表
    list_mates: Callable[[Any], List[str]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.list_mates is None:
            self.list_mates = read_mate_names
        if self.set_fixed is None:
            def set_fixed(asm: Any, comp: Any, fixed: bool) -> None:
                _select_component(asm, comp)
                _member(asm, "FixComponent" if fixed else "UnfixComponent")
                asm.ClearSelection2(True)
            self.set_fixed = set_fixed
        if self.make_transform is None:
            def make_transform(sw: Any, array16: Sequence[float]) -> Any:
                # 复用 sw_assembly.create_math_transform：它对 CreateTransform 做了 _FlagAsMethod
                # 并回读 16 项。真机 12-12：这里原先直接调 .CreateTransform(data)，dynamic.Dispatch
                # 下被当成属性取值再调用，报 (-2147417851, 'The server threw an exception.')，
                # set_component_state 改位置一次都没成功过。sw_assembly 导入时依赖 pywin32，故延迟导入。
                from scripts.sw_assembly import create_math_transform  # noqa: PLC0415
                return create_math_transform(sw, list(array16))
            self.make_transform = make_transform
        if self.apply_transform is None:
            def apply_transform(comp: Any, transform: Any) -> None:
                # 真机待验证：优先 IComponent2.SetTransformAndSolve2（会求解配合，返回 False = 没解成）；
                # 没有这个成员才退回直接写 Transform2（不保证重解配合，靠后面强制重建 + 回读兜底）
                try:
                    solve = getattr(comp, "SetTransformAndSolve2")
                except AttributeError:
                    solve = None
                if solve is None:
                    comp.Transform2 = transform
                    return
                if solve(transform) is False:
                    raise RuntimeError("SetTransformAndSolve2 返回 False（可能受配合约束）")
            self.apply_transform = apply_transform
        if self.set_hidden is None:
            def set_hidden(asm: Any, comp: Any, hidden: bool) -> None:
                comp.Visible = SW_COMPONENT_HIDDEN if hidden else SW_COMPONENT_VISIBLE
            self.set_hidden = set_hidden
        if self.set_suppressed is None:
            def set_suppressed(comp: Any, suppressed: bool) -> None:
                # 返回值是 swSuppressionError_e 整数，不当成功标志；成败由调用方回读核对
                comp.SetSuppression2(SW_COMPONENT_SUPPRESSED if suppressed else SW_COMPONENT_FULLY_RESOLVED)
            self.set_suppressed = set_suppressed
        if self.rebuild is None:
            def rebuild(asm: Any) -> None:
                # 真机待验证：ForceRebuild3(False) 强制重解配合，回读到的才是求解后的位置；
                # EditRebuild3 只重建过期特征，不一定重解配合
                try:
                    _member(asm, "ForceRebuild3", False)
                except AttributeError:
                    _member(asm, "EditRebuild3")
            self.rebuild = rebuild
        if self.delete_component is None:
            def delete_component(asm: Any, comp: Any) -> None:
                _select_component(asm, comp)
                ok = asm.Extension.DeleteSelection2(3)  # swDelete_Absorbed(1) | swDelete_Children(2)
                asm.ClearSelection2(True)
                if ok is False:
                    raise RuntimeError("DeleteSelection2 返回 False")
            self.delete_component = delete_component


def set_fixed_with_readback(asm: Any, component: Any, fixed: bool,
                            apply: Callable[[Any, Any, bool], Any],
                            is_fixed: Callable[[Any], bool] = read_is_fixed) -> Dict[str, Any]:
    """固定 / 浮动组件并回读 IsFixed，返回改前改后（issue #42）。

    ``apply(asm, component, fixed)`` 执行改动；回读得到的 fixed 与要求一致才算 ok，
    读不到 IsFixed 时退回看 ``apply`` 的返回值。
    """
    def read() -> Optional[bool]:
        try:
            return bool(is_fixed(component))
        except Exception:
            return None

    before = read()
    applied = apply(asm, component, fixed)
    after = read()
    ok = after == fixed if after is not None else (applied is None or bool(applied))
    return {"status": "ok" if ok else "failed", "fixed": fixed,
            "before": {"fixed": before}, "after": {"fixed": after}}


def resolve_assembly(sw: Any, active_doc: Any, assembly_path: Optional[str]) -> Any:
    """确定目标装配体：给了路径就必须已打开并以它为准（不激活），否则用当前激活文档。"""
    if assembly_path:
        model = sw.GetOpenDocumentByName(os.path.normpath(assembly_path))
        if model is None:
            raise RuntimeError(f"装配体未打开: {assembly_path}；请先 solidworks_open_document。")
    else:
        model = active_doc
        if model is None:
            raise RuntimeError("没有激活的文档。")
    if int(_member(model, "GetType")) != 2:
        raise RuntimeError("目标文档不是装配体 (.SLDASM)。")
    return model


def _transform_array(component: Any) -> List[float]:
    """读 Transform2.ArrayData：[0:9] 旋转，[9:12] 平移（米），[12] 缩放。"""
    transform = _member(component, "Transform2")
    if transform is None:
        raise RuntimeError("组件没有 Transform2（可能已压缩或不可读）。")
    data = [float(v) for v in _member(transform, "ArrayData")]
    if len(data) < 12:
        raise RuntimeError(f"Transform2.ArrayData 长度异常: {len(data)}")
    return data


def read_component_state(component: Any, ops: ComponentOps) -> Dict[str, Any]:
    """读单个组件状态。"""
    visible = _opt_member(component, "Visible")
    state: Dict[str, Any] = {
        "name": _member(component, "Name2"),
        "path": _opt_member(component, "GetPathName"),
        "config": _opt_member(component, "ReferencedConfiguration"),  # 真机待验证
        "suppressed": bool(_member(component, "IsSuppressed")),
        "hidden": None if visible is None else int(visible) == SW_COMPONENT_HIDDEN,
        "fixed": None,
        "xyz_mm": None,
        "rot3x3": None,
    }
    try:
        state["fixed"] = bool(ops.is_fixed(component))
    except Exception:
        pass
    if is_nested_component(state["name"]):
        # 这个 fixed 是从当前打开的（顶层）装配体上下文读到的，不一定是它在所属子装配体里的状态
        state["fixed_context"] = "top_level"
    try:
        data = _transform_array(component)
        state["xyz_mm"] = [v * 1000.0 for v in data[9:12]]
        state["rot3x3"] = data[:9]
    except Exception:
        pass  # 压缩组件没有变换
    return state


def _all_components(asm: Any, recursive: bool) -> List[Any]:
    return list(_member(asm, "GetComponents", not recursive) or [])


def list_components(asm: Any, ops: ComponentOps, name_filter: str = "", recursive: bool = False,
                    limit: Optional[int] = None, offset: Optional[int] = None,
                    summary_only: Optional[bool] = None) -> Dict[str, Any]:
    """列出组件；name_filter 为不区分大小写的子串。

    - 没给 summary_only / limit / offset / name_filter 且组件数超过阈值：只返回汇总
      （总数、按文件计数、隐藏/压缩数量，issue #77）；
    - 否则返回明细，limit（默认 200）/ offset 分页，带 total / returned / next_offset，
      仍保留 truncated。
    """
    from scripts import sw_output_summary as summary  # noqa: PLC0415
    needle = (name_filter or "").lower()
    matched = []
    for comp in _all_components(asm, recursive):
        if needle and needle not in str(_member(comp, "Name2")).lower():
            continue
        matched.append(comp)
    default_call = summary.is_default_call(
        summary_only=summary_only, limit=limit, offset=offset, name_filter=name_filter)
    if summary_only is True or (default_call and len(matched) > summary.COMPONENTS_THRESHOLD):
        rows = [{"path": _opt_member(c, "GetPathName"), "suppressed": bool(_member(c, "IsSuppressed")),
                 "hidden": _hidden(c)} for c in matched]
        return summary.summarize_components(rows, len(matched), name_filter)
    start = max(int(offset or 0), 0)
    size = int(limit or 200)
    shown = matched[start:start + size]
    end = start + len(shown)
    result = {
        "total": len(matched),
        "returned": len(shown),
        "truncated": end < len(matched),
        "components": [read_component_state(c, ops) for c in shown],
    }
    if start or end < len(matched):
        # 分页信息只在确实分了页时出现，数据少时输出与改动前一致
        result["offset"] = start
        result["next_offset"] = end if end < len(matched) else None
    return result


def _hidden(component: Any) -> Optional[bool]:
    visible = _opt_member(component, "Visible")
    return None if visible is None else int(visible) == SW_COMPONENT_HIDDEN


def find_component_exact(asm: Any, name: str) -> Any:
    """按名字精确匹配（含子装配体内的组件）；找不到或多于一个都报错并列候选。"""
    comps = _all_components(asm, recursive=True)
    names = [str(_member(c, "Name2")) for c in comps]
    hits = [c for c, n in zip(comps, names) if n == name]
    if len(hits) == 1:
        return hits[0]
    low = name.lower()
    candidates = [n for n in names if low in n.lower() or n.lower() in low][:20]
    if not hits:
        raise RuntimeError(f"未找到组件 {name!r}（需精确匹配）。候选: {candidates or names[:20]}")
    raise RuntimeError(f"组件名 {name!r} 匹配到 {len(hits)} 个，无法确定。")


def normalize_rot3x3(rot: Any) -> List[float]:
    """接受 9 个数或 3x3 嵌套，返回按行展开的 9 个数。"""
    flat: List[float] = []
    for item in rot:
        if isinstance(item, (list, tuple)):
            flat.extend(float(v) for v in item)
        else:
            flat.append(float(item))
    if len(flat) != 9:
        raise ValueError("rot3x3 需要 9 个数（或 3x3）。")
    return flat


def _check_transform(component: Any, expected: Sequence[float]) -> None:
    """回读核对变换；不符抛 RuntimeError。"""
    got = _transform_array(component)
    for i in range(9):
        if abs(got[i] - expected[i]) > ROTATION_TOL:
            raise RuntimeError(f"旋转回读不符: 第 {i} 项 期望 {expected[i]} 实际 {got[i]}（容差 {ROTATION_TOL}）")
    for i in range(9, 12):
        if abs(got[i] - expected[i]) * 1000.0 > TRANSLATION_TOL_MM:
            raise RuntimeError(
                f"平移回读不符: 第 {i - 9} 轴 期望 {expected[i] * 1000.0} mm 实际 {got[i] * 1000.0} mm"
                f"（容差 {TRANSLATION_TOL_MM} mm）")


def set_component_state(sw: Any, asm: Any, ops: ComponentOps, component: str,
                        hidden: Optional[bool] = None, suppressed: Optional[bool] = None,
                        xyz_mm: Optional[Sequence[float]] = None,
                        rot3x3: Optional[Sequence[Any]] = None,
                        delta_mm: Optional[Sequence[float]] = None,
                        keep_fixed: bool = True) -> Dict[str, Any]:
    """改组件显隐 / 压缩 / 位置，返回改前改后状态。

    变换流程：记下 Fixed → 必要时 Unfix → 设 Transform2 → 重建并回读核对 → 恢复 Fixed。
    核对失败（如受配合约束没动）会尝试恢复原变换，报错并列出组件参与的配合名。
    ``delta_mm`` 在当前位置上平移（mm），不能和 ``xyz_mm`` 同给；可与 ``rot3x3`` 同给，
    此时旋转取 rot3x3 的绝对值（绕组件自己的原点转），平移取当前位置加 delta。
    ``keep_fixed=False`` 时固定组件移动后保持浮动；返回里 ``fixed_handled`` 说明是否做过解固定再固定。
    """
    if delta_mm is not None and xyz_mm is not None:
        raise ValueError("delta_mm 与 xyz_mm 不能同时给。")
    if delta_mm is not None and len(delta_mm) != 3:
        raise ValueError("delta_mm 需要 3 个数。")
    if hidden is None and suppressed is None and xyz_mm is None and delta_mm is None:
        raise ValueError("hidden / suppressed / transform 至少给一个。")
    if xyz_mm is None and delta_mm is None and rot3x3 is not None:
        raise ValueError("rot3x3 需要同时给 xyz_mm 或 delta_mm。")
    moving = xyz_mm is not None or delta_mm is not None
    target = find_component_exact(asm, component)
    before = read_component_state(target, ops)

    if moving and is_nested_component(before["name"]):
        # 子装配体里的组件设 Transform2 实际会移动整个顶层组件及其兄弟组件（issue #53），动 SW 之前就拒绝
        top = top_level_name(before["name"])
        raise RuntimeError(
            f"组件 {before['name']} 在子装配体里，改位置会连带移动顶层组件 {top}。"
            f"请把 assembly_path 指向该子装配体在它自己的上下文里改，或直接移动 {top}。")

    if moving:
        if xyz_mm is not None and len(xyz_mm) != 3:
            raise ValueError("xyz_mm 需要 3 个数。")
        if (suppressed if suppressed is not None else before["suppressed"]):
            raise RuntimeError("组件处于压缩状态，不能改变换；请同时给 suppressed=false。")

    applied: List[Any] = []  # 本次已生效的显隐/压缩改动，失败时按相反顺序回滚

    def rollback() -> str:
        notes = []
        for kind, old in reversed(applied):
            try:
                cur = find_component_exact(asm, component)
                if kind == "hidden":
                    ops.set_hidden(asm, cur, old)
                    got = read_component_state(cur, ops)["hidden"]
                else:
                    ops.set_suppressed(cur, old)
                    cur = find_component_exact(asm, component)
                    got = bool(_member(cur, "IsSuppressed"))
                if got is not None and got != old:
                    notes.append(f"{kind} 回滚后回读仍不符（期望 {old} 实际 {got}）")
            except Exception as rb_exc:
                notes.append(f"{kind} 回滚失败: {rb_exc}")
        if not applied:
            return ""
        return "；".join(notes) if notes else "已回滚本次的显隐/压缩改动并回读确认"

    try:
        if suppressed is not None and suppressed != before["suppressed"]:
            ops.set_suppressed(target, suppressed)
            applied.append(("suppressed", before["suppressed"]))
            target = find_component_exact(asm, component)  # 解压后对象可能失效，重新取
            got = bool(_member(target, "IsSuppressed"))
            if got != suppressed:
                raise RuntimeError(f"压缩状态回读不符: 期望 {suppressed} 实际 {got}")
        if hidden is not None and hidden != before["hidden"]:
            ops.set_hidden(asm, target, hidden)
            if before["hidden"] is not None:  # 改前读不到 Visible 就不登记，避免回滚时误显示
                applied.append(("hidden", before["hidden"]))
            got_hidden = read_component_state(target, ops)["hidden"]
            if got_hidden is not None and got_hidden != hidden:
                raise RuntimeError(f"隐藏状态回读不符: 期望 {hidden} 实际 {got_hidden}")
        if moving:
            if delta_mm is not None:
                base = before["xyz_mm"] or [v * 1000.0 for v in _transform_array(target)[9:12]]
                new_xyz = [b + float(d) for b, d in zip(base, delta_mm)]
            else:
                new_xyz = [float(v) for v in xyz_mm]
            try:
                _apply_transform(sw, asm, ops, target, before, new_xyz,
                                 normalize_rot3x3(rot3x3) if rot3x3 is not None else None,
                                 keep_fixed=keep_fixed)
            except FixedRestoreError:
                raise
            except RuntimeError as exc:
                mates = _safe_mates(ops, target)
                hint = f"；该组件参与的配合: {', '.join(mates)}" if mates else ""
                raise RuntimeError(f"{exc}{hint}") from exc
    except FixedRestoreError:
        raise  # 变换已生效，不回滚其它改动
    except Exception as exc:
        note = rollback()
        raise RuntimeError(f"{exc}" + (f"（{note}）" if note else "")) from exc

    result = {"component": component, "before": before, "after": read_component_state(target, ops)}
    if moving:
        result["fixed_handled"] = bool(before["fixed"])  # True = 做过解固定→移动→(按 keep_fixed)再固定
        result["keep_fixed"] = keep_fixed
    return result


def _safe_mates(ops: ComponentOps, component: Any) -> List[str]:
    try:
        return list(ops.list_mates(component))
    except Exception:
        return []


class FixedRestoreError(RuntimeError):
    """变换已生效，但没能把组件重新固定。"""


def _apply_transform(sw: Any, asm: Any, ops: ComponentOps, target: Any, before: Dict[str, Any],
                     xyz_mm: List[float], rot: Optional[List[float]], keep_fixed: bool = True) -> None:
    original = _transform_array(target)
    wanted = list(original)
    if rot is not None:
        wanted[:9] = rot
    wanted[9:12] = [v / 1000.0 for v in xyz_mm]

    was_fixed = bool(before["fixed"])
    if was_fixed:
        ops.set_fixed(asm, target, False)
    failure: Optional[Exception] = None
    try:
        ops.apply_transform(target, ops.make_transform(sw, wanted))
        ops.rebuild(asm)
        _check_transform(target, wanted)
    except Exception as exc:
        failure = exc
        try:  # 尝试恢复原变换
            ops.apply_transform(target, ops.make_transform(sw, original))
            ops.rebuild(asm)
            _check_transform(target, original)
        except Exception as restore_exc:
            failure = RuntimeError(f"{exc}；且恢复原变换失败: {restore_exc}")
    fix_failure: Optional[Exception] = None
    if was_fixed and (keep_fixed or failure is not None):  # 失败时一律恢复原固定状态
        try:
            ops.set_fixed(asm, target, True)
        except Exception as fix_exc:
            fix_failure = fix_exc
    if failure is not None:
        text = f"设置变换失败，已尝试恢复原变换: {failure}"
        if fix_failure is not None:
            text += f"；恢复 Fixed 失败，组件当前浮动: {fix_failure}"
        raise RuntimeError(text) from failure
    if fix_failure is not None:
        raise FixedRestoreError(f"变换已生效，但未能恢复 Fixed，组件当前浮动: {fix_failure}") from fix_failure


ROTATION_ORTHO_TOL = 1e-6


def validate_rotation(rot3x3: Sequence[Any]) -> List[float]:
    """校验旋转矩阵：9 个有限数、R·Rᵀ≈I（1e-6）、行列式为 +1；返回按行展开的 9 个数。

    需要精确值：0.7071 这类取整值的正交误差会超过容差，被拒绝。
    """
    rot = normalize_rot3x3(rot3x3)
    if not all(math.isfinite(v) for v in rot):
        raise ValueError("rot3x3 含非有限值。")
    r = [rot[0:3], rot[3:6], rot[6:9]]
    for i in range(3):
        for j in range(3):
            dot = sum(r[i][k] * r[j][k] for k in range(3))
            if abs(dot - (1.0 if i == j else 0.0)) > ROTATION_ORTHO_TOL:
                raise ValueError("rot3x3 不是正交矩阵（R·Rᵀ≠I，容差 1e-6）；请给精确值（如 cos/sin 的完整精度）。")
    det = (r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1])
           - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
           + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0]))
    if det < 0.0 or abs(det - 1.0) > ROTATION_ORTHO_TOL:
        raise ValueError(f"rot3x3 行列式为 {det:.6g}，需要 +1（不能是镜像）。")
    return rot


def _delete_inserted(asm: Any, ops: ComponentOps, component: Any, name: str) -> str:
    """变换失败后删掉刚插入的组件，回读确认；返回给错误信息用的说明。"""
    try:
        ops.delete_component(asm, component)
        if any(str(_member(c, "Name2")) == name for c in _all_components(asm, recursive=True)):
            raise RuntimeError("删除后组件仍在装配体里")
    except Exception as exc:
        return f"删除该组件也失败（{exc}），请勿重新调用 add_component，改用 set_component_state 调整它或手动删除"
    return "已删除该组件，可直接重试"


def place_inserted_component(sw: Any, asm: Any, ops: ComponentOps, component: Any,
                             xyz_mm: Sequence[float], rot3x3: Sequence[Any],
                             fix_after: bool = False) -> Dict[str, Any]:
    """给刚插入的组件显式设定位变换（add_component 的旋转，issue #33），返回回读后的状态。

    AddComponent5 的坐标是包围盒中心而不是零件原点，所以插入后要显式设变换：
    若已固定先 Unfix → 设 Transform2 → 重建并回读核对（平移 1e-3 mm、旋转 1e-6）→ 按需 Fix。
    ``xyz_mm`` 是零件原点在装配体坐标里的位置；``rot3x3`` 约定与 list_components 一致（行向量）。
    固定规则：fix_after=True 则固定；False 只表示“不额外固定”，插入后本来就固定的保持固定。
    任何一步失败都会删掉刚插入的组件（避免重试时重复插入），错误信息里说明删除结果。
    """
    if len(xyz_mm) != 3:
        raise ValueError("xyz_mm 需要 3 个数。")
    rot = validate_rotation(rot3x3)
    name = _member(component, "Name2")
    try:
        if bool(_member(component, "IsSuppressed")):
            raise RuntimeError("组件处于压缩状态，不能设变换。")
        try:
            was_fixed = bool(ops.is_fixed(component))
        except Exception:
            was_fixed = False
        # was_fixed 时 _apply_transform 会先 Unfix，设完变换后恢复 Fixed
        _apply_transform(sw, asm, ops, component, {"fixed": was_fixed},
                         [float(v) for v in xyz_mm], rot)
        want_fixed = fix_after or was_fixed
        if want_fixed and not was_fixed:
            ops.set_fixed(asm, component, True)
        state = read_component_state(component, ops)
        if state["fixed"] is not None and state["fixed"] != want_fixed:
            raise RuntimeError(f"Fixed 回读不符: 期望 {want_fixed} 实际 {state['fixed']}")
    except Exception as exc:
        raise RuntimeError(f"组件 {name} 已插入但{exc}；{_delete_inserted(asm, ops, component, name)}") from exc
    return state
