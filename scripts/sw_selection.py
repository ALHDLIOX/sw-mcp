"""读取当前选择（issue #30）：只读，不改选择集。

本模块不依赖 pywin32，COM 成员一律按“属性或方法都可能”读取；
几何换算集中在纯函数里，COM 调用集中在可注入的 ``SelectionOps``，测试时整体替换。
真机待验证的调用在各函数 docstring 里标明。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

M_TO_MM = 1000.0

# swSelectType_e 常见取值；其余只给数值（真机待验证枚举值）
SELECT_TYPE_NAMES: Dict[int, str] = {
    1: "edge", 2: "face", 3: "vertex", 4: "datum_plane", 5: "datum_axis", 6: "datum_point",
    9: "sketch", 10: "sketch_segment", 11: "sketch_point", 14: "dimension",
    20: "component", 21: "mate", 22: "feature",
}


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


def _opt(obj: Any, name: str, *args: Any) -> Any:
    """读取可能不存在或读失败的成员；失败返回 None。"""
    try:
        return _member(obj, name, *args)
    except Exception:  # noqa: BLE001  可选字段读失败不影响其余内容
        return None


def _mm(values: Sequence[float]) -> List[float]:
    return [round(float(v) * M_TO_MM, 6) for v in values]


def _unit(values: Sequence[float]) -> List[float]:
    return [round(float(v), 9) for v in values]


def transform_point(data: Sequence[float], point: Sequence[float]) -> List[float]:
    """按组件变换 ArrayData（GetTotalTransform / Transform2）把部件坐标点（米）换到装配体坐标。

    约定同 list_components：[0:9] 行 i = 部件第 i 轴在装配体里的方向（行向量），
    [9:12] 平移（米），[12] 缩放。
    """
    scale = float(data[12]) if len(data) > 12 else 1.0
    return [
        scale * sum(float(point[i]) * float(data[i * 3 + j]) for i in range(3)) + float(data[9 + j])
        for j in range(3)
    ]


def transform_vector(data: Sequence[float], vector: Sequence[float]) -> List[float]:
    """方向向量只旋转，不平移、不缩放。"""
    return [sum(float(vector[i]) * float(data[i * 3 + j]) for i in range(3)) for j in range(3)]


@dataclass
class SelectionOps:
    """会碰 COM 的小函数；默认实现真机待验证，测试里整体替换。"""

    # SelectionManager.GetSelectedObjectCount2(-1)
    count: Callable[[Any], int] = None  # type: ignore[assignment]
    # GetSelectedObjectType3(index, -1)
    type_of: Callable[[Any, int], int] = None  # type: ignore[assignment]
    # GetSelectedObject6(index, -1)
    object_of: Callable[[Any, int], Any] = None  # type: ignore[assignment]
    # GetSelectedObjectsComponent4(index, -1)
    component_of: Callable[[Any, int], Any] = None  # type: ignore[assignment]
    # GetSelectionPoint2(index, -1)，米；没有选择点时可能返回 None / 空
    point_of: Callable[[Any, int], Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.count is None:
            self.count = lambda mgr: int(_member(mgr, "GetSelectedObjectCount2", -1))
        if self.type_of is None:
            self.type_of = lambda mgr, i: int(_member(mgr, "GetSelectedObjectType3", i, -1))
        if self.object_of is None:
            self.object_of = lambda mgr, i: _member(mgr, "GetSelectedObject6", i, -1)
        if self.component_of is None:
            self.component_of = lambda mgr, i: _member(mgr, "GetSelectedObjectsComponent4", i, -1)
        if self.point_of is None:
            self.point_of = lambda mgr, i: _member(mgr, "GetSelectionPoint2", i, -1)


def _component_transform(component: Any) -> Optional[List[float]]:
    """组件到顶层装配体的变换 ArrayData；读不到返回 None。

    先读 GetTotalTransform(False)（按定义是到顶层的总变换，子装配体里的组件也对），
    读不到再回退 Transform2。真机待验证。
    """
    for name, args in (("GetTotalTransform", (False,)), ("Transform2", ())):
        transform = _opt(component, name, *args)
        data = _opt(transform, "ArrayData") if transform is not None else None
        if data is not None:
            data = [float(v) for v in data]
            if len(data) >= 12:
                return data
    return None


def _to_asm_point(data: Optional[Sequence[float]], p: Sequence[float]) -> List[float]:
    return _mm(transform_point(data, p) if data else p)


def _to_asm_vec(data: Optional[Sequence[float]], v: Sequence[float]) -> List[float]:
    return _unit(transform_vector(data, v) if data else v)


def _with_warning(result: Dict[str, Any], warning: Optional[str]) -> Dict[str, Any]:
    if warning:
        result["warning"] = warning
    return result


def face_geometry(face: Any, data: Optional[Sequence[float]]) -> Dict[str, Any]:
    """面几何：圆柱 / 圆锥给轴线和半径，平面给法向和面上一点，其余只标 surface。

    真机待验证：ISurface.IsCylinder / IsCone / IsPlane，
    CylinderParams = [原点3, 轴3, 半径]，ConeParams = [原点3, 轴3, 半径, 半角, …]，
    PlaneParams = [法向3, 点3]；FaceInSurfaceSense 为 True 时平面法向取反成外法向
    （同 sw_edge_select._face_outward_plane_normal，318 已实测），圆柱 / 圆锥 internal=该值。
    FaceInSurfaceSense 读失败时不当 False：平面 outward_normal=None、另给原始 surface_normal，
    圆柱 / 圆锥 internal=None，并在返回值里带 warning。
    部件内几何用组件总变换（见 _component_transform）换到装配体坐标
    （若 SW 在装配体上下文里已返回装配体坐标，会被二次变换，需真机核对）。
    """
    surface = _member(face, "GetSurface")
    if surface is None:
        return {"surface": None}
    # FaceInSurfaceSense 为 True：面法向与曲面法向相反（平面），圆柱 / 圆锥为内壁（孔）
    raw_sense = _opt(face, "FaceInSurfaceSense")
    sense = None if raw_sense is None else bool(raw_sense)
    warning = None if sense is not None else "FaceInSurfaceSense 读取失败，方向和内外壁未校正"
    if bool(_member(surface, "IsCylinder")):
        p = [float(v) for v in _member(surface, "CylinderParams")]
        return {"surface": "cylinder", "axis_point_mm": _to_asm_point(data, p[0:3]),
                "axis_direction": _to_asm_vec(data, p[3:6]),
                "radius_mm": round(p[6] * M_TO_MM * (data[12] if data and len(data) > 12 else 1.0), 6),
                "internal": sense, **({"warning": warning} if warning else {})}
    if bool(_opt(surface, "IsCone")):
        p = [float(v) for v in _member(surface, "ConeParams")]
        return {"surface": "cone", "axis_point_mm": _to_asm_point(data, p[0:3]),
                "axis_direction": _to_asm_vec(data, p[3:6]),
                "radius_mm": round(p[6] * M_TO_MM * (data[12] if data and len(data) > 12 else 1.0), 6),
                "half_angle_deg": round(math.degrees(p[7]), 6) if len(p) > 7 else None,
                "internal": sense, **({"warning": warning} if warning else {})}
    if bool(_opt(surface, "IsPlane")):
        p = [float(v) for v in _member(surface, "PlaneParams")]
        result = {"surface": "plane", "point_mm": _to_asm_point(data, p[3:6]),
                  "face_in_surface_sense": sense}
        if sense is None:
            result["outward_normal"] = None
            result["surface_normal"] = _to_asm_vec(data, p[0:3])
        else:
            result["outward_normal"] = _to_asm_vec(data, [-v for v in p[0:3]] if sense else p[0:3])
        return _with_warning(result, warning)
    return {"surface": "other"}


def _vertex_point(vertex: Any) -> Optional[List[float]]:
    if vertex is None:
        return None
    point = _opt(vertex, "GetPoint")
    return [float(v) for v in point] if point is not None else None


def edge_geometry(edge: Any, data: Optional[Sequence[float]]) -> Dict[str, Any]:
    """边几何：两个端点；直线边 / 圆弧边标出 curve，圆弧给圆心和半径。

    真机待验证：IEdge.GetStartVertex / GetEndVertex → IVertex.GetPoint，
    ICurve.IsLine / IsCircle，CircleParams = [圆心3, 轴3, 半径]。
    """
    result: Dict[str, Any] = {}
    start = _vertex_point(_opt(edge, "GetStartVertex"))
    end = _vertex_point(_opt(edge, "GetEndVertex"))
    result["start_mm"] = _to_asm_point(data, start) if start else None
    result["end_mm"] = _to_asm_point(data, end) if end else None
    curve = _opt(edge, "GetCurve")
    if curve is not None and bool(_opt(curve, "IsLine")):
        result["curve"] = "line"
    elif curve is not None and bool(_opt(curve, "IsCircle")):
        p = [float(v) for v in _member(curve, "CircleParams")]
        result["curve"] = "arc"
        result["center_mm"] = _to_asm_point(data, p[0:3])
        result["radius_mm"] = round(p[6] * M_TO_MM * (data[12] if data and len(data) > 12 else 1.0), 6)
    else:
        result["curve"] = "other" if curve is not None else None
    return result


def vertex_geometry(vertex: Any, data: Optional[Sequence[float]]) -> Dict[str, Any]:
    point = _vertex_point(vertex)
    return {"point_mm": _to_asm_point(data, point) if point else None}


def _feature_name(obj: Any, type_code: int) -> Optional[str]:
    """所属特征名，拿不到给 None。真机待验证：IFace2.GetFeature → IFeature.Name，边用 GetTwoAdjacentFaces2 第一个面；
    选中项本身是特征时直接读 Name。"""
    try:
        if type_code in (22, 4, 5, 6, 9):
            return _opt(obj, "Name")
        if type_code in (1, 3):
            # 边 / 顶点没有 GetFeature：取相邻面（顶点先取其第一条边）的特征
            edge = obj
            if type_code == 3:
                edges = _opt(obj, "GetEdges")
                edge = list(edges)[0] if edges else None
            faces = _opt(edge, "GetTwoAdjacentFaces2") if edge is not None else None
            obj = list(faces)[0] if faces else None
            if obj is None:
                return None
        feature = _opt(obj, "GetFeature")
        return _opt(feature, "Name") if feature is not None else None
    except Exception:  # noqa: BLE001
        return None


def describe_item(mgr: Any, index: int, ops: SelectionOps) -> Dict[str, Any]:
    """读一个选中项；任何一步读失败只影响该项，由调用方写 error。"""
    type_code = ops.type_of(mgr, index)
    item: Dict[str, Any] = {"index": index, "type": type_code,
                            "type_name": SELECT_TYPE_NAMES.get(type_code)}
    component = ops.component_of(mgr, index)
    if component is not None:
        item["component"] = {"name": _opt(component, "Name2"), "path": _opt(component, "GetPathName")}
    else:
        item["component"] = None
    point = ops.point_of(mgr, index)
    point = [float(v) for v in point] if point is not None and len(point) >= 3 else None
    # 从 FeatureManager 树里选的项没有有效选择点，SW 返回全零，按 null 处理
    item["selection_point_mm"] = _mm(point[:3]) if point and any(point[:3]) else None
    obj = ops.object_of(mgr, index)
    # 组件内的实体几何是部件坐标；组件本身被选中时没有几何
    data = _component_transform(component) if component is not None and type_code != 20 else None
    geometry: Dict[str, Any] = {}
    if obj is not None:
        if type_code == 2:
            geometry = face_geometry(obj, data)
        elif type_code == 1:
            geometry = edge_geometry(obj, data)
        elif type_code == 3:
            geometry = vertex_geometry(obj, data)
    warning = geometry.pop("warning", None) if geometry else None
    item["geometry"] = geometry or None
    if warning:
        item["warning"] = warning
    item["feature"] = _feature_name(obj, type_code) if obj is not None else None
    return item


def get_selection(model: Any, max_items: int = 50, ops: Optional[SelectionOps] = None) -> Dict[str, Any]:
    """读活动文档的选择集。某项读失败时该项带 error，其余照常；无选择返回空列表。"""
    ops = ops or SelectionOps()
    mgr = _member(model, "SelectionManager")
    total = int(ops.count(mgr))
    items: List[Dict[str, Any]] = []
    for index in range(1, min(total, max_items) + 1):  # SelectionManager 索引从 1 开始
        try:
            items.append(describe_item(mgr, index, ops))
        except Exception as exc:  # noqa: BLE001  单项失败不影响其余项
            items.append({"index": index, "error": str(exc)[:200]})
    return {"count": total, "items": items, "truncated": total > max_items}
