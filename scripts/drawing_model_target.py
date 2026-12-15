"""配方里的“模型坐标目标”：投影到视图，找最近的实体，带投影检查。

目标写法（模型坐标，mm）：
- ``{"pointMm": [x, y, z]}``：一个模型点；
- ``{"edge": {"startMm": [...], "endMm": [...]}}``：一条直线边（两端点）。

做法：把目标按视图的投影轴投到图纸坐标，再把零件边/顶点目录（native_drawing._catalog）
同样投影，取图纸距离最近的实体。容差内找不到就抛 ``ProjectionError``，
信息里给出最近的 3 个候选（类型、图纸坐标、距离），不静默放错。
全部是纯函数，不碰 COM；视图的 Position / ScaleDecimal 由调用方读出后传入。
"""

from __future__ import annotations

import math

from .drawing_section import VIEW_AXES, project_point, section_axes

DEFAULT_TOLERANCE_MM = 0.5  # 图纸距离
CANDIDATES_IN_ERROR = 3
KIND_ANY = ("vertex", "line", "circle")


class ProjectionError(ValueError):
    """容差内找不到对应实体；``candidates`` 是最近的几个候选。"""

    def __init__(self, message, candidates):
        super().__init__(message)
        self.candidates = candidates


def uses_model_targets(recipe):
    """配方里是否有按模型坐标选实体的尺寸或指引线（需要实测包围盒）。"""
    return any("targets" in d for d in recipe.get("dimensions", [])) or any(
        "leader" in n for n in recipe.get("notes", [])
    )


def view_frame(name, recipe):
    """视图名 → 投影框架 {"axes", "keep"}。

    标准视图用 VIEW_AXES；剖视图（配方 section_views，按 name 或 Section_<label>）用
    section_axes，并只保留切线看向一侧的实体（keep=(轴, 符号, 切线位置)）。
    """
    if name in VIEW_AXES:
        return {"axes": VIEW_AXES[name], "keep": None}
    for section in recipe.get("section_views", []):
        if name == (section.get("name") or f"Section_{section['label']}"):
            cut = section["cut"]
            k = 0 if cut["orientation"] == "vertical" else 1
            axis, sign = VIEW_AXES[section["parent"]][k]
            positive = section["direction"] in ("right", "up")
            return {
                "axes": section_axes(section["parent"], cut["orientation"], section["direction"]),
                "keep": (axis, sign if positive else -sign, cut["positionMm"]),
            }
    raise ValueError(f"视图 {name} 不支持按模型坐标定位（只支持 Front/Top/Right 和配方里的剖视图）")


def _kept(frame, model_points):
    keep = frame["keep"]
    if keep is None:
        return True
    axis, sign, position = keep
    return all(sign * (p[axis] - position) >= -1e-6 for p in model_points)


def project_catalog(catalog, frame, bounds, center, scale):
    """把目录里的实体投影成图纸几何：{"type", "points", "radius"?, "object"}。

    圆只在正对视图时保留（轴向与视图方向一致）；斜向的圆投影成椭圆，不参与匹配。
    """
    depth_axis = ({0, 1, 2} - {a for a, _ in frame["axes"]}).pop()
    out = []
    for item in catalog:
        kind = item["type"]
        if kind == "vertex":
            model = [item["pointMm"]]
        elif kind == "line":
            model = [item["startMm"], item["endMm"]]
        elif kind == "circle":
            axis = item.get("axisMm")
            if axis is None or abs(abs(axis[depth_axis]) - 1) > 1e-6:
                continue
            model = [item["centerMm"]]
        else:
            continue
        if not _kept(frame, model):
            continue
        entry = {
            "type": kind,
            "points": [project_point(frame["axes"], p, bounds, center, scale) for p in model],
            "model": model,
            "object": item["object"],
        }
        if kind == "circle":
            entry["radius"] = item["radiusMm"] * scale
        out.append(entry)
    return out


def _nearest_on_segment(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return [a[0] + t * dx, a[1] + t * dy]


def _point_distance(p, cand):
    """图纸点到候选实体的距离，以及候选上最近的图纸点。"""
    pts = cand["points"]
    if cand["type"] == "vertex":
        near = pts[0]
    elif cand["type"] == "line":
        near = _nearest_on_segment(p, pts[0], pts[1])
    else:  # circle：到圆周的距离
        c = pts[0]
        d = math.hypot(p[0] - c[0], p[1] - c[1])
        r = cand["radius"]
        near = [c[0] + r, c[1]] if d == 0 else [c[0] + (p[0] - c[0]) * r / d, c[1] + (p[1] - c[1]) * r / d]
    return math.hypot(p[0] - near[0], p[1] - near[1]), near


def _model_distance(point, cand):
    """目标点到候选实体的模型三维距离（圆按圆心算），平局时用来区分前后重合的实体。"""
    m = cand["model"]
    if len(m) == 1:
        return math.dist(point, m[0])
    a, b = m
    ab = [y - x for x, y in zip(a, b)]
    n2 = sum(v * v for v in ab)
    t = 0.0 if n2 == 0 else max(0.0, min(1.0, sum((p - x) * v for p, x, v in zip(point, a, ab)) / n2))
    return math.dist(point, [x + t * v for x, v in zip(a, ab)])


def _rank_key(entry):
    # 图纸距离相差在 1e-6 mm 内算平局（正交视图里前后重合的边/顶点），再比模型三维距离。
    d, cand = entry
    return (round(d, 6), cand["model_distance"])


def _fail(what, tolerance_mm, ranked):
    # 正交视图里前后重合的顶点/边投影到同一处，去重后再取前几个，免得候选全是同一个点。
    top, seen = [], set()
    for d, c in ranked:
        row = {"type": c["type"], "sheet_mm": [round(v, 3) for v in c["sheet_mm"]], "distance_mm": round(d, 3)}
        key = (row["type"], tuple(row["sheet_mm"]))
        if key in seen:
            continue
        seen.add(key)
        top.append(row)
        if len(top) == CANDIDATES_IN_ERROR:
            break
    if not top:
        raise ProjectionError(f"{what} 在该视图里没有可选的实体", [])
    text = "；".join(
        f"{c['type']} ({c['sheet_mm'][0]:.2f}, {c['sheet_mm'][1]:.2f}) 距 {c['distance_mm']:.2f} mm"
        for c in top
    )
    raise ProjectionError(
        f"{what} 在容差 {tolerance_mm:g} mm（图纸距离）内找不到对应实体；最近的 {len(top)} 个候选：{text}",
        top,
    )


def resolve_target(target, view_name, recipe, catalog, bounds, center, scale, tolerance_mm=None, kinds=KIND_ANY):
    """按模型坐标在视图里找最近的实体，返回回读结果（含 "object" 供选择）。

    ``center`` / ``scale`` 是该视图实际的 Position（mm）与 ScaleDecimal。
    点目标：取 ``kinds`` 里图纸距离最近的实体；边目标：找两端都对上的直线边。
    """
    tol = DEFAULT_TOLERANCE_MM if tolerance_mm is None else tolerance_mm
    frame = view_frame(view_name, recipe)
    cands = project_catalog(catalog, frame, bounds, center, scale)
    ranked = []
    if "pointMm" in target:
        p = project_point(frame["axes"], target["pointMm"], bounds, center, scale)
        for cand in cands:
            if cand["type"] in kinds:
                d, near = _point_distance(p, cand)
                ranked.append((d, {**cand, "sheet_mm": near,
                                   "model_distance": _model_distance(target["pointMm"], cand)}))
        what = f"视图 {view_name} 里的模型点 {list(target['pointMm'])}"
        arrow = p
    else:
        edge = target["edge"]
        a = project_point(frame["axes"], edge["startMm"], bounds, center, scale)
        b = project_point(frame["axes"], edge["endMm"], bounds, center, scale)
        for cand in cands:
            if cand["type"] != "line":
                continue
            c0, c1 = cand["points"]
            # 两端各对各的，正反向都认；偏差取两端中较大的。
            dev = min(max(math.dist(a, c0), math.dist(b, c1)), max(math.dist(a, c1), math.dist(b, c0)))
            m0, m1 = cand["model"]
            ends = [edge["startMm"], edge["endMm"]]
            md = min(math.dist(ends[0], m0) + math.dist(ends[1], m1), math.dist(ends[0], m1) + math.dist(ends[1], m0))
            ranked.append((dev, {**cand, "sheet_mm": [(c0[0] + c1[0]) / 2, (c0[1] + c1[1]) / 2],
                                 "model_distance": md}))
        what = f"视图 {view_name} 里的模型边 {list(edge['startMm'])}→{list(edge['endMm'])}"
        arrow = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
    ranked.sort(key=_rank_key)
    if not ranked or ranked[0][0] > tol:
        _fail(what, tol, ranked)
    d, best = ranked[0]
    return {
        "view": view_name,
        "type": best["type"],
        "sheet_mm": best["sheet_mm"],
        "distance_mm": d,
        "arrow_mm": arrow,
        "model": best["model"],
        "object": best["object"],
    }


def read_view_values(view):
    """读视图的 Position（mm）和 ScaleDecimal；属性或方法两种形式都认。"""

    def get(name):
        value = getattr(view, name)
        return value() if callable(value) else value

    return [float(v) * 1000 for v in get("Position")[:2]], float(get("ScaleDecimal"))


def summary(resolved):
    """去掉 COM 对象后的回读信息，可直接放进返回值。"""
    return {
        "view": resolved["view"],
        "type": resolved["type"],
        "sheet_mm": [round(v, 3) for v in resolved["sheet_mm"]],
        "distance_mm": round(resolved["distance_mm"], 3),
    }


def projection_probe(view_name, recipe, bounds, center, scale):
    """交叉核对用的探针：包围盒中心，加沿视图两个轴各偏一段的点。返回 (模型点, 本模块算的图纸点)。"""
    frame = view_frame(view_name, recipe)
    mid = [(bmin + bmax) / 2 for bmin, bmax in zip(*bounds)]
    points = [mid]
    for axis, _sign in frame["axes"]:
        p = list(mid)
        p[axis] += max((bounds[1][axis] - bounds[0][axis]) / 2, 1.0)
        points.append(p)
    return points, [project_point(frame["axes"], p, bounds, center, scale) for p in points]


def compare_probe(view_name, ours, theirs, tolerance_mm):
    """比较两组图纸点的相对位移（不依赖视图原点）；偏差超过容差就报错。

    ours 是 projection_probe 的结果，theirs 是 ModelToViewTransform 给出的同一批点（mm）。
    核对的是投影轴、符号和比例；视图定位（Position 与包围盒中心的对应）由后面的投影检查把关。
    """
    for i in range(1, len(ours)):
        want = [ours[i][k] - ours[0][k] for k in (0, 1)]
        got = [theirs[i][k] - theirs[0][k] for k in (0, 1)]
        if max(abs(a - b) for a, b in zip(want, got)) > tolerance_mm:
            raise ValueError(
                f"视图 {view_name} 的模型坐标投影与 ModelToViewTransform 不一致："
                f"按配方推出的位移 {[round(v, 3) for v in want]} mm，"
                f"SolidWorks 给出 {[round(v, 3) for v in got]} mm（轴向、翻转或比例的假设不成立）"
            )


def default_transform_points(sw, view, points_mm):
    """用 IView.ModelToViewTransform 把模型点（mm）变到图纸坐标，返回 [[u, v], ...]（mm）。"""
    import pythoncom
    from win32com.client import VARIANT

    from .sw_connect import get_com_member as get

    utility = get(sw, "GetMathUtility")
    transform = get(view, "ModelToViewTransform")
    # 12-16 真机（SW 2024）：晚绑定下 CreatePoint / MultiplyTransform 会被当成属性取，再按默认
    # DISPID 调用报 Member not found；要先 _FlagAsMethod。视图空间是图纸米制坐标（含比例和 Position）。
    if hasattr(utility, "_FlagAsMethod"):
        utility._FlagAsMethod("CreatePoint")
    out = []
    for p in points_mm:
        point = get(utility, "CreatePoint", VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [v / 1000 for v in p]))
        if hasattr(point, "_FlagAsMethod"):
            point._FlagAsMethod("MultiplyTransform")
        data = list(get(get(point, "MultiplyTransform", transform), "ArrayData"))
        out.append([data[0] * 1000, data[1] * 1000])
    return out


def make_crosscheck(recipe, bounds, transform_points, tolerance_mm=None):
    """生成按视图只核对一次的交叉核对函数 check(view, view_name)；check.report 记录结果。

    transform_points(view, 模型点列表mm) → 图纸点列表（mm），可注入。调用本身失败（接口不可用）
    记为 skipped 并继续；算出来对不上才报错。
    """
    tol = DEFAULT_TOLERANCE_MM if tolerance_mm is None else tolerance_mm
    report = {}

    def check(view, view_name):
        if view_name in report:
            return
        center, scale = read_view_values(view)
        points, ours = projection_probe(view_name, recipe, bounds, center, scale)
        try:
            theirs = transform_points(view, points)
        except Exception as exc:  # noqa: BLE001 - COM 边界：接口不可用不应挡住出图
            report[view_name] = f"skipped: {exc}"
            return
        compare_probe(view_name, ours, theirs, tol)
        report[view_name] = "ok"

    check.report = report
    return check
