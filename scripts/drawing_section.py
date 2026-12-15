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
DIRECTIONS = {"vertical": ("left", "right"), "horizontal": ("up", "down")}


def _bounds_text(bmin, bmax):
    return ", ".join(
        f"{AXIS_NAMES[i]} {bmin[i]:g}~{bmax[i]:g}" for i in range(3)
    ) + " mm"


def project_point(view_name, point_mm, bounds, view_center_mm, scale):
    """把模型坐标（mm）投影到该标准视图的图纸坐标（mm）。

    ``bounds`` 为 (最小角, 最大角)；模型包围盒中心投影到 ``view_center_mm``
    （视图定位点），其余点按 ``scale`` 放大。
    """
    if view_name not in VIEW_AXES:
        raise ValueError(f"视图 {view_name} 不支持剖切线投影")
    bmin, bmax = bounds
    out = []
    for k, (axis, sign) in enumerate(VIEW_AXES[view_name]):
        mid = (bmin[axis] + bmax[axis]) / 2
        out.append(view_center_mm[k] + sign * scale * (point_mm[axis] - mid))
    return out


def cut_geometry(section, parent_name, bounds, view_center_mm, scale):
    """校验切线并算出它在父视图上的图纸端点。

    返回 {"axis", "model_axis", "start_mm", "end_mm"}（端点为图纸坐标，贯穿整个模型轮廓）。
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
    return {
        "axis": orient,
        "model_axis": AXIS_NAMES[axis],
        "start_mm": ends[0],
        "end_mm": ends[1],
    }


def resolve_bounds(recipe, model, read_bounds=None):
    """取模型包围盒：配方 modelBoundsMm 优先，否则从模型读，并提前校验所有切线。"""
    given = recipe.get("modelBoundsMm")
    bounds = [given["min"], given["max"]] if given else (read_bounds or default_read_bounds)(model)
    for section in recipe.get("section_views", []):
        cut_geometry(section, section["parent"], bounds, [0, 0], 1.0)
    return bounds


def default_create_cut_line(drawing, parent_view, start_mm, end_mm):
    """在父视图里画切线并选中它。真机待验证：激活视图后草图坐标系是否为
    “相对视图中心的图纸米”，以及 CreateLine 返回对象的 Select4 签名。"""
    from .sw_connect import get_com_member as get

    drawing.ActivateView(parent_view.Name)
    sketch = drawing.SketchManager
    sketch.InsertSketch(True)
    segment = sketch.CreateLine(
        start_mm[0] / 1000, start_mm[1] / 1000, 0, end_mm[0] / 1000, end_mm[1] / 1000, 0
    )
    sketch.InsertSketch(True)
    if segment is None:
        raise RuntimeError("切线创建失败")
    drawing.ClearSelection2(True)
    if not get(segment, "Select4", False, None):
        raise RuntimeError("切线选择失败")
    return segment


def default_create_section_view(drawing, label, position_mm, flip):
    """用已选中的切线建剖视。真机待验证：CreateSectionViewAt5 的 Options 取值
    （这里 flip 直接当作 swCreateSectionViewAtOptions 的翻转位 1）与参数顺序。"""
    from .sw_connect import get_com_member as get

    return get(
        drawing,
        "CreateSectionViewAt5",
        position_mm[0] / 1000,
        position_mm[1] / 1000,
        0,
        label,
        1 if flip else 0,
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
        view.SetName2(name)
        if "scale" in section:
            view.UseSheetScale = 0
            view.ScaleDecimal = float(section["scale"])
        actual = float(get(view, "ScaleDecimal"))
        if "scale" in section and not math.isclose(actual, section["scale"], rel_tol=1e-6):
            raise RuntimeError(f"剖视 {section['label']} 比例回读 {actual}")
        pos = [float(v) * 1000 for v in get(view, "Position")[:2]]
        drawing.ClearSelection2(True)
        views[name] = view
        results.append(
            {
                "label": section["label"],
                "name": name,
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
