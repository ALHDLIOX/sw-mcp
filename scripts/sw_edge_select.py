"""
SolidWorks 语义选边工具。

背景：SolidWorks 传统的选边方式 ``SelectByID2("Edge1", "EDGE", x, y, z, ...)``
依赖实体的"坐标魔法值"，这些坐标在模型稍作修改后就会失效，是自动化脚本最脆弱
的一环。本模块改为遍历 B-Rep 拓扑，按**几何条件**（方向、长度、位置、是否属于
某个圆柱面）挑选边线，然后通过对象自身 ``Select4`` 建立选择集——不依赖名称和
坐标字符串，模型重建后依然可用。

支持的边线筛选条件：
    axis        边线方向（"x" | "y" | "z" | "vertical" | "all"）
    min_length_mm / max_length_mm
    along_z     是否为平行于 Z 轴的竖直边
    circular    是否为圆边（配合 hole/min_diameter 用来选孔的入口边）
    diameter_mm 圆边直径（与 tolerance_mm 配合）
    position_mm 边中点必须靠近的坐标（配合 position_tolerance_mm）
    convex_only 只保留凸边（外轮廓），用于外圆角
    concave_only 只保留凹边（内角），用于内圆角
"""
from __future__ import annotations

import math
import struct

try:
    from .sw_com_errors import ReadGuard
    from .sw_connect import create_empty_dispatch_variant, get_com_member
except ImportError:
    from sw_com_errors import ReadGuard
    from sw_connect import create_empty_dispatch_variant, get_com_member


_MM_PER_M = 1000.0

# swSelectType_e 中的边线类型
SW_SEL_EDGE = "EDGE"

_AXIS_VECTORS = {
    "x": (1.0, 0.0, 0.0),
    "y": (0.0, 1.0, 0.0),
    "z": (0.0, 0.0, 1.0),
}


def _to_mm(values):
    """@brief 把长度序列从米换算为毫米。"""
    return [float(value) * _MM_PER_M for value in values]


def _normalize(vector):
    """@brief 归一化向量，零向量返回 None。"""
    if not all(math.isfinite(component) for component in vector):
        return None
    length = math.hypot(*vector)
    if length < 1e-12:
        return None
    return tuple(component / length for component in vector)


def _is_parallel(first, second, angle_tolerance_deg=1.0):
    """@brief 判断两个单位向量是否（反）平行。"""
    if first is None or second is None or not all(math.isfinite(value) for value in (*first, *second)):
        return False
    dot = abs(sum(a * b for a, b in zip(first, second)))
    dot = max(-1.0, min(1.0, dot))
    return math.degrees(math.acos(dot)) <= angle_tolerance_deg


def _edge_curve(edge):
    """@brief 获取 ICurve；仅在成员绑定失败时按真实类型信息调用，不猜 DISPID。"""
    try:
        curve = get_com_member(edge, "GetCurve")
        if curve is None:
            raise ValueError("IEdge.GetCurve 返回空曲线")
        getattr(curve, "IsLine")  # 排除 pywin32 返回的未调用方法包装。
        return curve
    except Exception as error:
        if not (isinstance(error, AttributeError) or getattr(error, "hresult", None) in {-2147352573, -2147352570}):
            raise
        original_error = error
    try:
        import pythoncom
        from win32com.client import dynamic
        ole = edge._oleobj_
        try:
            dispid = ole.GetIDsOfNames(0, "GetCurve")
        except Exception:
            # 名称绑定也不可用时，从当前对象的类型信息查真正的成员 ID。
            info = ole.GetTypeInfo()
            matches = []
            for index in range(info.GetTypeAttr().cFuncs):
                member_id = info.GetFuncDesc(index).memid
                if info.GetNames(member_id)[0] == "GetCurve":
                    matches.append(member_id)
            if not matches:
                raise ValueError("类型信息中没有 GetCurve")
            dispid = matches[0]
        curve = dynamic.Dispatch(ole.Invoke(dispid, 0, pythoncom.DISPATCH_METHOD, True))
        getattr(curve, "IsLine")
        return curve
    except Exception as error:
        raise RuntimeError(f"GetCurve 绑定及兼容调用均失败: {original_error}; {error}") from error


def _curve_span(curve_params):
    """@brief 严格读取官方 11-double 布局；反向边按 SenseFlag 恢复曲线参数。"""
    if curve_params is None or len(curve_params) != 11:
        raise ValueError("GetCurveParams2 必须返回 11 个 double，不能猜测未知布局")
    values = [float(value) for value in curve_params[:8]]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("曲线参数包含非有限值")
    start, end = values[6:8]
    sense = struct.unpack("<ii", struct.pack("<d", float(curve_params[10])))[1]
    if sense not in (0, 1):
        raise ValueError("曲线方向标记无效")
    if not sense:
        start, end = -end, -start
    if start >= end:
        raise ValueError("曲线参数区间为空或顺序无效")
    return start, end


_CLOSED_TOL_M = 1e-7  # 起点终点距离小于它就当闭合边


def _first_number(value):
    """@brief COM 返回标量或数组时取第一个有限数；取不到返回 None。"""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _reverse_evaluate(curve, point_m):
    """@brief ICurve.ReverseEvaluate：点（米）在 GetCurve 那条曲线参数空间里的参数；失败返回 None。

    真机待验证：返回值是标量还是数组（这里两种都收，取第一个数）。
    """
    try:
        return _first_number(get_com_member(curve, "ReverseEvaluate", *point_m))
    except Exception:
        return None


def _curve_end_params(curve):
    """@brief 曲线自身的参数范围 (起, 止, 是否周期)；读不到返回 None。

    真机待验证：12-11 实测 IEdge.GetEndParams 报 "Parameter not optional"，
    ICurve.GetEndParams 在 dynamic.Dispatch 下能否取回 ByRef 输出还没验证。
    返回布局按 [起, 止, isClosed, isPeriodic] 读；早绑定（makepy）会多一个前置返回值
    (retval, 起, 止, isClosed, isPeriodic)，长度 >= 5 时跳过第一项。
    """
    try:
        values = list(get_com_member(curve, "GetEndParams") or [])
        if len(values) >= 5:
            values = values[1:]
        start, end = float(values[0]), float(values[1])
        periodic = bool(values[3]) if len(values) >= 4 else False
    except Exception:
        return None
    if not (math.isfinite(start) and math.isfinite(end)) or end <= start:
        return None
    return start, end, periodic


def _edge_interval(edge):
    """@brief GetCurveParams2 给的棱自身参数区间 (小, 大)；读不到返回 None。只当辅助证据，真机待验证。"""
    try:
        values = [float(v) for v in list(get_com_member(edge, "GetCurveParams2") or [])[6:8]]
    except Exception:
        return None
    if len(values) != 2 or not all(math.isfinite(v) for v in values):
        return None
    return min(values), max(values)


def _point_on_edge(edge, point_m, tolerance_m):
    """@brief 点（米）是否在棱上：IEdge.GetClosestPointOn 求最近点看距离；读不到返回 None。真机待验证。"""
    try:
        closest = [float(v) for v in list(get_com_member(edge, "GetClosestPointOn", *point_m) or [])[:3]]
    except Exception:
        return None
    if len(closest) != 3 or not all(math.isfinite(v) for v in closest):
        return None
    return math.dist(closest, point_m) <= tolerance_m


def _evaluate_point_m(curve, parameter):
    """@brief ICurve.Evaluate2(参数, 0 阶导)：曲线上的点（米）；失败返回 None。真机待验证。"""
    try:
        point = [float(v) for v in list(get_com_member(curve, "Evaluate2", parameter, 0) or [])[:3]]
    except Exception:
        return None
    return point if len(point) == 3 and all(math.isfinite(v) for v in point) else None


def _pick_arc(candidates, verdicts, interval_point, chord):
    """@brief 在候选弧里选棱所在的那段；判断不了返回 None。

    candidates: [(长度, 中点或None)]；verdicts: 各候选中点 on_edge 的结果（True/False/None）。
    两路证据：on_edge（只有恰好一个 True 才算有结论，两个都 True 说明 GetClosestPointOn
    投到的是整条曲线，不是棱）；棱自身参数区间的中点（interval_point）明显更靠近某一段。
    有结论的证据互相矛盾、或一个结论都没有，都返回 None。
    """
    votes = []
    trues = [i for i, v in enumerate(verdicts) if v is True]
    if len(trues) == 1:
        votes.append(trues[0])
    if interval_point is not None and len(candidates) == 2 and all(c[1] is not None for c in candidates):
        d = [math.dist(interval_point, c[1]) for c in candidates]
        if d[0] < 0.5 * d[1]:
            votes.append(0)
        elif d[1] < 0.5 * d[0]:
            votes.append(1)
    if not votes or len(set(votes)) != 1:
        return None
    return votes[0]


def _edge_length_and_mid(curve, start_m, end_m, is_circle, circle_radius_m=None,
                         reverse_evaluate=_reverse_evaluate, end_params=_curve_end_params,
                         evaluate_point=_evaluate_point_m, on_edge=None,
                         circle_center_m=None, edge_interval=None):
    """@brief 求棱长（米）、曲线上的中点（米，可为 None）、length_source。

    不用 GetCurveParams2 的 t0/t1 当曲线参数（和 GetCurve 的参数空间对不上，见 #38），
    改用它给的起点、终点（准确），经 ReverseEvaluate 换算成曲线自己的参数再 GetLength3。
    闭合棱：圆取 2πr，其他取曲线自身参数范围。
    圆和周期曲线的棱可能跨参数接缝，[低, 高] 这段会是补弧，所以要选段：
    - 圆不依赖 GetEndParams：一周长 2πr，补弧中点取直接段中点关于圆心的对称点 2c - mid；
    - 其他周期曲线：GetEndParams 给周期，补弧中点参数 = 高 + (周期 - (高 - 低)) / 2 回绕；
    - 选段证据见 _pick_arc：on_edge(点)（IEdge.GetClosestPointOn，真机待验证）和棱自身
      参数区间 edge_interval 的中点经 Evaluate2 取点（先验证区间两端求值能落回起止点，
      对不上就不用；只当辅助证据）。判断不了就退回弦长，不猜。
    非周期曲线（或 GetEndParams 读不到）只有直接段，on_edge 明确说它的中点不在棱上、又算不出补弧时，退回弦长。
    ReverseEvaluate 失败或结果不合理时退回弦长，length_source 记 "chord_fallback"
    （闭合棱无弦长可退，返回 (None, None, ...) 由调用方记错误）。
    COM 调用都可注入，真机待验证。
    """
    chord = math.dist(start_m, end_m)
    if chord < _CLOSED_TOL_M:
        if is_circle and circle_radius_m and circle_radius_m > 0:
            return 2.0 * math.pi * circle_radius_m, None, "circle"
        span = end_params(curve)
        if span is None:
            return None, None, "closed_unavailable"
        return float(get_com_member(curve, "GetLength3", span[0], span[1])), None, "curve_span"

    t0 = reverse_evaluate(curve, start_m)
    t1 = reverse_evaluate(curve, end_m)
    if t0 is None or t1 is None:
        return chord, None, "chord_fallback"
    low, high = sorted((t0, t1))
    if low == high:
        return chord, None, "chord_fallback"
    direct = float(get_com_member(curve, "GetLength3", low, high))
    if not math.isfinite(direct) or direct <= 0:
        raise ValueError("GetLength3 返回非有限或非正长度")
    direct_mid = evaluate_point(curve, (low + high) / 2.0)

    # 构造候选弧：[(长度, 中点)]，第 0 个是 [低, 高] 直接段。
    candidates = [(direct, direct_mid)]
    periodic = False
    if is_circle:
        if not (circle_radius_m and circle_radius_m > 0) or circle_center_m is None or direct_mid is None:
            return chord, None, "chord_fallback"
        total = 2.0 * math.pi * circle_radius_m
        candidates.append((total - direct, [2 * c - m for c, m in zip(circle_center_m, direct_mid)]))
        periodic = True
    else:
        ends = end_params(curve)
        if ends is not None and ends[2]:
            start_t, stop_t, _ = ends
            period = stop_t - start_t
            total = float(get_com_member(curve, "GetLength3", start_t, stop_t))
            if not math.isfinite(total) or total <= direct or high - low >= period:
                return chord, None, "chord_fallback"
            wrapped = start_t + (high + (period - (high - low)) / 2.0 - start_t) % period
            candidates.append((total - direct, evaluate_point(curve, wrapped)))
            periodic = True

    verdicts = [on_edge(c[1]) if on_edge is not None and c[1] is not None else None for c in candidates]
    interval_point = None
    if edge_interval is not None:
        # 区间在曲线参数空间里是否可信（12-11 真机 42 条里 39 条不可信），
        # 看区间两端求值能否落回起止点；对不上就不用。
        p0, p1 = evaluate_point(curve, edge_interval[0]), evaluate_point(curve, edge_interval[1])
        gate = max(1e-5, chord * 1e-4)
        if (p0 is not None and p1 is not None
                and ((math.dist(p0, start_m) <= gate and math.dist(p1, end_m) <= gate)
                     or (math.dist(p0, end_m) <= gate and math.dist(p1, start_m) <= gate))):
            interval_point = evaluate_point(curve, (edge_interval[0] + edge_interval[1]) / 2.0)
    if periodic:
        chosen = _pick_arc(candidates, verdicts, interval_point, chord)
        if chosen is None:
            return chord, None, "chord_fallback"
    elif verdicts[0] is False:
        return chord, None, "chord_fallback"  # 直接段中点不在棱上，又算不出补弧：不猜
    else:
        chosen = 0
    length, mid = candidates[chosen]
    # 曲线长度不可能短于弦长；短了说明参数落错了位置。
    if length < chord * (1 - 1e-6):
        return chord, None, "chord_fallback"
    if mid is not None and verdicts[chosen] is not False:
        d0, d1 = math.dist(mid, start_m), math.dist(mid, end_m)
        limit = length * (1 + 1e-6)
        if d0 <= limit and d1 <= limit and d0 + d1 >= chord * (1 - 1e-6):
            return length, mid, "reverse_evaluate"
    return length, None, "reverse_evaluate"  # 长度可信，只是中点不合理，中点退回弦中点


def _positive_mm(value):
    """@brief 拒绝无效/非有限几何量，避免 NaN 在筛选比较中穿透。"""
    result = float(value) * _MM_PER_M
    if not math.isfinite(result) or result <= 0:
        raise ValueError("几何长度必须为有限正数")
    return round(result, 6)


def describe_edge(edge, index=0):
    """
    读取一条边的几何描述。

    参数:
        edge: IEdge 对象。
        index: 该边在遍历顺序中的序号，仅用于标识。

    返回:
        dict，包含 length_mm / mid_point_mm / direction / is_line / is_circle /
        diameter_mm / convexity 等字段；读取失败时 errors 非空。
    """
    descriptor = {
        "index": index,
        "length_mm": None,
        "length_source": None,
        "mid_point_source": None,
        "mid_point_mm": None,
        "direction": None,
        "is_line": None,
        "is_circle": None,
        "diameter_mm": None,
        "convexity": None,
        "errors": [],
        "edge": edge,
    }

    curve = None
    try:
        curve = _edge_curve(edge)
    except Exception as exc:
        descriptor["errors"].append(f"读取曲线失败: {exc}")
    try:
        if curve is not None:
            is_line, is_circle = get_com_member(curve, "IsLine"), get_com_member(curve, "IsCircle")
            if is_line is None or is_circle is None:
                raise ValueError("曲线类型返回空值")
            descriptor["is_line"], descriptor["is_circle"] = bool(is_line), bool(is_circle)
    except Exception as exc:
        descriptor["errors"].append(f"读取曲线类型失败: {exc}")

    # 起止点：优先 IEdge::GetStartVertex/GetEndVertex；读不到再取 GetCurveParams2 前 6 个 double。
    # 两者都是准的；GetCurveParams2 的 t0/t1 和 GetCurve 的参数空间对不上（#38），不再使用。
    start_mm = end_mm = None
    endpoint_error = None
    try:
        start_mm = _to_mm(list(get_com_member(get_com_member(edge, "GetStartVertex"), "GetPoint") or []))
        end_mm = _to_mm(list(get_com_member(get_com_member(edge, "GetEndVertex"), "GetPoint") or []))
        if len(start_mm) != 3 or len(end_mm) != 3 or not all(math.isfinite(v) for v in start_mm + end_mm):
            raise ValueError("端点必须包含三个有限坐标")
    except Exception as exc:
        endpoint_error = exc
        start_mm = end_mm = None

    if not start_mm or not end_mm:
        try:
            params = [float(v) for v in list(get_com_member(edge, "GetCurveParams2") or [])[:6]]
            if len(params) != 6 or not all(math.isfinite(v) for v in params):
                raise ValueError("GetCurveParams2 前 6 个值必须是有限坐标")
            start_mm, end_mm = _to_mm(params[:3]), _to_mm(params[3:6])
        except Exception as exc:
            descriptor["errors"].append(f"读取端点失败: {endpoint_error or exc}")

    # 圆半径（米）：ICurve::CircleParams 第 7 项；闭合圆的棱长用 2πr。
    # 短圆弧的直径可以远大于弧长，不能用两者的比例限制直径。
    radius_m = center_m = None
    if descriptor["is_circle"] and curve is not None:
        try:
            circle = list(get_com_member(curve, "CircleParams") or [])
            if len(circle) != 7 or not all(math.isfinite(float(value)) for value in circle):
                raise ValueError("CircleParams 必须返回七个有限数值")
            radius_m = float(circle[6])
            center_m = [float(v) for v in circle[:3]]
            descriptor["diameter_mm"] = _positive_mm(radius_m * 2.0)
        except Exception as exc:
            descriptor["errors"].append(f"读取直径失败: {exc}")

    # 边长与曲线上的中点：参数由起止点经 ReverseEvaluate 反求，见 _edge_length_and_mid。
    chord_mid_mm = None
    if start_mm and end_mm:
        chord_mid_mm = [(start_mm[axis] + end_mm[axis]) / 2.0 for axis in range(3)]
        if descriptor["is_line"] is True:
            descriptor["direction"] = _normalize([end_mm[axis] - start_mm[axis] for axis in range(3)])
        if curve is not None:
            try:
                length_m, curve_mid_m, source = _edge_length_and_mid(
                    curve, [v / _MM_PER_M for v in start_mm], [v / _MM_PER_M for v in end_mm],
                    bool(descriptor["is_circle"]), radius_m,
                    circle_center_m=center_m, edge_interval=_edge_interval(edge),
                    on_edge=lambda point: _point_on_edge(edge, point, max(1e-5, math.dist(start_mm, end_mm) / 1000.0 * 1e-4)))
                if length_m is None:
                    raise ValueError("闭合曲线取不到参数范围")
                descriptor["length_mm"] = _positive_mm(length_m)
                descriptor["length_source"] = source
                if source == "chord_fallback" and descriptor["is_line"] is not True:
                    descriptor["errors"].append(
                        "读取边长：曲线棱参数反求失败，length_mm 是弦长近似（chord_fallback），不是弧长")
                if curve_mid_m is not None:
                    chord_mid_mm = _to_mm(curve_mid_m)
                    descriptor["mid_point_source"] = "curve"
            except Exception as exc:
                descriptor["errors"].append(f"读取边长失败: {exc}")
    if chord_mid_mm is not None:
        descriptor["mid_point_mm"] = [round(v, 6) for v in chord_mid_mm]
        if descriptor["mid_point_source"] is None:
            descriptor["mid_point_source"] = "chord"

    if descriptor["is_line"] is True and descriptor["direction"] is None and curve is not None:
        try:
            line = [float(value) for value in get_com_member(curve, "LineParams")]
            if len(line) != 6 or not all(math.isfinite(value) for value in line):
                raise ValueError("LineParams 必须返回六个有限数值")
            descriptor["direction"] = _normalize(line[3:6])
            if descriptor["direction"] is None:
                raise ValueError("直线方向为零向量")
        except Exception as exc:
            descriptor["errors"].append(f"读取直线方向失败: {exc}")

    return descriptor


_CONVEXITY_PROBE_M = 1e-5
_CONVEXITY_ON_FACE_TOL_M = 1e-7


def _face_outward_plane_normal(face):
    """@brief 平面的外法向（指向材料外）；非平面返回 None。

    ISurface::PlaneParams 前三项是法向、后三项是根点；面法向和曲面法向
    可能相反，用 IFace2::FaceInSurfaceSense 校正。318（SW2024）实测：
    它返回 True 时面法向与曲面法向相反（与 sw_review 把 True 的圆柱面
    记为内孔壁一致），按字面理解会把所有外棱判成凹边。
    """
    surface = get_com_member(face, "GetSurface")
    if surface is None or not get_com_member(surface, "IsPlane"):
        return None
    params = list(get_com_member(surface, "PlaneParams") or [])
    if len(params) < 3:
        return None
    normal = _normalize([float(value) for value in params[:3]])
    if normal is None:
        return None
    if bool(get_com_member(face, "FaceInSurfaceSense")):
        normal = tuple(-component for component in normal)
    return normal


def _edge_mid_and_tangent_m(edge):
    """@brief 直边中点与切向（米）；读不到端点返回 (None, None)。"""
    try:
        start = [float(v) for v in list(get_com_member(get_com_member(edge, "GetStartVertex"), "GetPoint") or [])[:3]]
        end = [float(v) for v in list(get_com_member(get_com_member(edge, "GetEndVertex"), "GetPoint") or [])[:3]]
    except Exception:
        start = end = []
    if len(start) != 3 or len(end) != 3:
        try:
            params = [float(v) for v in list(get_com_member(edge, "GetCurveParams2") or [])[:6]]
        except Exception:
            return None, None
        if len(params) != 6:
            return None, None
        start, end = params[:3], params[3:6]
    tangent = _normalize([b - a for a, b in zip(start, end)])
    if tangent is None:
        return None, None
    return [(a + b) / 2.0 for a, b in zip(start, end)], tangent


def _direction_into_face(face, point, tangent, normal):
    """@brief 从边中点出发、垂直于边、指向面内部的单位方向。

    候选方向是 tangent×normal 的正负两个；沿它挪一小步，用
    IFace2::GetClosestPointOn 看探测点是否仍落在面上。
    """
    candidate = _normalize([
        tangent[1] * normal[2] - tangent[2] * normal[1],
        tangent[2] * normal[0] - tangent[0] * normal[2],
        tangent[0] * normal[1] - tangent[1] * normal[0],
    ])
    if candidate is None:
        return None
    for sign in (1.0, -1.0):
        probe = [p + sign * _CONVEXITY_PROBE_M * c for p, c in zip(point, candidate)]
        closest = [float(v) for v in list(get_com_member(face, "GetClosestPointOn", *probe) or [])[:3]]
        if len(closest) == 3 and math.dist(probe, closest) < _CONVEXITY_ON_FACE_TOL_M:
            return tuple(sign * c for c in candidate)
    return None


def describe_convexity(edge):
    """
    判断两平面之间的直边是凸边还是凹边。

    凸边的定义：从边出发沿面 A 走进面 A 内部，方向和面 B 的外法向相反
    （面 A 在面 B 的切平面“下方”，材料侧）；凹边相反。两侧各算一次，
    结论不一致或相切时返回 None。只处理平面-平面直边，曲面、圆边和
    读取失败都返回 None，调用方应放行而不是误判。
    """
    try:
        faces = list(get_com_member(edge, "GetTwoAdjacentFaces2") or [])
        if len(faces) < 2:
            return None
        normals = [_face_outward_plane_normal(face) for face in faces[:2]]
        if any(normal is None for normal in normals):
            return None
        mid, tangent = _edge_mid_and_tangent_m(edge)
        if mid is None:
            return None
        into = [_direction_into_face(face, mid, tangent, normal) for face, normal in zip(faces[:2], normals)]
        if any(direction is None for direction in into):
            return None
        side_a = sum(a * b for a, b in zip(into[0], normals[1]))
        side_b = sum(a * b for a, b in zip(into[1], normals[0]))
        if abs(side_a) < 1e-6 or abs(side_b) < 1e-6 or (side_a < 0) != (side_b < 0):
            return None
        return "convex" if side_a < 0 else "concave"
    except Exception:
        return None


def iter_model_edges(model, body_index=None):
    """
    遍历模型所有实体边线。

    参数:
        model: IModelDoc2 对象。
        body_index: 只遍历指定实体；None 表示全部实体。

    返回:
        (descriptors, errors)：边上描述列表与读取过程中的错误列表。
    """
    descriptors = []
    errors = []
    try:
        bodies = list(get_com_member(model, "GetBodies2", 0, False) or [])
    except Exception as exc:
        return descriptors, [f"读取实体列表失败: {exc}"]

    for index, body in enumerate(bodies):
        if body_index is not None and index != body_index:
            continue
        try:
            edges = list(get_com_member(body, "GetEdges") or [])
        except Exception as exc:
            errors.append(f"实体 {index} 读取边线失败: {exc}")
            continue
        for edge_index, edge in enumerate(edges):
            descriptor = describe_edge(edge, index=len(descriptors))
            descriptor["body_index"] = index
            descriptor["edge_index"] = edge_index
            descriptors.append(descriptor)
            errors.extend(f"实体 {index} 边 {edge_index}: {error}" for error in descriptor["errors"])

    return descriptors, errors


def filter_edges(descriptors, axis="all", min_length_mm=None, max_length_mm=None,
                 circular=None, diameter_mm=None, diameter_tolerance_mm=0.05,
                 position_mm=None, position_tolerance_mm=0.1,
                 convex_only=False, concave_only=False, angle_tolerance_deg=1.0):
    """
    按几何条件筛选边线。

    参数:
        axis: "x" | "y" | "z" | "vertical"（等价 z）| "all"。仅对直边生效。
        min_length_mm / max_length_mm: 长度范围筛选。
        circular: True 只保留圆边，False 只保留非圆边，None 不筛选。
        diameter_mm: 圆边直径筛选（需 circular=True）。
        position_mm: 边中点必须靠近的坐标 [x, y, z]（mm）。
        convex_only / concave_only: 按凸凹筛选；凸凹判定不了的边（圆边、
            曲面边、读取失败）一律排除，免得把孔口圆边当成内角倒圆。

    返回:
        (selected, rejected_reasons)：选中的描述列表与每条边被排除的原因。
    """
    selected = []
    rejected = []

    for name, value in (("min_length_mm", min_length_mm), ("max_length_mm", max_length_mm),
                        ("diameter_mm", diameter_mm), ("diameter_tolerance_mm", diameter_tolerance_mm),
                        ("position_tolerance_mm", position_tolerance_mm), ("angle_tolerance_deg", angle_tolerance_deg)):
        if value is not None and (isinstance(value, bool) or not math.isfinite(value) or value < 0):
            raise ValueError(f"{name} 必须是有限非负数")
    if min_length_mm is not None and max_length_mm is not None and min_length_mm > max_length_mm:
        raise ValueError("最小长度不能大于最大长度")
    if axis not in {"all", "vertical", *_AXIS_VECTORS}:
        raise ValueError("未知选边方向")
    if position_mm is not None and (len(position_mm) != 3 or not all(math.isfinite(value) for value in position_mm)):
        raise ValueError("选边位置必须包含三个有限坐标")

    normalized_axis = "z" if axis == "vertical" else axis
    target_vector = _AXIS_VECTORS.get(normalized_axis)

    for descriptor in descriptors:
        reasons = []

        if descriptor.get("is_line") is None and descriptor.get("is_circle") is None:
            reasons.append("曲线类型未知")

        if min_length_mm is not None:
            length = descriptor.get("length_mm")
            if length is None or not math.isfinite(length) or length < min_length_mm:
                reasons.append(f"长度 {length} < {min_length_mm}")

        if max_length_mm is not None:
            length = descriptor.get("length_mm")
            if length is None or not math.isfinite(length) or length > max_length_mm:
                reasons.append(f"长度 {length} > {max_length_mm}")

        if circular is not None and (descriptor.get("is_circle") is None or bool(descriptor.get("is_circle")) != bool(circular)):
            reasons.append(f"圆边判定不符（要求 circular={circular}）")

        if diameter_mm is not None:
            actual = descriptor.get("diameter_mm")
            if actual is None or not math.isfinite(actual) or actual <= 0:
                reasons.append("直径未知")
            elif abs(actual - diameter_mm) > diameter_tolerance_mm:
                reasons.append(f"直径 {actual} 偏离 {diameter_mm}±{diameter_tolerance_mm}")

        if position_mm is not None:
            midpoint = descriptor.get("mid_point_mm")
            if midpoint is None or len(midpoint) != 3 or not all(math.isfinite(value) for value in midpoint):
                reasons.append("中点未知")
            else:
                distance = max(abs(midpoint[axis] - position_mm[axis]) for axis in range(3))
                if distance > position_tolerance_mm:
                    reasons.append(f"中点偏离 {distance:.3f}mm > {position_tolerance_mm}mm")

        if target_vector is not None:
            if descriptor.get("is_circle"):
                reasons.append("圆边无轴向概念")
            elif not _is_parallel(descriptor.get("direction"), target_vector, angle_tolerance_deg):
                reasons.append(f"方向不平行于 {normalized_axis} 轴")

        if convex_only or concave_only:
            convexity = descriptor.get("convexity")
            if convexity is None:
                convexity = describe_convexity(descriptor.get("edge"))
                descriptor["convexity"] = convexity
            if convexity is None:
                reasons.append("凸凹无法判定（只支持两平面之间的直边），按凸凹筛选时不选")
            else:
                if convex_only and convexity != "convex":
                    reasons.append(f"非凸边（{convexity}）")
                if concave_only and convexity != "concave":
                    reasons.append(f"非凹边（{convexity}）")

        if reasons:
            rejected.append({"index": descriptor.get("index"), "reasons": reasons})
        else:
            selected.append(descriptor)

    return selected, rejected


def select_edges(model, edge_spec, clear_first=True, mark=0):
    """
    按语义条件选择边线，供后续特征（圆角/倒角）使用。

    参数:
        model: IModelDoc2 对象。
        edge_spec: 筛选条件字典，键与 ``filter_edges`` 参数一致。
        clear_first: 选择前是否清空当前选择集。
        mark: 选择标记。SolidWorks 的特征 API 通过标记区分"要倒角的边"等语义；
            默认 0 适用于 FeatureFillet / InsertFeatureChamfer。

    返回:
        dict：status / selected_count / selected / rejected / errors。

    说明:
        必须至少选中一条边，否则返回 status="error" 而不是静默继续——空选择会让
        SolidWorks 对"当前轮廓"执行操作，产生难以排查的错误特征。
    """
    if clear_first:
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

    descriptors, errors = iter_model_edges(model)
    if not descriptors:
        return {
            "status": "error",
            "selected_count": 0,
            "selected": [],
            "rejected": [],
            "errors": errors + ["模型中未找到任何边线；请确认活动文档是零件且已创建实体。"],
        }

    selected, rejected = filter_edges(descriptors, **(edge_spec or {}))
    if not selected:
        return {
            "status": "error",
            "selected_count": 0,
            "selected": [],
            "rejected_count": len(rejected),
            "rejected_sample": rejected[:50],
            "errors": errors + [
                f"没有边线满足条件 {edge_spec}。已检查 {len(descriptors)} 条边，"
                "请放宽筛选条件或先用 solidworks_list_edges 查看可用边线。"
            ],
        }

    selection_failures = []
    applied = []
    for descriptor in selected:
        edge = descriptor.get("edge")
        if edge is None:
            continue
        if _select_edge(edge, append=True, mark=mark):
            applied.append(descriptor)
        else:
            selection_failures.append(f"边 {descriptor['index']}: Select 返回 False")

    if not applied:
        return {
            "status": "error",
            "selected_count": 0,
            "selected": [],
            "rejected": rejected[:50],
            "errors": errors + selection_failures + ["所有候选边线均选择失败。"],
        }

    return {
        "status": "ok",
        "selected_count": len(applied),
        "selected": [
            {
                "index": item["index"],
                "length_mm": item.get("length_mm"),
                "length_source": item.get("length_source"),
                "mid_point_mm": item.get("mid_point_mm"),
                "mid_point_source": item.get("mid_point_source"),
                "is_circle": item.get("is_circle"),
                "diameter_mm": item.get("diameter_mm"),
                "convexity": item.get("convexity"),
            }
            for item in applied
        ],
        "rejected_count": len(rejected),
        "rejected_sample": rejected[:20],
        "errors": errors + selection_failures,
    }


def _select_edge(edge, append=True, mark=0):
    """
    选择一条边线。

    Select4 的第二个参数是 Callout，必须是 Dispatch VARIANT；传 Python 的 None 会
    得到 "类型不匹配"（0x80020005）。这与 sw_part._select_com_object 的处理保持一致：
    先用 Select2(append, mark)，失败再退到 Select4(append, callout)。
    """
    for method_name in ("Select2", "Select4"):
        method = getattr(edge, method_name, None)
        if not callable(method):
            continue
        try:
            if method_name == "Select2":
                if bool(method(append, mark)):
                    return True
            elif bool(method(append, create_empty_dispatch_variant())):
                return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------- 分页 / 超时枚举

# face_filter 取值 → ISurface 上的类型判断方法（真机待验证：均为 ISurface 的无参方法）。
_FACE_TYPE_METHODS = {
    "planar": "IsPlane",
    "cylindrical": "IsCylinder",
    "conical": "IsCone",
    "spherical": "IsSphere",
    "toroidal": "IsTorus",
}
FACE_TYPES = tuple(_FACE_TYPE_METHODS)

DEFAULT_MAX_UNFILTERED_EDGES = 1000


def _validate_bbox(bbox_mm):
    """@brief 校验 [xmin,ymin,zmin,xmax,ymax,zmax]（模型坐标 mm）。"""
    if bbox_mm is None:
        return None
    box = list(bbox_mm)
    if len(box) != 6 or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in box
    ):
        raise ValueError("bbox_filter 必须是 6 个有限数值 [xmin,ymin,zmin,xmax,ymax,zmax]（mm）")
    if any(box[i] > box[i + 3] for i in range(3)):
        raise ValueError("bbox_filter 的最小角不能大于最大角")
    return [float(v) for v in box]


def _point_in_box(point, box):
    """@brief 点（mm）是否落在盒内（含边界）。"""
    if point is None or len(point) != 3 or not all(math.isfinite(v) for v in point):
        return False
    return all(box[i] <= point[i] <= box[i + 3] for i in range(3))


_BOUNDS_SEGMENTS = 8


def _edge_bounds_mm(edge, segments=_BOUNDS_SEGMENTS):
    """
    边的包围盒（mm）：[xmin,ymin,zmin,xmax,ymax,zmax]；读不到返回 None（调用方不得据此排除）。

    沿参数区间等分取点（ICurve.Evaluate2(参数, 0) 的前三个数是坐标，真机待验证），
    取点的包围盒再按最长弦的 1/8 外扩，保守覆盖每段不超过 45° 的圆弧弓高。
    Evaluate2 不可用时退回起止顶点和弦中点（直线仍然精确，圆弧可能偏小）。
    """
    points = []
    try:
        curve = _edge_curve(edge)
        params = list(get_com_member(edge, "GetCurveParams2") or [])
        start, end = _curve_span(params)
        ends = [_to_mm(params[0:3]), _to_mm(params[3:6])]

        def evaluate(t):
            point = _to_mm(list(get_com_member(curve, "Evaluate2", t, 0))[:3])
            if len(point) != 3 or not all(math.isfinite(v) for v in point):
                raise ValueError("Evaluate2 返回无效坐标")
            return point

        # SW 2024 真机：部分直边 Sense 为 True 却给出取反的参数区间（如 [-0.4, 0]），
        # 按它取点会偏出边外。用 GetCurveParams2 的起止点核对，两种区间都对不上就退回顶点。
        tol = max(0.01, 1e-6 * math.dist(*ends))
        for lo, hi in ((start, end), (-end, -start)):
            first, last = evaluate(lo), evaluate(hi)
            if min(math.dist(first, ends[0]) + math.dist(last, ends[1]),
                   math.dist(first, ends[1]) + math.dist(last, ends[0])) <= 2 * tol:
                break
        else:
            raise ValueError("Evaluate2 取点与边的起止点对不上")
        points = [first] + [evaluate(lo + (hi - lo) * i / segments) for i in range(1, segments)] + [last]
    except Exception:
        points = []
    if not points:
        try:
            first = _to_mm(list(get_com_member(get_com_member(edge, "GetStartVertex"), "GetPoint") or []))
            last = _to_mm(list(get_com_member(get_com_member(edge, "GetEndVertex"), "GetPoint") or []))
        except Exception:
            return None
        if len(first) != 3 or len(last) != 3 or not all(math.isfinite(v) for v in first + last):
            return None
        points = [first, [(a + b) / 2.0 for a, b in zip(first, last)], last]
    pad = 0.125 * max(math.dist(points[i], points[i + 1]) for i in range(len(points) - 1))
    return [min(p[axis] for p in points) - pad for axis in range(3)] + \
           [max(p[axis] for p in points) + pad for axis in range(3)]


def _boxes_intersect(first, second):
    """@brief 两个 [min xyz, max xyz] 盒是否相交（含接触）。"""
    return all(first[i] <= second[i + 3] and second[i] <= first[i + 3] for i in range(3))


def _edge_touches_face_type(edge, face_type):
    """@brief 边的两个相邻面中是否有指定曲面类型的面。读失败抛异常，由调用方记录。"""
    method = _FACE_TYPE_METHODS[face_type]
    for face in list(get_com_member(edge, "GetTwoAdjacentFaces2") or [])[:2]:
        surface = get_com_member(face, "GetSurface")
        if surface is not None and bool(get_com_member(surface, method)):
            return True
    return False


def _body_face_count(body):
    """@brief 实体面数（IBody2::GetFaceCount，真机待验证）；读不到返回 None。"""
    try:
        return int(get_com_member(body, "GetFaceCount"))
    except Exception:
        return None


def list_model_edges(model, *, axis="all", circular=None, diameter_mm=None,
                     diameter_tolerance_mm=0.05, min_length_mm=None, max_length_mm=None,
                     bbox_mm=None, face_type=None, offset=0, limit=100, scan_from=0,
                     include_convexity=True, timeout_s=240.0,
                     max_unfiltered_edges=DEFAULT_MAX_UNFILTERED_EDGES, clock=None):
    """
    带超时、分页、空间过滤的边枚举（solidworks_list_edges 的实现）。

    流程：先便宜地读实体、边数、面数；边数超过 ``max_unfiltered_edges`` 且没给任何
    过滤条件时只返回汇总；否则逐条边处理（先 bbox、再 face_type，最后才完整
    describe_edge），每条边之前检查是否超过 ``timeout_s``，超时就返回已扫部分
    并带 ``partial: true``。注意超时只能在两次 COM 调用之间检查，单次调用本身卡住
    时无法打断。

    分页与续扫：匹配的边按遍历顺序排，返回 [offset, offset+limit)，多找到一条就停止扫描
    （``matched_count`` 因此可能只是下限，``matched_count_is_lower_bound`` 为 true）。
    - 还有更多、没超时：``next_offset`` = offset + returned，``next_scan_from`` = 本页最后
      一条边之后的边序号。两种接法等价：同条件传 offset=next_offset（重扫前缀），或传
      scan_from=next_scan_from 且 offset=0（跳过已扫部分，推荐）。
    - 超时（partial=true）：``next_offset`` 为 None，不要靠它翻页；用 ``next_scan_from``
      （第一条没来得及处理的边序号）作为 scan_from、offset=0 接着扫，或缩小 bbox/face 范围。
    - 两者都为 None 表示已经扫完。
    """
    import time as _time
    clock = clock or _time.monotonic
    started = clock()
    deadline = started + float(timeout_s)
    box = _validate_bbox(bbox_mm)
    if face_type is not None and face_type not in _FACE_TYPE_METHODS:
        raise ValueError(f"face_filter 必须是 {list(FACE_TYPES)} 之一")

    edge_spec = {"axis": axis}
    if circular is not None:
        edge_spec["circular"] = circular
    if diameter_mm is not None:
        edge_spec["diameter_mm"] = diameter_mm
        edge_spec["diameter_tolerance_mm"] = diameter_tolerance_mm
    if min_length_mm is not None:
        edge_spec["min_length_mm"] = min_length_mm
    if max_length_mm is not None:
        edge_spec["max_length_mm"] = max_length_mm

    if isinstance(scan_from, bool) or not isinstance(scan_from, int) or scan_from < 0:
        raise ValueError("scan_from 必须是非负整数")
    errors = []
    try:
        bodies = list(get_com_member(model, "GetBodies2", 0, False) or [])
    except Exception as exc:
        return {"status": "error", "edge_count": 0, "edges": [],
                "errors": [f"读取实体列表失败: {exc}"]}

    body_edges = []
    face_counts = []
    guard = ReadGuard(lambda: get_com_member(model, "GetBodies2", 0, False))
    for index, body in enumerate(bodies):
        try:
            body_edges.append(list(get_com_member(body, "GetEdges") or []))
        except Exception as exc:
            guard.failed(exc)
            errors.append(f"实体 {index} 读取边线失败: {exc}")
            body_edges.append([])
        face_counts.append(_body_face_count(body))
    total_edges = sum(len(edges) for edges in body_edges)
    total_faces = None if any(c is None for c in face_counts) else sum(face_counts)
    if not total_edges:
        return {
            "status": "error",
            "edge_count": 0,
            "edges": [],
            "errors": errors + ["No edges found. Confirm the active document is a part with solid geometry."],
        }

    has_filter = bool(
        axis != "all" or circular is not None or diameter_mm is not None
        or min_length_mm is not None or max_length_mm is not None
        or box is not None or face_type is not None
    )
    if total_edges > max_unfiltered_edges and not has_filter:
        return {
            "status": "ok",
            "summary_only": True,
            "total_edge_count": total_edges,
            "total_edges": total_edges,
            "total_faces": total_faces,
            "bodies": [
                {"body_index": i, "edge_count": len(body_edges[i]), "face_count": face_counts[i]}
                for i in range(len(bodies))
            ],
            "matched_count": None,
            "returned_count": 0,
            "returned": 0,
            "next_offset": None,
            "next_scan_from": None,
            "truncated": True,
            "partial": False,
            "filter": {"axis": axis},
            "rejected_sample": [],
            "edges": [],
            "errors": errors[:10],
            "hint": (
                f"边数 {total_edges} 超过 {max_unfiltered_edges} 且没有过滤条件，未逐条读取。"
                "请加 bbox_filter / face_filter / axis / circular / 长度等条件缩小范围；"
                "确实要全量列出可调大 max_unfiltered_edges。"
            ),
        }

    descriptors = []
    selected = []
    rejected = []
    scanned = 0
    face_errors = []
    timed_out = False
    stopped_early = False
    global_index = 0
    want = offset + limit + 1  # 多要一条，只为判断后面还有没有
    guard.scanned = guard.streak = 0  # 之后按边计数
    for body_index, edges in enumerate(body_edges):
        for edge_index, edge in enumerate(edges):
            position = global_index
            if position < scan_from:
                global_index += 1
                continue
            if clock() >= deadline:
                timed_out = True
                break
            global_index += 1
            scanned += 1
            bounds = None
            if box is not None:
                bounds = _edge_bounds_mm(edge)
                # 包围盒与框不相交才排除；读不到几何不能当作排除依据。
                if bounds is not None and not _boxes_intersect(bounds, box):
                    guard.ok()
                    continue
            if face_type is not None:
                try:
                    if not _edge_touches_face_type(edge, face_type):
                        guard.ok()
                        continue
                except Exception as exc:
                    guard.failed(exc)
                    if len(face_errors) < 10:
                        face_errors.append(f"边 {position} 读取相邻面失败: {exc}")
                    continue
            descriptor = describe_edge(edge, index=position)
            descriptor["body_index"] = body_index
            descriptor["edge_index"] = edge_index
            # describe_edge 自己吞异常；曲线类型都读不出才算这条边读失败
            if descriptor["is_line"] is None and descriptor["is_circle"] is None:
                guard.failed()
            else:
                guard.ok()
            if box is not None and bounds is None and not _point_in_box(descriptor.get("mid_point_mm"), box):
                continue  # 包围盒读不到时的兜底：只能用描述里的弦中点判断
            descriptors.append(descriptor)
            errors.extend(f"实体 {body_index} 边 {edge_index}: {error}" for error in descriptor["errors"])
            kept, dropped = filter_edges([descriptor], **edge_spec)
            selected.extend(kept)
            if len(rejected) < 10:
                rejected.extend(dropped)
            if len(selected) >= want:
                stopped_early = True
                break
        if timed_out or stopped_early:
            break

    page = selected[offset: offset + limit]
    convexity_skipped = False
    if include_convexity:
        for descriptor in page:
            if descriptor.get("convexity") is None:
                if clock() >= deadline:
                    convexity_skipped = True
                    timed_out = True
                    break
                descriptor["convexity"] = describe_convexity(descriptor.get("edge"))

    edges_out = [
        {
            "index": item["index"],
            "body_index": item.get("body_index"),
            "length_mm": item.get("length_mm"),
            "length_source": item.get("length_source"),
            "mid_point_mm": item.get("mid_point_mm"),
            "mid_point_source": item.get("mid_point_source"),
            "direction": [round(value, 6) for value in item["direction"]] if item.get("direction") else None,
            "is_circle": item.get("is_circle"),
            "diameter_mm": item.get("diameter_mm"),
            "convexity": item.get("convexity"),
        }
        for item in page
    ]
    has_more = offset + len(page) < len(selected)
    scan_timed_out = timed_out and not convexity_skipped
    all_errors = errors + [item for d in descriptors for item in d.get("errors", [])]
    if has_more and page:
        next_scan_from = page[-1]["index"] + 1
    elif scan_timed_out:
        next_scan_from = global_index
    else:
        next_scan_from = None
    payload = {
        "status": "ok",
        "total_edge_count": total_edges,
        "total_edges": total_edges,
        "total_faces": total_faces,
        "matched_count": len(selected),
        "matched_count_is_lower_bound": stopped_early or timed_out,
        "returned_count": len(edges_out),
        "returned": len(edges_out),
        "next_offset": offset + len(edges_out) if has_more and not timed_out else None,
        "next_scan_from": next_scan_from,
        "truncated": has_more,
        "partial": timed_out,
        "filter": {**edge_spec, **({"bbox_mm": box} if box else {}), **({"face_type": face_type} if face_type else {})},
        "edges": edges_out,
        "rejected_sample": rejected[:10],
        "errors": (face_errors + all_errors)[:10],
    }
    if timed_out:
        payload["scanned_edges"] = scanned
        payload["timeout_s"] = timeout_s
        payload["hint"] = (
            f"超过 timeout_s={timeout_s}s，本次扫了 {scanned} 条边（共 {total_edges}）"
            + ("，部分边未算凸凹" if convexity_skipped else "")
            + ("，next_scan_from 之后还没扫。" if scan_timed_out else "。")
            + ("用 scan_from=next_scan_from、offset=0 接着扫，或用 bbox_filter / face_filter 缩小范围。"
               if scan_timed_out else "可调大 timeout_s 或设 include_convexity=false。")
        )
    return payload
