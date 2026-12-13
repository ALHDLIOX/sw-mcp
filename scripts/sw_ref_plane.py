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

模型坐标定位（PR #51 审查）：``ModelPoint`` 给的点在草图里按 ``ModelToSketchTransform`` 换算成
草图 X/Y（沿法向投影到草图平面），建完特征后回读圆柱面的轴，核对轴线过这个点。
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
# 回读孔轴：轴线到给定点的允许距离（米）、半径容差（米）
AXIS_TOL_M = 1e-5
RADIUS_TOL_M = 1e-6
STANDARD_PLANE_NAMES = frozenset(
    {"front plane", "top plane", "right plane", "前视基准面", "上视基准面", "右视基准面"})


def is_standard_plane(name: Any) -> bool:
    """三个标准基准面（中英文名）；参考面名和 FaceSketchTarget 都不算。"""
    return getattr(name, "point_m", None) is None and str(name).strip().lower() in STANDARD_PLANE_NAMES


class RefPlaneError(RuntimeError):
    """参考面或平面定位失败；信息保持简短。"""


class FeatureAxisError(RefPlaneError):
    """特征已建，但回读的圆柱面轴和给定点对不上；调用方应检查并删除该特征，不要自动重试。"""

    code = "SW_FEATURE_POSITION_MISMATCH"


def add_error_note(error: BaseException, note: str) -> None:
    """在异常信息后补一句说明，异常类型和属性（code、diagnostics 等）保持不变。"""
    if error.args and isinstance(error.args[0], str):
        error.args = (f"{error.args[0]}；{note}",) + tuple(error.args[1:])
    else:
        error.args = (note,) + tuple(error.args)


def discard_sketch_after_error(model: Any, sketch_ref: Any, error: BaseException) -> None:
    """草图里抛错后，退出草图会留下空草图：尽力删掉（sw_edit.delete_feature），结果写进异常信息。"""
    name = str(getattr(sketch_ref, "name", "") or sketch_ref or "")
    if not name:
        return
    try:
        try:
            from scripts.sw_edit import delete_feature
        except ImportError:
            from sw_edit import delete_feature
        deleted = bool(delete_feature(model, name, allow_sketch=True).get("success"))
    except LookupError:
        # 318 / SW2024 实测：草图里什么都没画就退出时，SolidWorks 不保留这个草图（特征数不变），
        # 按名字找不到就说明没留下，不要叫人去手动删一个不存在的草图
        add_error_note(error, f"没有留下空草图（{name} 未进特征树）")
        return
    except Exception:
        deleted = False
    add_error_note(error, f"已删除留下的空草图 {name}" if deleted else f"留下的空草图 {name} 没删掉，请手动删除")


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


class ModelPoint(tuple):
    """模型坐标系里的一点（米）；孔心、草图点用它表示“按模型坐标给”，在草图里再换算。"""

    def __new__(cls, point_m: Sequence[float]):
        return super().__new__(cls, _vec(point_m, "模型坐标点"))


class FaceSketchTarget(str):
    """按面上一点定位平的面；当作 ``plane_name`` 传给 ``sketch()``。

    字符串值只用于日志和证据；``point_m`` 才是定位依据。第一次起草图时按点找面并记下
    ``plane``；同一次操作里后面的草图（如沉孔第二刀）不再按点找面，而是在这个平面上找离点
    最近、外法向相同的面，``reuse_radius_m`` 是允许的最远距离（前一刀可能已把点所在处切掉）。
    """

    point_m: tuple[float, float, float]

    def __new__(cls, point_m: Sequence[float]):
        point = _vec(point_m, "face_point")
        obj = super().__new__(cls, "face@(%.3f,%.3f,%.3f)mm" % tuple(v * 1000.0 for v in point))
        obj.point_m = point
        obj.plane = None
        obj.reuse_radius_m = NEAR_MARGIN_M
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

    def feature_cylinders(self, feature: Any) -> list:
        """特征生成的圆柱面：[(轴上一点 m, 轴向, 半径 m)]（ICylinder.CylinderParams）。"""
        found = []
        for face in list(_member(feature, "GetFaces") or []):
            surface = _member(face, "GetSurface")
            if surface is None or not _member(surface, "IsCylinder"):
                continue
            params = [float(v) for v in list(_member(surface, "CylinderParams") or [])[:7]]
            if len(params) == 7:
                found.append((tuple(params[0:3]), tuple(params[3:6]), params[6]))
        return found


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
    if any(not _same_plane(geometry, other) or _dot(geometry.normal_m, other.normal_m) < 0.0
           for _face, other in planar[1:]):
        # 法向相反的共面面（两块实体贴面）也算交界：否则外法向随枚举顺序变
        raise RefPlaneError(f"坐标 {label} 落在几个面的交界（棱上或两实体贴合处），换一个面内的点")
    gap = abs(_dot(_sub(point_m, geometry.origin_m), geometry.normal_m))
    if gap > ON_FACE_TOL_M:
        raise RefPlaneError(f"坐标 {label} 不在面上，偏离 {gap * 1000.0:.3f} mm")
    if not ops.select_face(model, face):
        raise RefPlaneError(f"坐标 {label} 处的面选不中")
    return face, geometry


def select_face_on_plane(model: Any, plane: PlaneGeometry, point_m: Sequence[float], within_m: float,
                         ops: Optional[PlaneOps] = None) -> PlaneGeometry:
    """在已解析的平面上选面：离点 within_m 以内、与 plane 共面且外法向相同的面里最近的一个。"""
    ops = ops or PlaneOps()
    for distance, face in ops.faces_near(model, point_m, max(within_m, NEAR_MARGIN_M)):
        if distance > within_m:
            break
        geometry = ops.face_geometry(face)
        if geometry is None or _dot(geometry.normal_m, plane.normal_m) <= 0.0 or not _same_plane(plane, geometry):
            continue
        if not ops.select_face(model, face):
            raise RefPlaneError("原平面上的面选不中")
        return geometry
    raise RefPlaneError("坐标 (%s) mm 附近 %.3f mm 内找不到原来那个平面上的面" % (
        ", ".join("%g" % (v * 1000.0) for v in point_m), within_m * 1000.0))


def select_face_for_sketch(model: Any, target: Any, ops: Optional[PlaneOps] = None) -> PlaneGeometry:
    """``sw_part.start_sketch`` 用：选中 FaceSketchTarget（或面上一点，米）所在的平的面，返回其几何。

    同一个 FaceSketchTarget 只按点解析一次面，之后在记下的平面上找面（见 FaceSketchTarget）。
    """
    point_m = getattr(target, "point_m", target)
    plane = getattr(target, "plane", None)
    if plane is not None:
        return select_face_on_plane(model, plane, point_m, getattr(target, "reuse_radius_m", NEAR_MARGIN_M), ops)
    geometry = resolve_planar_face(model, [v * 1000.0 for v in point_m], ops)[1]
    if hasattr(target, "point_m"):
        target.plane = geometry
    return geometry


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
    warnings = []
    if feature_name and name != feature_name:
        warnings.append(f"改名为 {feature_name} 失败（可能已有同名特征），新参考面名是 {name}，起草图请用这个名字")

    try:
        actual = ops.feature_geometry(feature)
    except Exception as error:
        raise RefPlaneError(f"新参考面 {name} 回读失败（{error}），请检查后用 solidworks_delete_feature 删除") from error
    parallel = abs(_dot(actual.normal_m, base.normal_m))
    if abs(parallel - 1.0) > PARALLEL_TOL:
        raise RefPlaneError(f"新参考面 {name} 与基准不平行（法向点积 {parallel:.6f}），"
                            "请检查后用 solidworks_delete_feature 删除")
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
        **({"warnings": warnings} if warnings else {}),
    }


@dataclass(frozen=True)
class SketchFrame:
    """草图坐标系在模型里的原点和 X/Y/法向（米，单位向量）。"""

    origin_m: tuple[float, float, float]
    x_axis: tuple[float, float, float]
    y_axis: tuple[float, float, float]
    normal: tuple[float, float, float]

    def to_sketch(self, point_m: Sequence[float]) -> tuple[float, float, float]:
        """模型点 → (草图 x, 草图 y, 离草图平面的有符号距离)，米。"""
        rel = _sub(point_m, self.origin_m)
        return _dot(rel, self.x_axis), _dot(rel, self.y_axis), _dot(rel, self.normal)

    def to_model(self, x_m: float, y_m: float) -> tuple[float, float, float]:
        return tuple(o + x_m * a + y_m * b for o, a, b in zip(self.origin_m, self.x_axis, self.y_axis))

    def to_dict(self) -> dict:
        return {"origin_mm": _mm(self.origin_m), "x_axis": [round(v, 9) for v in self.x_axis],
                "y_axis": [round(v, 9) for v in self.y_axis], "normal": [round(v, 9) for v in self.normal]}


def sketch_frame(sketch: Any, ops: Optional[PlaneOps] = None) -> SketchFrame:
    """读草图坐标系；读不到报错。

    ModelToSketchTransform 按行向量约定 p_s = p_m·M + t：草图第 i 轴在模型里 = M 的第 i 列，
    草图原点在模型里 = -t·Mᵀ（第 j 分量 = -t·M 的第 j 行）。318 实测与面法向、标准面轴向一致。
    """
    ops = ops or PlaneOps()
    if sketch is None:
        raise RefPlaneError("读不到草图坐标系：没有活动草图")
    try:
        data = ops.sketch_transform_data(sketch)
    except Exception as error:
        raise RefPlaneError(f"读不到草图坐标系: {error}") from error
    if len(data) < 12:
        raise RefPlaneError("草图坐标变换数据异常")
    m = [data[0:3], data[3:6], data[6:9]]
    t = data[9:12]
    axes = [tuple(m[row][col] for row in range(3)) for col in range(3)]
    origin = tuple(-_dot(t, m[row]) for row in range(3))
    return SketchFrame(_vec(origin, "草图原点"), _unit(axes[0], "草图 X 轴"), _unit(axes[1], "草图 Y 轴"),
                       _unit(axes[2], "草图法向"))


def read_sketch_frame(sketch: Any, point_mm: Optional[Sequence[float]] = None, ops: Optional[PlaneOps] = None) -> Optional[dict]:
    """草图坐标系（见 sketch_frame）的字典；给 point_mm 时附带该点的草图坐标。读不到返回 None。"""
    try:
        frame = sketch_frame(sketch, ops)
    except Exception:
        return None
    result = frame.to_dict()
    if point_mm is not None:
        x, y, _z = frame.to_sketch([v / 1000.0 for v in point_mm])
        result["point_in_sketch_mm"] = [round(x * 1000.0, 6), round(y * 1000.0, 6)]
    return result


def place_points(sketch: Any, points: Sequence[Any], plane_name: Any, ops: Optional[PlaneOps] = None):
    """把草图点换算成草图 X/Y（米）。

    points 里 ModelPoint 是模型坐标（沿法向投影到草图平面），其余是草图坐标 (x, y)。
    返回 (草图坐标列表, 定位信息)；只给草图坐标且在标准面上时定位信息为 None，行为同旧版。
    有 ModelPoint 时读不到草图坐标系就报错；没有时读不到只是不返回坐标系。
    """
    has_model = any(isinstance(point, ModelPoint) for point in points)
    if not has_model and is_standard_plane(plane_name):
        return [tuple(point) for point in points], None
    try:
        frame = sketch_frame(sketch, ops)
    except RefPlaneError:
        if has_model:
            raise
        return [tuple(point) for point in points], {"sketch_frame": None}
    sketch_xy, items = [], []
    for point in points:
        if isinstance(point, ModelPoint):
            x, y, off = frame.to_sketch(point)
            items.append({"given": "model", "model_mm": _mm(frame.to_model(x, y)),
                          "sketch_mm": _mm((x, y)), "offset_from_plane_mm": round(off * 1000.0, 6)})
        else:
            x, y = float(point[0]), float(point[1])
            items.append({"given": "sketch", "model_mm": _mm(frame.to_model(x, y)), "sketch_mm": _mm((x, y))})
        sketch_xy.append((x, y))
    return sketch_xy, {"sketch_frame": frame.to_dict(), "points": items, "_frame": frame}


def check_feature_axes(feature: Any, placement: Optional[dict], radius_m: float, feature_label: str,
                       ops: Optional[PlaneOps] = None) -> Optional[list]:
    """按模型坐标给的点：回读特征的圆柱面，核对有半径 radius_m、轴平行草图法向、轴线过该点的面。

    只核对 given=model 的点；对不上报错（特征已建，提示删除）。返回每点的轴偏差。
    """
    if not placement or placement.get("_frame") is None:
        return None
    targets = [item for item in placement["points"] if item["given"] == "model"]
    if not targets:
        return None
    ops = ops or PlaneOps()
    frame = placement["_frame"]
    cylinders = [(origin, _unit(axis, "孔轴"), radius) for origin, axis, radius in ops.feature_cylinders(feature)
                 if abs(radius - radius_m) <= RADIUS_TOL_M]
    cylinders = [c for c in cylinders if abs(abs(_dot(c[1], frame.normal)) - 1.0) <= 1e-6]
    checks = []
    for item in targets:
        point = [v / 1000.0 for v in item["model_mm"]]
        best = None
        for origin, axis, _radius in cylinders:
            rel = _sub(point, origin)
            along = _dot(rel, axis)
            off = math.sqrt(max(_dot(rel, rel) - along * along, 0.0))
            best = off if best is None else min(best, off)
        if best is None:
            raise FeatureAxisError(f"{feature_label} 已建，但回读不到半径 {radius_m * 1000.0:g} mm、"
                                "轴沿草图法向的圆柱面（凸台可能整个长进了实体或方向反了），请检查后删除")
        if best > AXIS_TOL_M:
            raise FeatureAxisError(f"{feature_label} 已建，但轴线偏离给定点 {best * 1000.0:.4f} mm"
                                f"（给定 {item['model_mm']} mm），请删除后改用草图坐标")
        checks.append({"model_mm": item["model_mm"], "axis_offset_mm": round(best * 1000.0, 6)})
    return checks


def public_placement(placement: Optional[dict]) -> Optional[dict]:
    """去掉内部用的 SketchFrame 对象，便于序列化。"""
    if placement is None:
        return None
    return {key: value for key, value in placement.items() if not key.startswith("_")}
