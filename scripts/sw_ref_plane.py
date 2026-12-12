"""参考面与按坐标定位平的面（issue #43）。

- ``create_offset_ref_plane``：以基准面（标准面或已建的参考面）或平的面为基准，建偏置参考面，
  回读新面的原点、法向并核对偏置量。
- ``FaceSketchTarget``：可当作 ``plane_name`` 传给 ``sw_part.sketch`` / 孔特征，按面上一点
  （米）选中平的面再起草图。
- 参考面建好后有名字，直接把名字当 ``plane_name`` 即可起草图，不需要别的入口。

偏置符号约定：沿基准的法向为正（平的面用外法向），``reverse=True`` 取反。
COM 调用都集中在 ``PlaneOps``，测试时整体替换；win32com 相关依赖延迟导入，
无 SolidWorks 的环境也能 import 本模块。318 / SW2024 实测结论（PR #51）：

- 按坐标选面不用 ``SelectByID2("", "FACE", x, y, z)``：它沿当前视向投射选面，前视、后视、
  底视时侧面选不到或选成别的面。改为枚举实体的面，用 ``GetClosestPointOn`` 求点到面的距离。
- ``InsertRefPlane`` 的负距离不会反向（回读偏置 0）；反向要在约束里加 256（OptionFlip）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional, Sequence

# 点到面的允许距离（米）：点离面太远要报错而不是悄悄选到别的面。
ON_FACE_TOL_M = 5e-5
# 枚举面时按实体包围盒预筛的余量（米）；余量内的面才算距离，报“偏离多少”也只在这个范围内
NEAR_MARGIN_M = 2e-3
# 偏置回读容差（米）与法向平行容差
OFFSET_TOL_M = 1e-5
PARALLEL_TOL = 1e-6
# swRefPlaneReferenceConstraint_Distance / _OptionFlip（318 实测：负距离不反向，要加 256）
SW_REF_PLANE_DISTANCE = 8
SW_REF_PLANE_FLIP = 256
# swSelFACES
SW_SEL_FACES = 2


class RefPlaneError(RuntimeError):
    """参考面或平面定位失败；信息保持简短。"""


def _member(obj: Any, name: str, *args: Any) -> Any:
    try:
        from scripts.sw_connect import get_com_member
    except ImportError:
        from sw_connect import get_com_member
    return get_com_member(obj, name, *args)


def _vec(values: Sequence[Any], what: str) -> tuple[float, float, float]:
    items = [float(v) for v in list(values)[:3]]
    if len(items) != 3 or not all(math.isfinite(v) for v in items):
        raise RefPlaneError(f"{what} 读取失败")
    return items[0], items[1], items[2]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _sub(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def _unit(v: Sequence[float], what: str) -> tuple[float, float, float]:
    length = math.sqrt(_dot(v, v))
    if length < 1e-12:
        raise RefPlaneError(f"{what} 为零向量")
    return v[0] / length, v[1] / length, v[2] / length


def _mm(values: Sequence[float], digits: int = 6) -> list[float]:
    return [round(float(v) * 1000.0, digits) for v in values]


@dataclass(frozen=True)
class PlaneGeometry:
    """平面在模型坐标系里的一点和单位法向（米）。"""

    origin_m: tuple[float, float, float]
    normal_m: tuple[float, float, float]

    def to_dict(self) -> dict:
        return {"origin_mm": _mm(self.origin_m), "normal": [round(v, 9) for v in self.normal_m]}


class FaceSketchTarget(str):
    """按面上一点定位平的面；当作 ``plane_name`` 传给 ``sketch()``。

    字符串值只用于日志和证据；``point_m`` 才是定位依据。
    """

    point_m: tuple[float, float, float]

    def __new__(cls, point_m: Sequence[float]):
        point = _vec(point_m, "face_point")
        obj = super().__new__(cls, "face@(%.3f,%.3f,%.3f)mm" % tuple(v * 1000.0 for v in point))
        obj.point_m = point
        return obj

    def __reduce__(self):
        # str 子类默认按字符串内容重建会丢掉 point_m；asdict()/deepcopy 会走到这里
        return (FaceSketchTarget, (self.point_m,))


class PlaneOps:
    """COM 调用都在这里；测试时整体替换。"""

    def faces_near(self, model: Any, point_m: Sequence[float], margin_m: float = NEAR_MARGIN_M) -> list:
        """可见实体中包围盒（放宽 margin_m）含该点的实体，其每个面到点的距离：[(距离 m, face)]，近的在前。

        不用 SelectByID2 按坐标选面：它沿当前视向投射，结果随视向变（318 实测）。
        """
        found = []
        for body in list(_member(model, "GetBodies2", 0, True) or []):
            box = [float(v) for v in list(_member(body, "GetBodyBox") or [])[:6]]
            if len(box) == 6 and any(point_m[i] < box[i] - margin_m or point_m[i] > box[i + 3] + margin_m for i in range(3)):
                continue
            for face in list(_member(body, "GetFaces") or []):
                closest = list(_member(face, "GetClosestPointOn", *point_m) or [])[:3]
                if len(closest) < 3:
                    continue
                found.append((math.sqrt(sum((float(a) - b) ** 2 for a, b in zip(closest, point_m))), face))
        found.sort(key=lambda item: item[0])
        return found

    def select_face(self, model: Any, face: Any) -> bool:
        """清空选择后用面对象自身 Select2/Select4 选中，核对选中的是一个面。"""
        try:
            from scripts.sw_part import _select_com_object
        except ImportError:
            from sw_part import _select_com_object
        model.ClearSelection2(True)
        if not _select_com_object(face):
            return False
        selection = _member(model, "SelectionManager")
        return (int(_member(selection, "GetSelectedObjectCount2", -1)) == 1
                and int(_member(selection, "GetSelectedObjectType3", 1, -1)) == SW_SEL_FACES)

    def face_geometry(self, face: Any) -> Optional[PlaneGeometry]:
        """平的面返回原点和外法向，否则 None。

        ISurface.PlaneParams 前三项法向、后三项根点；FaceInSurfaceSense 为 True 时面法向与
        曲面法向相反（318 / SW2024 实测，见 sw_edge_select）。
        """
        surface = _member(face, "GetSurface")
        if surface is None or not _member(surface, "IsPlane"):
            return None
        params = list(_member(surface, "PlaneParams") or [])
        if len(params) < 6:
            return None
        normal = _unit(_vec(params[:3], "面法向"), "面法向")
        if bool(_member(face, "FaceInSurfaceSense")):
            normal = (-normal[0], -normal[1], -normal[2])
        return PlaneGeometry(_vec(params[3:6], "面根点"), normal)

    def select_plane(self, model: Any, name: str) -> Optional[str]:
        """按名字（含中英文别名）选基准面，返回选中的名字，没选中 None。"""
        try:
            from scripts.sw_part import _get_plane_name_candidates, _select_first_candidate
        except ImportError:
            from sw_part import _get_plane_name_candidates, _select_first_candidate
        model.ClearSelection2(True)
        return _select_first_candidate(model.Extension, _get_plane_name_candidates(name), "PLANE")

    def plane_geometry(self, model: Any, name: str) -> PlaneGeometry:
        feature = _member(model, "FeatureByName", name)
        if feature is None:
            raise RefPlaneError(f"读不到基准面特征: {name}")
        return self.feature_geometry(feature)

    def feature_geometry(self, feature: Any) -> PlaneGeometry:
        """IRefPlane.Transform 的 ArrayData：[0:9] 旋转，[9:12] 平移（米）。

        法向取第 3 行（data[6:9]），沿用 sw_component_state 的行向量约定（318 实测对）。
        """
        plane = _member(feature, "GetSpecificFeature2")
        transform = _member(plane, "Transform")
        data = [float(v) for v in _member(transform, "ArrayData")]
        if len(data) < 12:
            raise RefPlaneError("参考面 Transform 数据异常")
        return PlaneGeometry(_vec(data[9:12], "参考面原点"), _unit(_vec(data[6:9], "参考面法向"), "参考面法向"))

    def insert_offset_plane(self, model: Any, distance_m: float, flip: bool = False) -> Any:
        """对当前选中的面或基准面建偏置参考面；distance_m 为正，flip 反向（约束加 256）。"""
        constraint = SW_REF_PLANE_DISTANCE | (SW_REF_PLANE_FLIP if flip else 0)
        return model.FeatureManager.InsertRefPlane(constraint, abs(distance_m), 0, 0.0, 0, 0.0)

    def feature_name(self, feature: Any) -> str:
        return str(_member(feature, "Name") or "")

    def rename(self, feature: Any, name: str) -> None:
        feature.Name = name

    def sketch_transform_data(self, sketch: Any) -> list[float]:
        """ISketch.ModelToSketchTransform 的 ArrayData。"""
        return [float(v) for v in _member(_member(sketch, "ModelToSketchTransform"), "ArrayData")]


def _same_plane(a: PlaneGeometry, b: PlaneGeometry) -> bool:
    return (abs(abs(_dot(a.normal_m, b.normal_m)) - 1.0) <= PARALLEL_TOL
            and abs(_dot(_sub(b.origin_m, a.origin_m), a.normal_m)) <= ON_FACE_TOL_M)


def resolve_planar_face(model: Any, point_mm: Sequence[float], ops: Optional[PlaneOps] = None):
    """按坐标（mm）选中平的面；找不到、非平面、点不在面上、落在几个平面的交界都报错。成功时面保持选中。"""
    ops = ops or PlaneOps()
    point_m = tuple(v / 1000.0 for v in _vec(point_mm, "face_point_mm"))
    label = "(%s) mm" % ", ".join("%g" % v for v in point_mm)
    near = ops.faces_near(model, point_m)
    if not near:
        raise RefPlaneError(f"坐标 {label} 处找不到面")
    on_face = [face for distance, face in near if distance <= ON_FACE_TOL_M]
    if not on_face:
        raise RefPlaneError(f"坐标 {label} 不在面上，偏离 {near[0][0] * 1000.0:.3f} mm")
    planar = [(face, geometry) for face in on_face for geometry in [ops.face_geometry(face)] if geometry is not None]
    if not planar:
        raise RefPlaneError(f"坐标 {label} 处的面不是平面")
    face, geometry = planar[0]
    if any(not _same_plane(geometry, other) for _face, other in planar[1:]):
        raise RefPlaneError(f"坐标 {label} 落在几个平面的交界（棱上），换一个面内的点")
    gap = abs(_dot(_sub(point_m, geometry.origin_m), geometry.normal_m))
    if gap > ON_FACE_TOL_M:
        raise RefPlaneError(f"坐标 {label} 不在面上，偏离 {gap * 1000.0:.3f} mm")
    if not ops.select_face(model, face):
        raise RefPlaneError(f"坐标 {label} 处的面选不中")
    return face, geometry


def select_face_for_sketch(model: Any, point_m: Sequence[float], ops: Optional[PlaneOps] = None) -> PlaneGeometry:
    """``sw_part.start_sketch`` 用：按坐标（米）选中平的面，返回其几何。"""
    return resolve_planar_face(model, [v * 1000.0 for v in point_m], ops)[1]


def create_offset_ref_plane(
    model: Any,
    offset_mm: float,
    base_plane_name: Optional[str] = None,
    face_point_mm: Optional[Sequence[float]] = None,
    reverse: bool = False,
    feature_name: Optional[str] = None,
    ops: Optional[PlaneOps] = None,
) -> dict:
    """建偏置参考面并回读核对；返回新面名、原点、法向和实测偏置量。"""
    ops = ops or PlaneOps()
    if (base_plane_name is None) == (face_point_mm is None):
        raise RefPlaneError("base_plane_name 与 face_point_mm 必须二选一")
    distance = float(offset_mm)
    if not math.isfinite(distance) or distance <= 0.0:
        raise RefPlaneError("offset_mm 必须是正有限值")
    signed_m = (-distance if reverse else distance) / 1000.0

    if face_point_mm is not None:
        _face, base = resolve_planar_face(model, face_point_mm, ops)
        base_label = "face@(%s)mm" % ",".join("%g" % v for v in face_point_mm)
    else:
        selected = ops.select_plane(model, base_plane_name)
        if not selected:
            raise RefPlaneError(f"找不到基准面: {base_plane_name}")
        base = ops.plane_geometry(model, selected)
        base_label = selected

    feature = ops.insert_offset_plane(model, distance / 1000.0, bool(reverse))
    if feature is None:
        raise RefPlaneError("InsertRefPlane 未返回参考面，检查所选基准和偏置量")
    if feature_name:
        try:
            ops.rename(feature, feature_name)
        except Exception:
            pass
    name = ops.feature_name(feature) or (feature_name or "")
    model.ClearSelection2(True)

    actual = ops.feature_geometry(feature)
    parallel = abs(_dot(actual.normal_m, base.normal_m))
    if abs(parallel - 1.0) > PARALLEL_TOL:
        raise RefPlaneError(f"新参考面 {name} 与基准不平行（法向点积 {parallel:.6f}），请检查后删除")
    measured_m = _dot(_sub(actual.origin_m, base.origin_m), base.normal_m)
    if abs(measured_m - signed_m) > OFFSET_TOL_M:
        raise RefPlaneError(
            f"新参考面 {name} 回读偏置 {measured_m * 1000.0:.4f} mm，期望 {signed_m * 1000.0:.4f} mm，"
            "请检查后用 solidworks_delete_feature 删除"
        )
    return {
        "plane_name": name,
        "base": base_label,
        "requested_offset_mm": round(signed_m * 1000.0, 6),
        "measured_offset_mm": round(measured_m * 1000.0, 6),
        "reverse": bool(reverse),
        "base_geometry": base.to_dict(),
        **actual.to_dict(),
    }


def read_sketch_frame(sketch: Any, point_mm: Optional[Sequence[float]] = None, ops: Optional[PlaneOps] = None) -> Optional[dict]:
    """草图坐标系在模型里的原点和 X/Y/法向；给 point_mm 时附带该点的草图坐标。读不到返回 None。

    ModelToSketchTransform 按行向量约定 p_s = p_m·M + t：草图第 i 轴在模型里 = M 的第 i 列，
    草图原点在模型里 = -t·Mᵀ（第 j 分量 = -t·M 的第 j 行）。318 实测与面法向、标准面轴向一致；只当参考信息，不参与成败判断。
    """
    ops = ops or PlaneOps()
    try:
        data = ops.sketch_transform_data(sketch)
        if len(data) < 12:
            return None
        m = [data[0:3], data[3:6], data[6:9]]
        t = data[9:12]
        axes = [tuple(m[row][col] for row in range(3)) for col in range(3)]
        origin = tuple(-_dot(t, m[row]) for row in range(3))
        frame = {"origin_mm": _mm(origin), "x_axis": [round(v, 9) for v in axes[0]],
                 "y_axis": [round(v, 9) for v in axes[1]], "normal": [round(v, 9) for v in axes[2]]}
        if point_mm is not None:
            rel = _sub([v / 1000.0 for v in point_mm], origin)
            frame["point_in_sketch_mm"] = [round(_dot(rel, axes[0]) * 1000.0, 6), round(_dot(rel, axes[1]) * 1000.0, 6)]
        return frame
    except Exception:
        return None
