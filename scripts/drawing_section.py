"""配方 section_views：模型坐标 → 图纸坐标的纯函数，以及剖视图的建立流程。

纯函数（不碰 COM，可离线测试）：``project_point``、``cut_geometry``。
COM 调用集中在 ``default_create_cut_line`` 与 ``default_create_section_view``，
两者都可注入替换，且都标注“真机待验证”。
"""

from __future__ import annotations

import math

# 第一角投影下各标准视图的“图纸右 / 图纸上”对应的模型轴及符号。
# Front：从 +Z 看，右=+X，上=+Y；Top：从 +Y 看，右=+X，上=-Z；
# Right：从 +X 看，右=-Z，上=+Y。
VIEW_AXES = {
    "Front": ((0, 1), (1, 1)),
    "Top": ((0, 1), (2, -1)),
    "Right": ((2, -1), (1, 1)),
}
AXIS_NAMES = "XYZ"
# 剖切线可落在 Front / Top / Right 上；Isometric 没有正交的剖切线。
SECTION_PARENTS = tuple(VIEW_AXES)
CUT_OVERSHOOT_MM = 4.0  # 切线两端伸出轮廓的图纸距离
BOUNDS_TOLERANCE_MM = 0.5
SECTION_CHANGE_DIRECTION = 4  # swCreateSectionView_ChangeDirection
DIRECTIONS = {"vertical": ("left", "right"), "horizontal": ("up", "down")}


def _bounds_text(bmin, bmax):
    return ", ".join(
        f"{AXIS_NAMES[i]} {bmin[i]:g}~{bmax[i]:g}" for i in range(3)
    ) + " mm"


def _axis_vector(axis, sign):
    vec = [0, 0, 0]
    vec[axis] = sign
    return vec


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _vector_axis(vec):
    axis = next(i for i, v in enumerate(vec) if v)
    return axis, vec[axis]


def section_axes(parent_name, orientation, direction):
    """剖视图自己的“图纸右 / 图纸上”轴，由父视图、切线方向和看向决定。

    看向 d 取父视图对应轴的正/负向（right/up 为正）；竖直切线：上=父视图的上，
    右=d×上；水平切线：右=父视图的右，上=右×d（右 = 看向 × 上）。
    返回与 VIEW_AXES 同形的 ((轴, 符号), (轴, 符号))，可直接传给 project_point。
    """
    (r_axis, r_sign), (u_axis, u_sign) = VIEW_AXES[parent_name]
    right, up = _axis_vector(r_axis, r_sign), _axis_vector(u_axis, u_sign)
    positive = direction in ("right", "up")
    if orientation == "vertical":
        look = right if positive else [-v for v in right]
        right = _cross(look, up)
    else:
        look = up if positive else [-v for v in up]
        up = _cross(right, look)
    return _vector_axis(right), _vector_axis(up)


def project_point(view_name, point_mm, bounds, view_center_mm, scale):
    """把模型坐标（mm）投影到该视图的图纸坐标（mm）。

    ``view_name`` 为标准视图名，或 ``section_axes`` 返回的轴元组（剖视图）。
    ``bounds`` 为 (最小角, 最大角)；模型包围盒中心投影到 ``view_center_mm``
    （视图定位点），其余点按 ``scale`` 放大。
    """
    if isinstance(view_name, str):
        if view_name not in VIEW_AXES:
            raise ValueError(f"视图 {view_name} 不支持剖切线投影")
        axes = VIEW_AXES[view_name]
    else:
        axes = view_name
    bmin, bmax = bounds
    out = []
    for k, (axis, sign) in enumerate(axes):
        mid = (bmin[axis] + bmax[axis]) / 2
        out.append(view_center_mm[k] + sign * scale * (point_mm[axis] - mid))
    return out


def cut_geometry(section, parent_name, bounds, view_center_mm, scale):
    """校验切线并算出它在父视图上的图纸端点。

    返回 {"axis", "model_axis", "start_mm", "end_mm"}：端点为图纸绝对坐标（mm），
    贯穿模型轮廓并两端各伸出 CUT_OVERSHOOT_MM；竖线 start 在下、横线 start 在左。
    切线位置落在模型范围外时抛 ValueError，信息带模型范围。
    """
    if parent_name not in VIEW_AXES:
        raise ValueError(f"剖视 {section['label']}：父视图 {parent_name} 不能画剖切线")
    bmin, bmax = bounds
    orient = section["cut"]["orientation"]
    pos = section["cut"]["positionMm"]
    # 竖直线沿图纸水平轴取位置（k=0），水平线沿图纸竖直轴取位置（k=1）。
    k = 0 if orient == "vertical" else 1
    axis, _sign = VIEW_AXES[parent_name][k]
    if not (bmin[axis] - 1e-6 <= pos <= bmax[axis] + 1e-6):
        raise ValueError(
            f"剖视 {section['label']}：切线 {AXIS_NAMES[axis]}={pos:g} mm 在父视图 "
            f"{parent_name} 的模型范围外（{_bounds_text(bmin, bmax)}）"
        )
    other = 1 - k
    o_axis = VIEW_AXES[parent_name][other][0]
    ends = []
    for value in (bmin[o_axis], bmax[o_axis]):
        point = [(bmin[i] + bmax[i]) / 2 for i in range(3)]
        point[axis] = pos
        point[o_axis] = value
        ends.append(project_point(parent_name, point, bounds, view_center_mm, scale))
    # 统一走向：竖线从下到上、横线从左到右，剖视方向才与父视图无关。
    ends.sort(key=lambda p: p[1] if orient == "vertical" else p[0])
    # 两端各伸出包围盒一点，保证切线完全穿过视图轮廓。
    d = [ends[1][0] - ends[0][0], ends[1][1] - ends[0][1]]
    n = math.hypot(*d) or 1.0
    u = [d[0] / n, d[1] / n]
    ends = [
        [ends[0][0] - u[0] * CUT_OVERSHOOT_MM, ends[0][1] - u[1] * CUT_OVERSHOOT_MM],
        [ends[1][0] + u[0] * CUT_OVERSHOOT_MM, ends[1][1] + u[1] * CUT_OVERSHOOT_MM],
    ]
    return {
        "axis": orient,
        "model_axis": AXIS_NAMES[axis],
        "start_mm": ends[0],
        "end_mm": ends[1],
    }


def resolve_bounds(recipe, model, read_bounds=None):
    """取模型包围盒并提前校验所有切线。

    始终用实测包围盒（对中和校验都用它）；配方 modelBoundsMm 只做核对，
    与实测相差超过 BOUNDS_TOLERANCE_MM 就报错，避免视图对中被近似值带偏。
    """
    bounds = (read_bounds or default_read_bounds)(model)
    given = recipe.get("modelBoundsMm")
    if given:
        diffs = [abs(a - b) for a, b in zip([*given["min"], *given["max"]], [*bounds[0], *bounds[1]])]
        if max(diffs) > BOUNDS_TOLERANCE_MM:
            raise ValueError(
                f"modelBoundsMm 与零件实际包围盒不符（实测 {_bounds_text(*bounds)}）"
            )
    for section in recipe.get("section_views", []):
        cut_geometry(section, section["parent"], bounds, [0, 0], 1.0)
    return bounds


def default_create_cut_line(drawing, parent_view, start_mm, end_mm):
    """在父视图里画切线并选中它。start_mm/end_mm 是图纸绝对坐标（mm），直接换成米传入。
    真机待验证：激活视图后草图坐标系是图纸绝对坐标，还是视图空间（要除以视图比例）；
    前后两次 InsertSketch(True) 是否会把草图状态切反；Select4 的签名。"""
    from .sw_connect import create_empty_dispatch_variant, get_com_member as get

    drawing.ActivateView(parent_view.Name)
    sketch = drawing.SketchManager
    # 12-16 真机（SW 2024）：激活视图后的草图以视图 Position 为原点、单位是模型尺寸
    # （图纸距离 ÷ 视图比例）。按图纸绝对坐标直接画，切线会偏出一个 Position 落到别处。
    origin = [float(v) * 1000 for v in get(parent_view, "Position")[:2]]
    scale = float(get(parent_view, "ScaleDecimal"))
    a = [(start_mm[i] - origin[i]) / scale for i in range(2)]
    b = [(end_mm[i] - origin[i]) / scale for i in range(2)]
    sketch.InsertSketch(True)
    segment = sketch.CreateLine(a[0] / 1000, a[1] / 1000, 0, b[0] / 1000, b[1] / 1000, 0)
    sketch.InsertSketch(True)
    if segment is None:
        raise RuntimeError("切线创建失败")
    drawing.ClearSelection2(True)
    # 12-16 真机（SW 2024）：Data 传 None 报 Type mismatch，要传空 Dispatch。
    if not get(segment, "Select4", False, create_empty_dispatch_variant()):
        raise RuntimeError("切线选择失败")
    return segment


def default_create_section_view(drawing, label, position_mm, flip):
    """用已选中的切线建剖视。12-16 真机（SW 2024 swconst）：翻转是
    swCreateSectionView_ChangeDirection = 4；1 是 NotAligned（剖视不对齐，方向不变）。"""
    from .sw_connect import get_com_member as get

    return get(
        drawing,
        "CreateSectionViewAt5",
        position_mm[0] / 1000,
        position_mm[1] / 1000,
        0,
        label,
        SECTION_CHANGE_DIRECTION if flip else 0,
        None,
        0,
    )


def default_read_bounds(model):
    """读零件包围盒（mm）。真机待验证：GetPartBox(True) 返回 [x1,y1,z1,x2,y2,z2]（米）。"""
    from .sw_connect import get_com_member as get

    box = [float(v) * 1000 for v in get(model, "GetPartBox", True)]
    return [box[:3], box[3:6]]


def _flip_needed(section):
    # 约定：竖直切线看向 right / 水平切线看向 down 为默认方向，其余翻转。
    return section["direction"] in ("left", "up")


def build_section_views(
    drawing,
    views,
    recipe,
    bounds,
    *,
    create_cut_line=default_create_cut_line,
    create_section_view=default_create_section_view,
):
    """按配方建全部剖视图，返回回读结果。views 为 {名字: 视图对象}，新剖视会补进去。"""
    # 不在这里导入 sw_connect（Mac 上会触发 pywin32 安装）；视图属性读取用本地小函数。
    def get(obj, name):
        value = getattr(obj, name)
        return value() if callable(value) else value

    results = []
    for section in recipe.get("section_views", []):
        parent_name = section["parent"]
        parent = views[parent_name]
        center = [float(v) * 1000 for v in get(parent, "Position")[:2]]
        scale = float(get(parent, "ScaleDecimal"))
        cut = cut_geometry(section, parent_name, bounds, center, scale)
        create_cut_line(drawing, parent, cut["start_mm"], cut["end_mm"])
        view = create_section_view(
            drawing, section["label"], section["positionMm"], _flip_needed(section)
        )
        if view is None:
            raise RuntimeError(f"剖视 {section['label']} 创建失败")
        name = section.get("name") or f"Section_{section['label']}"
        # 12-16 真机（SW 2024）：剖视的 SetName2 返回 False，视图名固定是 "Section View A-A"。
        # 配方里的 name 只在配方内当别名（尺寸、指引线按它找视图），实际名字另外回报。
        view.SetName2(name)
        sw_name = str(get(view, "Name"))
        if "scale" in section:
            view.UseSheetScale = 0
            view.ScaleDecimal = float(section["scale"])
        actual = float(get(view, "ScaleDecimal"))
        if "scale" in section and not math.isclose(actual, section["scale"], rel_tol=1e-6):
            raise RuntimeError(f"剖视 {section['label']} 比例回读 {actual}")
        pos = [float(v) * 1000 for v in get(view, "Position")[:2]]
        want = section["positionMm"]
        if max(abs(pos[0] - want[0]), abs(pos[1] - want[1])) > 1.0:
            # 12-16 真机：剖视与父视图对齐，SolidWorks 会把位置挪回对齐线上，可能压住别的视图。
            line = "同一高度（y 与父视图相同）" if section["cut"]["orientation"] == "vertical" else "同一列（x 与父视图相同）"
            raise RuntimeError(
                f"剖视 {section['label']} 被 SolidWorks 按对齐关系放到 ({pos[0]:.1f}, {pos[1]:.1f}) mm，"
                f"不是配方的 ({want[0]:g}, {want[1]:g})；{section['cut']['orientation']} 切线的剖视要放在父视图 {line}"
            )
        drawing.ClearSelection2(True)
        views[name] = view
        results.append(
            {
                "label": section["label"],
                "name": name,
                "sw_view_name": sw_name,
                "parent": parent_name,
                "cut_axis": cut["model_axis"],
                "cut_position_mm": section["cut"]["positionMm"],
                "cut_line_sheet_mm": [cut["start_mm"], cut["end_mm"]],
                "view_scale": actual,
                "view_position_mm": pos,
            }
        )
    drawing.ActivateView("")
    return results
