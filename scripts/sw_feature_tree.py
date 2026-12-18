"""只读：特征树、草图、文件依赖（issue #45）。

不打开、不激活、不改、不保存任何文档。本模块不依赖 pywin32，COM 对象一律按“属性或方法都可能”读取；
没在真机验证过的 COM 调用都收在 ``FeatureTreeOps`` 里，测试时整体替换。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from scripts import sw_documents
from scripts.sw_com_errors import ReadGuard
from scripts.sw_component_state import _member, _opt_member

SW_PART = 1
SW_ASSEMBLY = 2

INCLUDE_CHOICES = ("features", "sketches", "dependencies")

# 草图特征的类型名（GetTypeName2）：二维草图、三维草图
_SKETCH_TYPES = ("ProfileFeature", "3DProfileFeature")
# swConstrainedStatus_e：1 未知、2 欠定义、3 完全定义、4 过定义、5 无解、6 解无效、7 自动求解关闭；没有 0。
# 1 和 7 说明读不出约束状态，fully_defined 给 None。
_SKETCH_FULLY_DEFINED = 3
_SKETCH_STATUS_UNREADABLE = (1, 7)
# swSelectType_e：GetReferenceEntity 返回的实体类型（2 面、4 基准面）；真机待验证
_SEL_FACES = 2
_SEL_DATUM_PLANES = 4
# 装配体里组件对应的特征类型。318 实测（SW 2024）：这种特征的 IFeature.IsSuppressed 恒为 False，
# 组件被压缩（手动压缩或文件缺失）也一样，压缩状态要从组件本身（GetSpecificFeature2 → IComponent2）读
_COMPONENT_FEATURE_TYPE = "Reference"
# 推断草图所在面时忽略的父特征类型（约束里引用原点很常见，不代表草图画在原点上）
_IGNORED_PARENT_TYPES = ("OriginProfileFeature",)


def _names(features: Any) -> List[str]:
    """特征数组 → 名字列表；None 或读不到的元素跳过。"""
    names = []
    for item in list(features or ()):
        name = _opt_member(item, "Name") if item is not None else None
        if name:
            names.append(str(name))
    return names


def read_dependencies_raw(sw: Any, model: Any, path: str, traverse: bool) -> tuple:
    """读文档依赖，返回 (所用接口名, 原始数组, 说明或 None)。

    真机待验证：ISldWorks.GetDocumentDependencies2(FileName, TraverseFlag, SearchFlag, AddReadOnlyInfo)
    的参数形态和返回（[名, 路径, 名, 路径, ...]）。该接口出错或返回空时，用 318 已用过的
    IModelDoc2.GetDependencies2(Traverse, SearchFlag, AddReadOnlyInfo) 核对：核对到了就用它的结果，
    核对也空就在说明里写明，核对出错则说明结果不可信；不把“主接口返回空”静默当成没有依赖。
    """
    note = None
    try:
        raw = _member(sw, "GetDocumentDependencies2", path, bool(traverse), True, False)
        if list(raw or ()):
            return "GetDocumentDependencies2", raw, None
        note = "GetDocumentDependencies2 返回空"
    except Exception:
        raw = _member(model, "GetDependencies2", bool(traverse), True, False)
        return "GetDependencies2", raw, "GetDocumentDependencies2 出错，已改用 GetDependencies2"
    try:
        raw = _member(model, "GetDependencies2", bool(traverse), True, False)
    except Exception:
        return "GetDocumentDependencies2", None, note + "，GetDependencies2 核对失败，空结果不可信"
    if list(raw or ()):
        return "GetDependencies2", raw, note + "，已改用 GetDependencies2"
    return "GetDocumentDependencies2", None, note + "，GetDependencies2 核对也为空"


@dataclass
class FeatureTreeOps:
    """真机待验证的 COM 调用；默认实现可在测试里整体替换。"""

    @staticmethod
    def visibility(feature: Any, kind: str) -> str:
        """318 实测：IFeature 与 IComponent2 的 Visible 枚举不同。"""
        try:
            if kind == _COMPONENT_FEATURE_TYPE:
                component = _member(feature, "GetSpecificFeature2")
                return {0: "hidden", 1: "shown"}.get(_member(component, "Visible"), "unknown")
            return {1: "hidden", 2: "shown"}.get(_member(feature, "Visible"), "unknown")
        except Exception:
            return "unknown"

    # 压缩状态。真机待验证：IFeature.IsSuppressed（有的版本是 IsSuppressed2）；读不到返回 None
    is_suppressed: Callable[[Any], Optional[bool]] = None  # type: ignore[assignment]
    # 组件特征（类型 Reference）的压缩状态：IFeature.GetSpecificFeature2 → IComponent2.IsSuppressed（318 已验证）
    component_suppressed: Callable[[Any], Optional[bool]] = None  # type: ignore[assignment]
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
    # 草图所在的参照实体。真机待验证：ISketch.GetReferenceEntity(out EntityType)，返回 (实体, swSelectType_e) 或 None
    reference_entity: Callable[[Any], Optional[tuple]] = None  # type: ignore[assignment]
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
        if self.component_suppressed is None:
            def component_suppressed(feature: Any) -> Optional[bool]:
                try:
                    component = _member(feature, "GetSpecificFeature2")
                    return None if component is None else bool(_member(component, "IsSuppressed"))
                except Exception:
                    return None
            self.component_suppressed = component_suppressed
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
        if self.reference_entity is None:
            def reference_entity(sketch: Any) -> Optional[tuple]:
                # EntityType 是 out 参数，要传 byref VARIANT（见 sw_component_state._empty_dispatch 的同类写法）
                import pythoncom  # noqa: PLC0415  仅真机路径需要
                from win32com.client import VARIANT  # noqa: PLC0415
                entity_type = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                entity = _member(sketch, "GetReferenceEntity", entity_type)
                return None if entity is None else (entity, int(entity_type.value))
            self.reference_entity = reference_entity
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


def _entity_name(entity: Any, kind: str) -> str:
    """参照实体 → 特征名：面取 IFace2.GetFeature 的特征，基准面直接取名字（IRefPlane 没有就取 GetFeature）。

    真机待验证：GetReferenceEntity 返回的是 IFace2 / IRefPlane / IFeature 里的哪一种。
    """
    if kind == "plane":
        name = _opt_member(entity, "Name")
        if name:
            return str(name)
    feature = _opt_member(entity, "GetFeature")
    return str(_opt_member(feature, "Name") or "") if feature is not None else ""


def _plane_info(sketch: Any, parents: Optional[List[Any]], ops: FeatureTreeOps) -> Dict[str, Any]:
    """草图所在的基准面或面，``source`` 写明怎么得到的。

    先用 ISketch.GetReferenceEntity（直接给出草图所在的面或基准面）；拿不到再按父特征推断。
    GetParents 是“父子关系”里的全部父特征，约束引用的基准面、别的特征也在里面，所以推断时去掉草图和原点，
    剩下恰好一个才下结论（基准面 → plane，其他 → face）；多于一个返回 ambiguous 加候选，不挑一个。
    """
    if sketch is not None:
        try:
            found = ops.reference_entity(sketch)
        except Exception:
            found = None
        if found is not None:
            entity, entity_type = found
            kind = {_SEL_FACES: "face", _SEL_DATUM_PLANES: "plane"}.get(entity_type)
            name = _entity_name(entity, kind) if kind else ""
            if name:
                key = "feature" if kind == "face" else "name"
                return {"kind": kind, key: name, "source": "GetReferenceEntity"}
    candidates = []
    for parent in parents or ():
        parent_type = str(_opt_member(parent, "GetTypeName2") or "")
        if parent_type not in _SKETCH_TYPES and parent_type not in _IGNORED_PARENT_TYPES:
            candidates.append((str(_opt_member(parent, "Name") or ""), parent_type))
    if len(candidates) == 1:
        name, parent_type = candidates[0]
        if parent_type == "RefPlane":
            return {"kind": "plane", "name": name, "source": "inferred"}
        return {"kind": "face", "feature": name, "source": "inferred"}
    if candidates:
        return {"kind": "ambiguous", "source": "inferred",
                "candidates": [{"name": name, "type": parent_type} for name, parent_type in candidates]}
    return {"kind": "unknown", "source": "inferred"}


def _describe_sketch(feature: Any, feature_type: str, parents: Optional[List[Any]], ops: FeatureTreeOps) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "name": str(_opt_member(feature, "Name") or ""),
        "type": feature_type,
        "placement": None,
        "segment_count": None,
        "constrained_status": None,
        "fully_defined": None,
    }
    try:
        sketch = ops.sketch_of(feature)
    except Exception:
        sketch = None
    if feature_type == "3DProfileFeature":
        info["placement"] = {"kind": "3d"}
    else:
        info["placement"] = _plane_info(sketch, parents, ops)
    if sketch is None:
        return info
    try:
        info["segment_count"] = int(ops.segment_count(sketch))
    except Exception:
        pass
    try:
        status = ops.constrained_status(sketch)
        info["constrained_status"] = status
        if status is not None and status not in _SKETCH_STATUS_UNREADABLE:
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


def _read_relation(read: Callable[[Any], Any], feature: Any, errors: List[str], label: str) -> Optional[List[Any]]:
    """读父或子特征数组；失败记进 errors 并返回 None，不影响别的特征。"""
    try:
        return list(read(feature) or ())
    except Exception as exc:
        errors.append(f"{label}: {exc}")
        return None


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
        errors: List[str] = []
        try:
            feature_type = str(_opt_member(feature, "GetTypeName2") or "")
        except Exception as exc:
            feature_type = ""
            errors.append(f"type: {exc}")
        is_sketch = feature_type in _SKETCH_TYPES
        need_parents = want_features or (want_sketches and is_sketch)
        parents = _read_relation(ops.parents, feature, errors, "parents") if need_parents else None
        if want_features:
            children = _read_relation(ops.children, feature, errors, "children")
            try:
                name = str(_opt_member(feature, "Name") or "")
            except Exception as exc:
                name = ""
                errors.append(f"name: {exc}")
            try:
                if feature_type == _COMPONENT_FEATURE_TYPE:
                    suppressed = ops.component_suppressed(feature)
                else:
                    suppressed = ops.is_suppressed(feature)
            except Exception:
                suppressed = None
            entry = {
                "index": scanned,
                "name": name,
                "type": feature_type,
                "suppressed": suppressed,
                "visible": ops.visibility(feature, feature_type),
                "parents": None if parents is None else _names(parents),
                "children": None if children is None else _names(children),
            }
            if errors:
                entry["error"] = "; ".join(errors)
            features.append(entry)
        if want_sketches and is_sketch:
            sketches.append(_describe_sketch(feature, feature_type, parents, ops))
    # SolidWorks 中途没了时 _opt_member 返回 None，遍历会像正常结束一样停下，这里再探一次
    guard = ReadGuard(lambda: _member(model, "FirstFeature"))
    guard.scanned = scanned
    guard.check()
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
    source, raw, note = ops.dependencies(sw, model, path, traverse)
    values = list(raw or ())
    if len(values) % 2:
        raise RuntimeError(f"依赖数组长度异常: {len(values)}（应为 名字/路径 成对）")
    items = []
    for index in range(0, len(values), 2):
        name = str(values[index] or "")
        dep_path = str(values[index + 1] or "")
        items.append({"name": name, "path": dep_path,
                      "missing": not dep_path or not ops.file_exists(dep_path)})
    info = {
        "source": source,
        "traverse": bool(traverse),
        "total": len(items),
        "missing_count": sum(1 for item in items if item["missing"]),
        "items": items,
    }
    if note:
        info["note"] = note
    return info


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
