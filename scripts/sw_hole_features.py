"""@brief SolidWorks 复杂孔、复合孔和半圆端槽的稳定草图切除封装。"""

from __future__ import annotations

import math
import json
from dataclasses import asdict, dataclass
from typing import Iterable, Sequence

try:
    from .sw_connect import get_com_member
    from .sw_part import _select_com_object, extrude_cut, sketch, sketch_circle, sketch_slot
    from . import sw_ref_plane
except ImportError:
    from sw_connect import get_com_member
    from sw_part import _select_com_object, extrude_cut, sketch, sketch_circle, sketch_slot
    import sw_ref_plane


class HoleFeatureCreationError(RuntimeError):
    """切除返回空时提供只读诊断，不改变方向或重复执行写操作。"""

    code = "SW_HOLE_NOT_CREATED"
    stage = "cut"

    def __init__(self, feature_name, diagnostics):
        self.diagnostics = diagnostics
        super().__init__(f"SolidWorks 未创建特征: {feature_name}; "
                         f"diagnostics={json.dumps(diagnostics, ensure_ascii=False)}")


def _failed_cut_diagnostics(model, sketch_ref, plane_name, depth, direction=True, reverse_direction=False):
    """尽力回读失败后的状态；字段读取失败不能覆盖原始创建失败。

    ``reverse_direction`` 是工具参数原值；``featurecut_dir`` 是传给 FeatureCut4 的 Dir 标志，
    两者互为相反（Dir = not reverse_direction），不要混读。
    """
    result = {"operation": "FeatureCut4", "state": "after_failed_cut",
              "plane_name": str(plane_name), "sketch_name": str(sketch_ref),
              "depth_m": depth, "reverse_direction": bool(reverse_direction), "featurecut_dir": bool(direction),
              "both_directions": False}
    reads = {
        "selection_count": lambda: int(get_com_member(model.SelectionManager, "GetSelectedObjectCount2", -1)),
        "editing_sketch": lambda: get_com_member(model.SketchManager, "ActiveSketch") is not None,
        "solid_body_count": lambda: len(get_com_member(model, "GetBodies2", 0, False) or []),
        "sketch_segment_count": lambda: len(get_com_member(sketch_ref.sketch, "GetSketchSegments") or []),
        "sketch_contour_count": lambda: len(get_com_member(sketch_ref.sketch, "GetSketchContours") or []),
    }
    for key, read in reads.items():
        try:
            result[key] = read()
        except Exception:
            result[key] = None
    return result


@dataclass(frozen=True)
class HoleFeatureEvidence:
    """@brief 创建侧参数证据；长度统一使用米。"""

    feature_kind: str
    center_m: tuple[float, float]
    diameter_m: float
    depth_m: float | None
    through: bool
    plane_name: str
    feature_names: tuple[str, ...]
    counterbore_diameter_m: float | None = None
    counterbore_depth_m: float | None = None
    countersink_diameter_m: float | None = None
    countersink_angle_deg: float | None = None
    reverse_direction: bool = False
    # 非标准面或按模型坐标给孔心时：草图坐标系、孔心的草图/模型坐标、孔轴回读偏差
    placement: dict | None = None

    def to_dict(self) -> dict:
        """@brief 返回可序列化证据，并附加毫米值。"""
        value = asdict(self)
        if value["placement"] is None:
            value.pop("placement")
        value["center_mm"] = [round(item * 1000.0, 6) for item in self.center_m]
        for key in ("diameter_m", "depth_m", "counterbore_diameter_m", "counterbore_depth_m", "countersink_diameter_m"):
            if value.get(key) is not None:
                value[key.replace("_m", "_mm")] = round(value[key] * 1000.0, 6)
        return value


def _positive(name: str, value: float) -> float:
    """@brief 校验正有限长度。"""
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{name} 必须是正有限值，单位为米")
    return number


def _center(center: Sequence[float]):
    """@brief 校验孔中心：草图坐标 (x, y)，或 sw_ref_plane.ModelPoint（模型坐标，米）原样返回。"""
    if isinstance(center, sw_ref_plane.ModelPoint):
        return center
    if len(center) != 2:
        raise ValueError("center 必须包含两个草图平面坐标，单位为米")
    values = (float(center[0]), float(center[1]))
    if not all(math.isfinite(value) for value in values):
        raise ValueError("center 必须是有限值")
    return values


def _feature_name(feature, fallback: str) -> str:
    """@brief 设置并回读特征名称；COM 不允许改名时返回当前名称或兜底名。"""
    if feature is None:
        raise RuntimeError(f"SolidWorks 未创建特征: {fallback}")
    try:
        feature.Name = fallback
    except Exception:
        pass
    try:
        return str(feature.Name or fallback)
    except Exception:
        return fallback


def _active_sketch(model, sketch_ref):
    sketch_object = getattr(sketch_ref, "sketch", None)
    if sketch_object is not None:
        return sketch_object
    try:
        return model.SketchManager.ActiveSketch
    except Exception:
        return None


def _circle_cut(model, plane_name: str, center, diameter: float, depth: float,
                feature_name: str, reverse_direction: bool = False):
    """@brief 创建单个圆形草图并执行定深或贯穿切除；reverse_direction 显式反向单侧切除。

    center 是草图坐标 (x, y) 或 ModelPoint；返回 (特征名, 实际草图坐标, 定位信息)。
    按模型坐标给时建完回读孔轴，对不上报错。
    """
    direction = not reverse_direction
    sketch_name = None
    try:
        with sketch(model, plane_name) as sketch_name:
            (sketch_xy,), placement = sw_ref_plane.place_points(_active_sketch(model, sketch_name), [center], plane_name)
            segment = sketch_circle(model, sketch_xy[0], sketch_xy[1], diameter / 2.0)
            if segment is None:
                raise RuntimeError(f"创建圆草图失败: {feature_name}")
    except Exception as error:
        if sketch_name is not None:   # 草图已开、在里面出错：退出后留下空草图
            sw_ref_plane.discard_sketch_after_error(model, sketch_name, error)
        raise
    feature = extrude_cut(model, sketch_name, depth, direction=direction)
    if feature is None:
        raise HoleFeatureCreationError(feature_name,
            _failed_cut_diagnostics(model, sketch_name, plane_name, depth, direction,
                                    reverse_direction=bool(reverse_direction)))
    name = _feature_name(feature, feature_name)
    checks = sw_ref_plane.check_feature_axes(feature, placement, diameter / 2.0, name)
    placement = sw_ref_plane.public_placement(placement)
    if checks is not None:
        placement["axis_check"] = checks
    return name, sketch_xy, placement


def _entry_point_3d(plane_name: str, center: tuple[float, float]) -> tuple[float, float, float]:
    """@brief 把标准基准面的二维坐标映射到入口平面三维点。"""
    normalized = str(plane_name).strip().lower()
    if "top" in normalized or "上视" in normalized:
        return center[0], 0.0, center[1]
    if "right" in normalized or "右视" in normalized:
        return 0.0, center[0], center[1]
    return center[0], center[1], 0.0


def _find_hole_entry_edge(model, plane_name: str, center: tuple[float, float], radius: float, tolerance=1e-6):
    """@brief 按圆心和半径寻找通孔在草图基准面一侧的圆边。"""
    target = _entry_point_3d(plane_name, center)
    candidates = []
    for body in get_com_member(model, "GetBodies2", 0, False) or []:
        for face in get_com_member(body, "GetFaces") or []:
            for edge in get_com_member(face, "GetEdges") or []:
                try:
                    curve = get_com_member(edge, "GetCurve")
                    if curve is None or not bool(get_com_member(curve, "IsCircle")):
                        continue
                    params = list(get_com_member(curve, "CircleParams") or [])
                    if len(params) < 7 or abs(float(params[6]) - radius) > tolerance:
                        continue
                    distance = math.dist([float(value) for value in params[:3]], target)
                    candidates.append((distance, edge))
                except Exception:
                    continue
    if not candidates:
        raise RuntimeError("无法按圆心和半径找到沉头孔入口圆边")
    candidates.sort(key=lambda item: item[0])
    if candidates[0][0] > max(tolerance * 10.0, 1e-5):
        raise RuntimeError(f"找到的圆边偏离沉头入口位置: {candidates[0][0] * 1000.0:.3f} mm")
    return candidates[0][1]


def _chamfer_hole_entry(model, plane_name, center, hole_diameter, countersink_diameter, half_angle_rad, feature_name):
    """@brief 选择通孔入口圆边并创建角度/距离倒角。"""
    edge = _find_hole_entry_edge(model, plane_name, center, hole_diameter / 2.0)
    model.ClearSelection2(True)
    if not _select_com_object(edge, append=False, mark=0):
        raise RuntimeError(f"选择沉头孔入口圆边失败: {feature_name}")
    radial_distance = (countersink_diameter - hole_diameter) / 2.0
    feature = model.FeatureManager.InsertFeatureChamfer(
        4, 1, radial_distance, half_angle_rad, 0.0, 0.0, 0.0, 0.0
    )
    model.ClearSelection2(True)
    return _feature_name(feature, feature_name)


def create_blind_hole(model, center, diameter, depth, plane_name="Front Plane", name="盲孔",
                      reverse_direction=False) -> dict:
    """@brief 创建定深盲孔，并返回创建参数证据。"""
    center = _center(center)
    diameter = _positive("diameter", diameter)
    depth = _positive("depth", depth)
    feature_name, center, placement = _circle_cut(model, plane_name, center, diameter, depth, name, reverse_direction)
    return HoleFeatureEvidence("blind", center, diameter, depth, False, plane_name, (feature_name,),
                               reverse_direction=bool(reverse_direction), placement=placement).to_dict()


def create_through_hole(model, center, diameter, plane_name="Front Plane", name="通孔",
                        reverse_direction=False) -> dict:
    """@brief 创建完全贯穿圆孔，并返回创建参数证据。"""
    center = _center(center)
    diameter = _positive("diameter", diameter)
    feature_name, center, placement = _circle_cut(model, plane_name, center, diameter, 0.0, name, reverse_direction)
    return HoleFeatureEvidence("through", center, diameter, None, True, plane_name, (feature_name,),
                               reverse_direction=bool(reverse_direction), placement=placement).to_dict()


def create_counterbore_hole(
    model,
    center,
    hole_diameter,
    counterbore_diameter,
    counterbore_depth,
    plane_name="Front Plane",
    name="沉孔",
    reverse_direction=False,
) -> dict:
    """@brief 创建通孔加同轴圆柱沉孔的两级复合孔。"""
    center = _center(center)
    hole_diameter = _positive("hole_diameter", hole_diameter)
    counterbore_diameter = _positive("counterbore_diameter", counterbore_diameter)
    counterbore_depth = _positive("counterbore_depth", counterbore_depth)
    if counterbore_diameter <= hole_diameter:
        raise ValueError("counterbore_diameter 必须大于 hole_diameter")
    through_name, sketch_xy, placement = _circle_cut(
        model, plane_name, center, hole_diameter, 0.0, f"{name}_通孔", reverse_direction)
    if getattr(plane_name, "point_m", None) is not None:
        # 面上取点：第一刀已按点解析出平面；面上那一点可能落在刚切的孔里，第二刀在同一平面上、
        # 通孔半径加余量以内找面，不再按点重新找面
        plane_name.reuse_radius_m = hole_diameter / 2.0 + sw_ref_plane.NEAR_MARGIN_M
    try:
        recess_name, _xy, recess_placement = _circle_cut(
            model, plane_name, center, counterbore_diameter, counterbore_depth, f"{name}_沉孔", reverse_direction)
    except Exception as error:
        # 原样抛出（保留 HoleFeatureCreationError 的 code、diagnostics），只补上已建通孔的说明
        if isinstance(error, sw_ref_plane.FeatureAxisError):
            note = f"沉孔第二刀已建但位置不对，{through_name} 和 {name}_沉孔 两个特征都在，请检查后删除"
        else:
            note = f"沉孔第二刀没建出来，已建的 {through_name} 只有通孔、没有沉孔，请删除后重试"
        if isinstance(error, HoleFeatureCreationError):
            error.diagnostics = {**(error.diagnostics or {}), "already_built": [through_name]}
        sw_ref_plane.add_error_note(error, note)
        raise
    if placement is not None and recess_placement and recess_placement.get("axis_check") is not None:
        placement["axis_check"] = placement.get("axis_check", []) + recess_placement["axis_check"]
    return HoleFeatureEvidence(
        "counterbore", sketch_xy, hole_diameter, None, True, plane_name, (through_name, recess_name),
        counterbore_diameter_m=counterbore_diameter,
        counterbore_depth_m=counterbore_depth,
        reverse_direction=bool(reverse_direction),
        placement=placement,
    ).to_dict()


def create_countersink_hole(
    model,
    center,
    hole_diameter,
    countersink_diameter,
    included_angle_deg=90.0,
    plane_name="Front Plane",
    name="沉头孔",
    reverse_direction=False,
) -> dict:
    """@brief 创建通孔加锥形沉头；角度为沉头包含角，reverse_direction 只作用于通孔切除。"""
    center = _center(center)
    hole_diameter = _positive("hole_diameter", hole_diameter)
    countersink_diameter = _positive("countersink_diameter", countersink_diameter)
    angle = float(included_angle_deg)
    if countersink_diameter <= hole_diameter:
        raise ValueError("countersink_diameter 必须大于 hole_diameter")
    if not math.isfinite(angle) or not 10.0 <= angle < 170.0:
        raise ValueError("included_angle_deg 必须在 [10, 170) 范围内")
    half_angle = math.radians(angle / 2.0)
    if isinstance(center, sw_ref_plane.ModelPoint):
        raise ValueError("倒锥孔入口棱按标准基准面的草图坐标定位，暂不支持按模型坐标给孔心")
    through_name, _xy, _placement = _circle_cut(
        model, plane_name, center, hole_diameter, 0.0, f"{name}_通孔", reverse_direction)
    sink_name = _chamfer_hole_entry(
        model, plane_name, center, hole_diameter, countersink_diameter, half_angle, f"{name}_锥面"
    )
    return HoleFeatureEvidence(
        "countersink", center, hole_diameter, None, True, plane_name, (through_name, sink_name),
        countersink_diameter_m=countersink_diameter,
        countersink_angle_deg=angle,
        reverse_direction=bool(reverse_direction),
    ).to_dict()


def create_semicircular_slot(
    model,
    start,
    end,
    width,
    depth=0.0,
    plane_name="Front Plane",
    name="半圆端槽",
    reverse_direction=False,
) -> dict:
    """@brief 创建两端为半圆的直槽；depth=0 表示贯穿。"""
    start = _center(start)
    end = _center(end)
    width = _positive("width", width)
    depth = 0.0 if float(depth) == 0.0 else _positive("depth", depth)
    if len(start) == len(end) and math.dist(start, end) <= 1e-12:
        raise ValueError("槽起点和终点不能重合")
    sketch_name = None
    try:
        with sketch(model, plane_name) as sketch_name:
            (start, end), placement = sw_ref_plane.place_points(
                _active_sketch(model, sketch_name), [start, end], plane_name)
            if math.dist(start, end) <= 1e-12:
                raise ValueError("槽起点和终点投影到草图平面后重合")
            segments = sketch_slot(model, start[0], start[1], end[0], end[1], width / 2.0)
            if segments is None:
                raise RuntimeError(f"创建半圆端槽草图失败: {name}")
    except Exception as error:
        if sketch_name is not None:
            sw_ref_plane.discard_sketch_after_error(model, sketch_name, error)
        raise
    feature = extrude_cut(model, sketch_name, depth, direction=not reverse_direction)
    feature_name = _feature_name(feature, name)
    checks = sw_ref_plane.check_feature_axes(feature, placement, width / 2.0, feature_name)
    placement = sw_ref_plane.public_placement(placement)
    if checks is not None:
        placement["axis_check"] = checks
    return {
        "feature_kind": "semicircular_slot",
        "start_m": list(start),
        "end_m": list(end),
        "start_mm": [round(value * 1000.0, 6) for value in start],
        "end_mm": [round(value * 1000.0, 6) for value in end],
        "width_m": width,
        "width_mm": round(width * 1000.0, 6),
        "depth_m": None if depth == 0.0 else depth,
        "depth_mm": None if depth == 0.0 else round(depth * 1000.0, 6),
        "through": depth == 0.0,
        "plane_name": plane_name,
        "feature_names": [feature_name],
        "reverse_direction": bool(reverse_direction),
        **({"placement": placement} if placement is not None else {}),
    }


def create_hole_pattern(model, positions: Iterable[Sequence[float]], creator, **kwargs) -> list[dict]:
    """@brief 按显式孔位逐个创建孔；creator 为本模块任一孔创建函数。"""
    evidence = []
    for index, position in enumerate(positions, start=1):
        item_kwargs = dict(kwargs)
        base_name = str(item_kwargs.pop("name", "孔"))
        evidence.append(creator(model, position, name=f"{base_name}_{index}", **item_kwargs))
    if not evidence:
        raise ValueError("positions 至少包含一个孔位")
    return evidence
