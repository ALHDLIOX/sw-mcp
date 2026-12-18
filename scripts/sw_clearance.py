"""装配体最短距离测量（issue #31）：两组组件之间的最短距离与最近点，可批量摆位姿。

本模块不依赖 pywin32，COM 成员一律按“属性或方法都可能”读取；
凡未在真机验证过的 COM 调用都集中在可注入的 ``ClearanceOps``，测试时整体替换。

底层测距按顺序尝试两种做法（都真机待验证，2024 上谁能用不确定）：
1. ``IModelDoc2.ClosestDistance``：能给距离和两端最近点；
2. ``IModelDocExtension.CreateMeasure`` + ``IMeasure.Calculate``：给距离，最近点可能拿不到（返回 null）。
单位：SolidWorks API 一律是米，本模块对外一律换成 mm。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from . import sw_component_state as cs
except ImportError:  # 直接从 scripts/ 目录运行时
    import sw_component_state as cs  # type: ignore[no-redef]

M_TO_MM = 1000.0
MAX_POSES = 500
MAX_PAIRS = 200  # 单次测量允许的 (实体A, 实体B) 对数上限，防止几百次位姿 × 大量实体拖死 SolidWorks

# swBodyType_e：实体
SW_SOLID_BODY = 0
# swMeasureArcOption_e：最小距离
SW_MEASURE_ARC_MINIMUM = 1

def _opt(obj: Any, name: str) -> Any:
    """读取可能不存在的成员；缺失或读失败返回 None。"""
    try:
        return cs._member(obj, name)
    except Exception:  # noqa: BLE001  可选信息读失败不影响测量
        return None


# ---------------------------------------------------------------- COM 小函数（真机待验证）

def _bodies_of_component(comp: Any) -> List[Any]:
    """组件的实体列表。真机待验证：IComponent2.GetBodies2(swSolidBody)，坐标应在装配体空间。"""
    bodies = cs._member(comp, "GetBodies2", SW_SOLID_BODY)
    return list(bodies or [])


def _pywin32() -> Tuple[Any, Any]:
    """(pythoncom, VARIANT)；没装 pywin32（离线测试）时返回 (None, None)。"""
    try:
        import pythoncom
        from win32com.client import VARIANT
    except ImportError:
        return None, None
    return pythoncom, VARIANT


def _flag_method(obj: Any, name: str) -> None:
    """dynamic.Dispatch 会把无类型信息的方法当属性读（318 真机：IMeasure.Calculate 被读成 bool）。"""
    flag = getattr(obj, "_FlagAsMethod", None)
    if callable(flag):
        flag(name)


def _closest_via_model(model: Any, ent_a: Any, ent_b: Any) -> Tuple[float, Optional[List[float]], Optional[List[float]]]:
    """做法 1：IModelDoc2.ClosestDistance(ent1, ent2, out pt1, out pt2)。

    318 真机（2024 SP5）：两个 out 参数必须传 VT_BYREF|VT_VARIANT，否则报 Parameter not optional；
    传 None 或 VT_R8 数组报 Type mismatch。返回距离（米），两点（米）是装配体坐标。
    """
    pythoncom, VARIANT = _pywin32()
    if VARIANT is None:
        raise RuntimeError("ClosestDistance 需要 pywin32 传 out 参数")
    _flag_method(model, "ClosestDistance")
    pt_a = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_VARIANT, None)
    pt_b = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_VARIANT, None)
    dist = model.ClosestDistance(ent_a, ent_b, pt_a, pt_b)
    if pt_a.value is None or pt_b.value is None:
        return parse_closest_result(dist)
    return parse_closest_result((dist, pt_a.value, pt_b.value))


def _closest_via_measure(model: Any, ent_a: Any, ent_b: Any) -> Tuple[float, Optional[List[float]], Optional[List[float]]]:
    """做法 2：Extension.CreateMeasure → Calculate(实体数组) → Distance（米）；拿不到最近点。

    318 真机：Calculate 要先标成方法，实体数组要包成 VT_ARRAY|VT_DISPATCH；直接传 list 返回 False、Distance=-1。
    """
    pythoncom, VARIANT = _pywin32()
    measure = cs._member(model.Extension, "CreateMeasure")
    if measure is None:
        raise RuntimeError("CreateMeasure 返回空")
    # 真机待验证：ArcOption 默认可能是圆心距；设成 swMeasureArcOption_Minimum(1) 量最小距离
    measure.ArcOption = SW_MEASURE_ARC_MINIMUM
    _flag_method(measure, "Calculate")
    entities: Any = [ent_a, ent_b]
    if VARIANT is not None:
        entities = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, entities)
    ok = measure.Calculate(entities)
    if ok is False:
        raise RuntimeError("IMeasure.Calculate 返回 False")
    return float(cs._member(measure, "Distance")), None, None


def _flatten(value: Any) -> List[float]:
    """把 (d, (x1,y1,z1), (x2,y2,z2)) 这类嵌套返回展平成一串数。"""
    flat: List[float] = []
    for item in value:
        if isinstance(item, (list, tuple)):
            flat.extend(_flatten(item))
        else:
            flat.append(float(item))
    return flat


def parse_closest_result(result: Any) -> Tuple[float, Optional[List[float]], Optional[List[float]]]:
    """解析 ClosestDistance 的返回：7 个数 [d, x1,y1,z1, x2,y2,z2]（米，允许嵌套成 (d, pt1, pt2)），或单个距离。"""
    if result is None:
        raise RuntimeError("ClosestDistance 返回空")
    if isinstance(result, (int, float)):
        return float(result), None, None
    data = _flatten(result)
    if len(data) == 1:
        return data[0], None, None
    if len(data) < 7:
        raise RuntimeError(f"ClosestDistance 返回长度异常: {len(data)}")
    return data[0], data[1:4], data[4:7]


@dataclass
class ClearanceOps:
    """测距用的 COM 调用；默认实现真机待验证，测试里整体替换。"""

    get_bodies: Callable[[Any], List[Any]] = _bodies_of_component
    # 按顺序尝试的测距做法：(名字, 函数(model, ent_a, ent_b) → (距离m, 点A m | None, 点B m | None))
    methods: Sequence[Tuple[str, Callable[..., Any]]] = (
        ("ClosestDistance", _closest_via_model),
        ("IMeasure", _closest_via_measure),
    )


# ---------------------------------------------------------------- 位姿解析（纯函数）

def parse_pose(pose: Dict[str, Any], index: int) -> Dict[str, Any]:
    """校验并归一一个位姿，返回 {"xyz_mm": [3], "rot3x3": [9] | None}。

    两种写法二选一：
    - ``matrix4x4``：常规列向量 4×4（前三行是 [R | t]，t 单位 mm），内部转置成 SolidWorks 的行向量约定；
    - ``xyz_mm`` + 可选 ``rot3x3``：和 add_component / set_component_state 一致（行 i = 组件第 i 轴在装配体里的方向）。
    """
    has_matrix = pose.get("matrix4x4") is not None
    has_xyz = pose.get("xyz_mm") is not None
    if has_matrix == has_xyz:
        raise ValueError(f"位姿 {index}: matrix4x4 与 xyz_mm 需二选一。")
    if has_matrix:
        if pose.get("rot3x3") is not None:
            raise ValueError(f"位姿 {index}: 给了 matrix4x4 就不要再给 rot3x3。")
        rows = pose["matrix4x4"]
        flat = [float(v) for r in rows for v in (r if isinstance(r, (list, tuple)) else [r])]
        if len(flat) != 16:
            raise ValueError(f"位姿 {index}: matrix4x4 需要 16 个数（4×4）。")
        m = [flat[0:4], flat[4:8], flat[8:12], flat[12:16]]
        if any(abs(m[3][j] - (1.0 if j == 3 else 0.0)) > 1e-9 for j in range(4)):
            raise ValueError(f"位姿 {index}: matrix4x4 最后一行必须是 [0, 0, 0, 1]。")
        rot = [m[j][i] for i in range(3) for j in range(3)]  # 转置：行向量约定
        xyz = [m[0][3], m[1][3], m[2][3]]
    else:
        xyz = [float(v) for v in pose["xyz_mm"]]
        if len(xyz) != 3:
            raise ValueError(f"位姿 {index}: xyz_mm 需要 3 个数。")
        rot = cs.normalize_rot3x3(pose["rot3x3"]) if pose.get("rot3x3") is not None else None
    if not all(math.isfinite(v) for v in xyz):
        raise ValueError(f"位姿 {index}: 平移含非有限值。")
    if rot is not None:
        try:
            rot = cs.validate_rotation(rot)
        except ValueError as exc:
            raise ValueError(f"位姿 {index}: {exc}") from exc
    return {"xyz_mm": xyz, "rot3x3": rot}


# ---------------------------------------------------------------- 测距

def _name_of(obj: Any) -> str:
    return str(_opt(obj, "Name") or _opt(obj, "Name2") or "")


@dataclass
class _Group:
    roots: Dict[str, Any]
    leaves: Dict[str, Any]
    expanded: Dict[str, set]


def _entities(group: _Group, body_filter: Optional[Sequence[str]],
              ops: ClearanceOps) -> List[Tuple[str, str, Any]]:
    """取一组组件的实体：[(组件名, 实体名, 实体)]；body_filter 给了就只留名字在里面的实体。"""
    wanted = {str(n) for n in body_filter} if body_filter else None
    found: List[Tuple[str, str, Any]] = []
    with_bodies = set()
    for comp_name, comp in group.leaves.items():
        for body in ops.get_bodies(comp):
            with_bodies.add(comp_name)
            body_name = _name_of(body)
            if wanted is not None and body_name not in wanted:
                continue
            found.append((comp_name, body_name, body))
    for root, names in group.expanded.items():
        if with_bodies.isdisjoint(names):
            raise RuntimeError(f"子装配体 {root} 展开后没有可测的实体，请检查压缩状态和实体。")
    return found


def _measure_pair(model: Any, ent_a: Any, ent_b: Any, ops: ClearanceOps) -> Tuple[str, float, Any, Any]:
    """按顺序尝试各测距做法，第一个成功的为准；全失败时汇总各自的错误。"""
    errors = []
    for name, fn in ops.methods:
        try:
            dist, pa, pb = fn(model, ent_a, ent_b)
            # IMeasure / ClosestDistance 在“不适用”时可能返回 -1 之类的哨兵值，不能当成距离
            if not math.isfinite(dist) or dist < 0:
                raise RuntimeError(f"返回了无效距离 {dist}")
            return name, dist, pa, pb
        except Exception as exc:  # noqa: BLE001  换下一种做法
            errors.append(f"{name}: {exc}")
    raise RuntimeError("测距失败（" + "；".join(errors) + "）")


def _mm(point: Optional[Sequence[float]]) -> Optional[List[float]]:
    return None if point is None else [round(float(v) * M_TO_MM, 6) for v in point]


def measure_once(model: Any, comps_a: _Group, comps_b: _Group,
                 bodies_a: Optional[Sequence[str]], bodies_b: Optional[Sequence[str]],
                 ops: ClearanceOps) -> Dict[str, Any]:
    """量一次：两组所有实体两两测距，取最小的那一对。"""
    ents_a = _entities(comps_a, bodies_a, ops)
    ents_b = _entities(comps_b, bodies_b, ops)
    if not ents_a or not ents_b:
        side = "A" if not ents_a else "B"
        raise RuntimeError(f"{side} 组没有可测的实体（组件被压缩、没有实体，或 bodies 过滤后为空）。")
    if len(ents_a) * len(ents_b) > MAX_PAIRS:
        raise RuntimeError(
            f"实体对数 {len(ents_a) * len(ents_b)} 超过上限 {MAX_PAIRS}；请用 bodies_a / bodies_b 缩小范围。")
    best: Optional[Dict[str, Any]] = None
    for ca, na, ea in ents_a:
        for cb, nb, eb in ents_b:
            if ca == cb:
                continue  # 同一个组件不和自己比
            method, dist, pa, pb = _measure_pair(model, ea, eb, ops)
            if best is None or dist < best["_d"]:
                best = {"_d": dist, "method": method, "pa": pa, "pb": pb,
                        "pair": {"component_a": ca, "body_a": na, "component_b": cb, "body_b": nb}}
    if best is None:
        raise RuntimeError("两组里没有不同组件的实体对可测。")
    return {
        "distance_mm": round(best["_d"] * M_TO_MM, 6),
        "point_a_mm": _mm(best["pa"]),
        "point_b_mm": _mm(best["pb"]),
        "pair": best["pair"],
        "method": best["method"],
    }


# ---------------------------------------------------------------- 入口

def _expand_group(roots: Sequence[Any], components: Sequence[Any]) -> _Group:
    # GetComponents 的返回顺序不保证父级先出现，先按完整实例路径建树。
    children: Dict[str, list] = {}
    indexed = {str(cs._member(comp, "Name2")): comp for comp in components}
    for name, comp in indexed.items():
        parent, _, _ = name.rpartition("/")
        while parent and parent not in indexed:
            parent = parent.rpartition("/")[0]
        if parent:
            children.setdefault(parent, []).append(comp)

    group = _Group({}, {}, {})

    def visit(comp: Any, leaves: Dict[str, Any]) -> None:
        name = str(cs._member(comp, "Name2"))
        descendants = children.get(name) or _opt(comp, "GetChildren")
        if descendants:
            for child in descendants:
                if not cs._member(child, "IsSuppressed"):
                    visit(child, leaves)
        elif _opt(_opt(comp, "GetModelDoc2"), "GetType") != 2:
            leaves.setdefault(name, comp)

    for root in roots:
        name = str(cs._member(root, "Name2"))
        group.roots[name] = root
        leaves = {}
        visit(root, leaves)
        for leaf in sorted(leaves):
            group.leaves.setdefault(leaf, leaves[leaf])
        names = set(leaves)
        if name not in names:
            if not names:
                raise RuntimeError(f"子装配体 {name} 展开后没有未压缩的叶子零件，没有可测的实体。")
            group.expanded[name] = names
    return group


def _resolve_roots(asm: Any, names: Sequence[str], label: str) -> List[Any]:
    if not names:
        raise ValueError(f"{label} 不能为空。")
    if len(set(names)) != len(names):
        raise ValueError(f"{label} 里有重复的组件名。")
    comps = []
    for name in names:
        try:
            comps.append(cs.find_component_exact(asm, name))
        except RuntimeError as exc:
            raise RuntimeError(f"{label}: {exc}") from exc
    return comps


def _transform_deviation(now: Sequence[float], orig: Sequence[float]) -> Tuple[float, float]:
    """(最大平移偏差 mm, 最大旋转元素偏差)。"""
    rot = max(abs(now[i] - orig[i]) for i in range(9))
    trans = max(abs(now[i] - orig[i]) for i in range(9, 12)) * M_TO_MM
    return trans, rot


def measure_clearance(sw: Any, asm: Any, cops: "cs.ComponentOps", group_a: Sequence[str], group_b: Sequence[str],
                      bodies_a: Optional[Sequence[str]] = None, bodies_b: Optional[Sequence[str]] = None,
                      pose_component: Optional[str] = None, poses: Optional[Sequence[Dict[str, Any]]] = None,
                      ops: Optional[ClearanceOps] = None) -> Dict[str, Any]:
    """测两组组件的最短距离与最近点（装配体坐标，mm）；可选对 group_a 的顶层组件或 group_b 的顶层子装配体批量摆位姿。

    只读：不保存文档。给了 poses 时会临时改 pose_component 的变换，测完（含中途出错）一律恢复，
    并回读核对；改变换可能把文档标成已修改（返回里的 note 提示），本函数不保存也不撤销该标记。
    """
    ops = ops or ClearanceOps()
    group_a, group_b = list(group_a), list(group_b)
    if set(group_a) & set(group_b):
        raise ValueError("group_a 与 group_b 不能含同一个组件。")

    # ---- 动 SW 之前的全部校验
    parsed: List[Dict[str, Any]] = []
    if poses:
        if len(poses) > MAX_POSES:
            raise ValueError(f"位姿数 {len(poses)} 超过上限 {MAX_POSES}。")
        if not pose_component:
            raise ValueError("给了 poses 就必须同时给 pose_component（group_a 的顶层组件或 group_b 的顶层子装配体）。")
        if pose_component not in group_a + group_b:
            raise ValueError(f"pose_component {pose_component!r} 必须是 group_a 里的组件或 group_b 里的子装配体。")
        if cs.is_nested_component(pose_component):
            raise RuntimeError(
                f"组件 {pose_component} 在子装配体里，改位置会连带移动顶层组件 {cs.top_level_name(pose_component)}；"
                "poses 只允许顶层组件。")
        parsed = [parse_pose(p, i) for i, p in enumerate(poses)]
    elif pose_component:
        raise ValueError("给了 pose_component 却没给 poses。")

    roots_a = _resolve_roots(asm, group_a, "group_a")
    roots_b = _resolve_roots(asm, group_b, "group_b")
    for comp in roots_a + roots_b:
        if bool(cs._member(comp, "IsSuppressed")):
            raise RuntimeError(f"组件 {cs._member(comp, 'Name2')} 处于压缩状态，不能测距。")

    components = cs._all_components(asm, True)
    comps_a = _expand_group(roots_a, components)
    comps_b = _expand_group(roots_b, components)
    overlap = comps_a.leaves.keys() & comps_b.leaves.keys()
    if overlap:
        raise ValueError(f"group_a 与 group_b 展开后组件重合：{sorted(overlap)}。")

    out: Dict[str, Any] = {"unit": "mm", "group_a": group_a, "group_b": group_b}
    if not parsed:
        out.update(measure_once(asm, comps_a, comps_b, bodies_a, bodies_b, ops))
        return out

    if pose_component in comps_a.roots:
        target = comps_a.roots[pose_component]
    elif pose_component in comps_b.expanded:
        target = comps_b.roots[pose_component]
    else:
        raise ValueError("pose_component 必须是 group_a 里的组件或 group_b 里的子装配体。")
    original = cs._transform_array(target)
    was_fixed = False
    try:
        was_fixed = bool(cops.is_fixed(target))
    except Exception:  # noqa: BLE001  读不到 Fixed 就当浮动
        pass

    results: List[Dict[str, Any]] = []
    failure: Optional[Exception] = None
    restore_error: Optional[str] = None
    try:
        if was_fixed:
            cops.set_fixed(asm, target, False)
        for i, pose in enumerate(parsed):
            wanted = list(original)
            if pose["rot3x3"] is not None:
                wanted[:9] = pose["rot3x3"]
            wanted[9:12] = [v / M_TO_MM for v in pose["xyz_mm"]]
            try:
                cops.apply_transform(target, cops.make_transform(sw, wanted))
                cs._check_transform(target, wanted)
                one = measure_once(asm, comps_a, comps_b, bodies_a, bodies_b, ops)
            except Exception as exc:  # noqa: BLE001  中途出错：停止，交给 finally 恢复
                failure = RuntimeError(f"第 {i} 个位姿失败（已测 {len(results)} 个）: {exc}")
                failure.__cause__ = exc
                break
            results.append({"index": i, **one})
    finally:
        restore: Dict[str, Any] = {"restored": False}
        try:
            cops.apply_transform(target, cops.make_transform(sw, list(original)))
            now = cs._transform_array(target)
            trans_dev, rot_dev = _transform_deviation(now, original)
            ok = trans_dev <= cs.TRANSLATION_TOL_MM and rot_dev <= cs.ROTATION_TOL
            restore = {"restored": ok, "max_translation_dev_mm": round(trans_dev, 9),
                       "max_rotation_dev": rot_dev}
            if not ok:
                restore_error = f"恢复后回读与原变换不符（平移偏差 {trans_dev:.6g} mm，旋转偏差 {rot_dev:.3g}）"
        except Exception as exc:  # noqa: BLE001
            restore_error = f"恢复原变换失败: {exc}"
        if was_fixed:
            try:
                cops.set_fixed(asm, target, True)
            except Exception as exc:  # noqa: BLE001
                restore_error = (restore_error + "；" if restore_error else "") + f"恢复 Fixed 失败，组件当前浮动: {exc}"
                restore["restored"] = False

    if restore_error:
        orig_xyz = [round(v * M_TO_MM, 6) for v in original[9:12]]
        raise RuntimeError(f"{restore_error}；请用 set_component_state 把 {pose_component} 手动放回原位："
                           f"xyz_mm={orig_xyz}, rot3x3={list(original[:9])}。"
                           + (f" 另: {failure}" if failure else ""))
    if failure is not None:
        raise RuntimeError(f"{failure}；组件已恢复原变换（偏差 {restore['max_translation_dev_mm']} mm）。") from failure

    valid = [r for r in results if r["distance_mm"] is not None]
    out.update({
        "pose_component": pose_component,
        "pose_count": len(results),
        "results": results,
        "min_distance_mm": min((r["distance_mm"] for r in valid), default=None),
        "restore": restore,
        "note": "未保存文档；临时改位姿可能把文档标成已修改，需要时请自行决定是否保存或关闭不保存。",
    })
    return out
