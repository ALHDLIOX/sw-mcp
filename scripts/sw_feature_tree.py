"""只读：特征树、草图、文件依赖（issue #45）。

不打开、不激活、不改、不保存任何文档。本模块不依赖 pywin32，COM 对象一律按“属性或方法都可能”读取；
没在真机验证过的 COM 调用都收在 ``FeatureTreeOps`` 里，测试时整体替换。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from scripts import sw_documents
from scripts.sw_component_state import _member, _opt_member

SW_PART = 1
SW_ASSEMBLY = 2

INCLUDE_CHOICES = ("features", "sketches", "dependencies")

# 草图特征的类型名（GetTypeName2）：二维草图、三维草图
_SKETCH_TYPES = ("ProfileFeature", "3DProfileFeature")
# swConstrainedStatus_e：318 已验证 3 = 完全定义（sw_sketch_quality 同此取值），0 = 未知；其余值只原样返回
_SKETCH_FULLY_DEFINED = 3
_SKETCH_UNKNOWN = 0


def _names(features: Any) -> List[str]:
    """特征数组 → 名字列表；None 或读不到的元素跳过。"""
    names = []
    for item in list(features or ()):
        name = _opt_member(item, "Name") if item is not None else None
        if name:
            names.append(str(name))
    return names


def read_dependencies_raw(sw: Any, model: Any, path: str, traverse: bool) -> tuple:
    """读文档依赖，返回 (所用接口名, 原始数组)。

    真机待验证：ISldWorks.GetDocumentDependencies2(FileName, TraverseFlag, SearchFlag, AddReadOnlyInfo)
    的参数形态和返回（[名, 路径, 名, 路径, ...]）。该接口出错时退回 318 已用过的
    IModelDoc2.GetDependencies2(Traverse, SearchFlag, AddReadOnlyInfo)。
    """
    try:
        return "GetDocumentDependencies2", _member(sw, "GetDocumentDependencies2", path, bool(traverse), True, False)
    except Exception:
        return "GetDependencies2", _member(model, "GetDependencies2", bool(traverse), True, False)


@dataclass
class FeatureTreeOps:
    """真机待验证的 COM 调用；默认实现可在测试里整体替换。"""

    # 压缩状态。真机待验证：IFeature.IsSuppressed（有的版本是 IsSuppressed2）；读不到返回 None
    is_suppressed: Callable[[Any], Optional[bool]] = None  # type: ignore[assignment]
    # 父 / 子特征。真机待验证：IFeature.GetParents / GetChildren（无则返回 None）
    parents: Callable[[Any], Any] = None  # type: ignore[assignment]
    children: Callable[[Any], Any] = None  # type: ignore[assignment]
    # 草图对象。真机待验证：IFeature.GetSpecificFeature2 对 ProfileFeature 返回 ISketch
    sketch_of: Callable[[Any], Any] = None  # type: ignore[assignment]
    # 草图线段数。真机待验证：ISketch.GetSketchSegments（无线段时可能返回 None）
    segment_count: Callable[[Any], int] = None  # type: ignore[assignment]
    # 约束状态整数。真机待验证：ISketch.GetConstrainedStatus（swConstrainedStatus_e）
    constrained_status: Callable[[Any], Optional[int]] = None  # type: ignore[assignment]
    # 草图法向（模型坐标单位向量）。复用 sw_ref_plane.sketch_frame（ModelToSketchTransform，318 已验证）
    sketch_normal: Callable[[Any], Optional[List[float]]] = None  # type: ignore[assignment]
    # 文档依赖。见 read_dependencies_raw
    dependencies: Callable[[Any, Any, str, bool], tuple] = None  # type: ignore[assignment]
    # 文件是否存在（判缺失）
    file_exists: Callable[[str], bool] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.is_suppressed is None:
            def is_suppressed(feature: Any) -> Optional[bool]:
                try:
                    return bool(_member(feature, "IsSuppressed"))
                except Exception:
                    return None
            self.is_suppressed = is_suppressed
        if self.parents is None:
            self.parents = lambda feature: _member(feature, "GetParents")
        if self.children is None:
            self.children = lambda feature: _member(feature, "GetChildren")
        if self.sketch_of is None:
            self.sketch_of = lambda feature: _member(feature, "GetSpecificFeature2")
        if self.segment_count is None:
            self.segment_count = lambda sketch: len(list(_member(sketch, "GetSketchSegments") or ()))
        if self.constrained_status is None:
            self.constrained_status = lambda sketch: int(_member(sketch, "GetConstrainedStatus"))
        if self.sketch_normal is None:
            def sketch_normal(sketch: Any) -> Optional[List[float]]:
                from scripts import sw_ref_plane  # noqa: PLC0415  延迟导入，保持本模块离线可测
                return [round(v, 6) for v in sw_ref_plane.sketch_frame(sketch).normal]
            self.sketch_normal = sketch_normal
        if self.dependencies is None:
            self.dependencies = read_dependencies_raw
        if self.file_exists is None:
            self.file_exists = os.path.isfile


def resolve_target(sw: Any, active: Any, path: Optional[str]) -> Any:
    """目标文档：给了路径就必须已打开（不激活、不打开），否则用活动文档。只支持零件和装配体。"""
    if path:
        model = sw_documents.find_open_document(sw_documents.read_open_documents(sw), path)
        if model is None:
            raise RuntimeError(f"文档未打开: {path}；请先 solidworks_open_document。")
    else:
        model = active
        if model is None:
            raise RuntimeError("没有激活的文档。")
    if int(_member(model, "GetType")) not in (SW_PART, SW_ASSEMBLY):
        raise RuntimeError("只支持零件 (.SLDPRT) 和装配体 (.SLDASM)。")
    return model


def _iter_top_features(model: Any):
    """按特征树顺序走 FirstFeature / GetNextFeature。"""
    feature = _opt_member(model, "FirstFeature")
    while feature is not None:
        yield feature
        feature = _opt_member(feature, "GetNextFeature")


def _plane_info(parents: List[Any]) -> Dict[str, Any]:
    """草图所在的基准面或面。

    草图的父特征里有基准面（RefPlane）就是画在基准面上；否则取第一个非草图的父特征，
    当作面所属的特征。真机待验证：多个父特征（转换实体引用等）时的取舍。
    """
    for parent in parents:
        if str(_opt_member(parent, "GetTypeName2") or "") == "RefPlane":
            return {"kind": "plane", "name": str(_opt_member(parent, "Name") or "")}
    for parent in parents:
        if str(_opt_member(parent, "GetTypeName2") or "") not in _SKETCH_TYPES:
            return {"kind": "face", "feature": str(_opt_member(parent, "Name") or "")}
    return {"kind": "unknown"}


def _describe_sketch(feature: Any, feature_type: str, parents: List[Any], ops: FeatureTreeOps) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "name": str(_opt_member(feature, "Name") or ""),
        "type": feature_type,
        "placement": {"kind": "3d"} if feature_type == "3DProfileFeature" else _plane_info(parents),
        "segment_count": None,
        "constrained_status": None,
        "fully_defined": None,
    }
    try:
        sketch = ops.sketch_of(feature)
    except Exception:
        sketch = None
    if sketch is None:
        return info
    try:
        info["segment_count"] = int(ops.segment_count(sketch))
    except Exception:
        pass
    try:
        status = ops.constrained_status(sketch)
        info["constrained_status"] = status
        if status is not None and status != _SKETCH_UNKNOWN:
            info["fully_defined"] = status == _SKETCH_FULLY_DEFINED
    except Exception:
        pass
    if feature_type != "3DProfileFeature":
        try:
            normal = ops.sketch_normal(sketch)
        except Exception:
            normal = None
        if normal is not None:
            info["placement"]["normal"] = normal
    return info


def read_features_and_sketches(model: Any, include: List[str], max_features: int,
                               ops: FeatureTreeOps) -> Dict[str, Any]:
    """走一遍顶层特征树，按 include 返回 features / sketches；最多扫 max_features 个特征。"""
    want_features = "features" in include
    want_sketches = "sketches" in include
    features: List[Dict[str, Any]] = []
    sketches: List[Dict[str, Any]] = []
    scanned = 0
    truncated = False
    for feature in _iter_top_features(model):
        if scanned >= max_features:
            truncated = True
            break
        scanned += 1
        feature_type = str(_opt_member(feature, "GetTypeName2") or "")
        is_sketch = feature_type in _SKETCH_TYPES
        parents = list(ops.parents(feature) or ()) if (want_features or (want_sketches and is_sketch)) else []
        if want_features:
            features.append({
                "index": scanned,
                "name": str(_opt_member(feature, "Name") or ""),
                "type": feature_type,
                "suppressed": ops.is_suppressed(feature),
                "parents": _names(parents),
                "children": _names(ops.children(feature) or ()),
            })
        if want_sketches and is_sketch:
            sketches.append(_describe_sketch(feature, feature_type, parents, ops))
    result: Dict[str, Any] = {"scanned_features": scanned, "truncated": truncated}
    if want_features:
        result["features"] = features
    if want_sketches:
        result["sketches"] = sketches
    return result


def read_dependencies(sw: Any, model: Any, traverse: bool, ops: FeatureTreeOps) -> Dict[str, Any]:
    """文件依赖：名字、完整路径、是否缺失（路径为空或文件不存在）。"""
    path = str(_opt_member(model, "GetPathName") or "")
    if not path:
        raise RuntimeError("文档还没保存，没有文件依赖可读。")
    source, raw = ops.dependencies(sw, model, path, traverse)
    values = list(raw or ())
    if len(values) % 2:
        raise RuntimeError(f"依赖数组长度异常: {len(values)}（应为 名字/路径 成对）")
    items = []
    for index in range(0, len(values), 2):
        name = str(values[index] or "")
        dep_path = str(values[index + 1] or "")
        items.append({"name": name, "path": dep_path,
                      "missing": not dep_path or not ops.file_exists(dep_path)})
    return {
        "source": source,
        "traverse": bool(traverse),
        "total": len(items),
        "missing_count": sum(1 for item in items if item["missing"]),
        "items": items,
    }


def inspect_features(sw: Any, model: Any, include: List[str], max_features: int,
                     traverse_dependencies: bool = False,
                     ops: Optional[FeatureTreeOps] = None) -> Dict[str, Any]:
    """按 include 读特征树 / 草图 / 文件依赖，合并成一个结果。"""
    ops = ops or FeatureTreeOps()
    result: Dict[str, Any] = {}
    if "features" in include or "sketches" in include:
        result.update(read_features_and_sketches(model, include, max_features, ops))
    if "dependencies" in include:
        result["dependencies"] = read_dependencies(sw, model, traverse_dependencies, ops)
    return result
