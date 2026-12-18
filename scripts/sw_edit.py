"""Project-centric editing helpers: dimension discovery and local feature repair."""
from __future__ import annotations

try:
    from .sw_connect import create_empty_dispatch_variant, get_com_member
except ImportError:
    from sw_connect import create_empty_dispatch_variant, get_com_member


_FOLDER_TYPES = {
    "FavoriteFolder",
    "HistoryFolder",
    "SelectionSetFolder",
    "SensorFolder",
    "DocsFolder",
    "DetailCabinet",
    "InkMarkupFolder",
    "EnvFolder",
    "SolidBodyFolder",
    "SurfaceBodyFolder",
    "CommentsFolder",
    "EqnFolder",
    "MaterialFolder",
    "RefPlane",
    "OriginProfileFeature",
    "ConfigTableFolder",
    "Tables",
}

# swDeleteSelectionOptions_e
SW_DELETE_CHILDREN = 1
SW_DELETE_ABSORBED = 2

_SKETCH_TYPES = {"ProfileFeature", "3DProfileFeature"}

_DELETABLE_TYPES = {
    *_SKETCH_TYPES,
    "RevCut",
    "Sweep",
    "SweepCut",
    "Blend",
    "BlendCut",
    "Loft",
    "LoftCut",
    "Rib",
    "Extrusion",
    "ICE",
    "Cut",
    "Fillet",
    "Chamfer",
    "Revolve",
    "Shell",
    "Mirror",
    "Pattern",
    "HoleWzd",
}


def _feature_type(feature):
    try:
        return str(get_com_member(feature, "GetTypeName2") or "")
    except Exception:
        return ""


def _body_count(model):
    try:
        return len(get_com_member(model, "GetBodies2", 0, False) or ())
    except Exception:
        return None


def _feature_count(model):
    try:
        return int(get_com_member(model, "GetFeatureCount") or 0)
    except Exception:
        return None


def iter_features(model):
    feature = get_com_member(model, "FirstFeature")
    while feature is not None:
        yield feature
        feature = get_com_member(feature, "GetNextFeature")


def feature_dimensions(model, feature, limit=200):
    """@brief 读取单个特征的全部显示尺寸名称与当前值。"""
    entries = []
    try:
        dimension = get_com_member(feature, "GetFirstDisplayDimension")
    except Exception:
        return entries
    while dimension is not None and len(entries) < limit:
        try:
            name = str(get_com_member(dimension, "GetNameForSelection") or "")
        except Exception:
            name = ""
        if name:
            value_mm = None
            try:
                parameter = model.Parameter(name)
                if parameter is not None:
                    value_mm = round(float(parameter.SystemValue) * 1000.0, 4)
            except Exception:
                value_mm = None
            entries.append(
                {
                    "name": name,
                    "value_mm": value_mm,
                    "feature": str(get_com_member(feature, "Name") or ""),
                    "feature_type": _feature_type(feature),
                }
            )
        try:
            dimension = get_com_member(feature, "GetNextDisplayDimension", dimension)
        except Exception:
            break
    return entries


def list_feature_dimensions(model, feature_name, limit=200):
    """@brief 仅列出指定特征的尺寸，用于创建后立即返回可编辑参数名。"""
    for feature in iter_features(model):
        if str(get_com_member(feature, "Name") or "") == feature_name:
            return feature_dimensions(model, feature, limit=limit)
    return []


def list_dimensions(model, limit=200):
    """@brief 按特征树顺序列出全部可编辑尺寸（本地化名称，按名称去重）。"""
    limit = max(1, int(limit))
    dimensions = []
    seen = set()
    truncated = False
    for feature in iter_features(model):
        if _feature_type(feature) in _FOLDER_TYPES:
            continue
        for entry in feature_dimensions(model, feature, limit=limit):
            if entry["name"] in seen:
                continue
            if len(dimensions) >= limit:
                truncated = True
                break
            seen.add(entry["name"])
            dimensions.append(entry)
        if truncated:
            break
    return {
        "total": len(dimensions),
        "returned": len(dimensions),
        "truncated": truncated,
        "dimensions": dimensions,
    }


def find_feature(model, name):
    for feature in iter_features(model):
        if str(get_com_member(feature, "Name") or "") == name:
            return feature
    return None


def _snapshot(model):
    types, owners = {}, {}
    for feature in iter_features(model):
        name = str(get_com_member(feature, "Name"))
        types[name] = _feature_type(feature)
        child = get_com_member(feature, "GetFirstSubFeature", default=None)
        while child is not None:
            key = str(get_com_member(child, "Name"))
            types[key] = _feature_type(child)
            if types[key] in _SKETCH_TYPES:
                owners.setdefault(key, set()).add(name)
            child = get_com_member(child, "GetNextSubFeature", default=None)
    return types, owners


def _delete_selected(model, feature, name, feature_type, flags=0):
    model.ClearSelection2(True)
    selected = False
    try:
        selected = bool(feature.Select2(False, 0))
    except Exception:
        selected = False
    if not selected:
        entity_type = "SKETCH" if feature_type in _SKETCH_TYPES else "BODYFEATURE"
        selected = bool(
            get_com_member(model, "Extension").SelectByID2(
                name,
                entity_type,
                0,
                0,
                0,
                False,
                0,
                create_empty_dispatch_variant(),
                0,
            )
        )
    if not selected:
        raise RuntimeError(f"无法选中特征: {name}")

    try:
        if flags:
            extension = get_com_member(model, "Extension", default=None)
            delete = getattr(extension, "DeleteSelection2", None)
            if not callable(delete):
                raise RuntimeError("模型不支持 Extension.DeleteSelection2")
            delete(flags)
        else:
            model.EditDelete()
    finally:
        model.ClearSelection2(True)
    return bool(get_com_member(model, "EditRebuild3"))


def delete_feature(model, name, *, allow_sketch=True, delete_absorbed=False, delete_children=False):
    """默认仅删除指定特征，供凸台回滚保留草图。"""
    name = str(name or "").strip()
    if not name:
        raise ValueError("feature_name 不能为空")
    feature = find_feature(model, name)
    if feature is None:
        raise LookupError(f"找不到特征: {name}")
    feature_type = _feature_type(feature)
    if feature_type in _FOLDER_TYPES:
        raise ValueError(f"拒绝删除系统文件夹或基准: {name} ({feature_type})")
    if feature_type in _SKETCH_TYPES and not allow_sketch:
        raise ValueError(f"拒绝删除草图特征: {name}；如需删除请显式允许草图")
    if feature_type not in _DELETABLE_TYPES:
        raise ValueError(f"不支持自动删除该特征类型: {name} ({feature_type})")

    bodies_before = _body_count(model)
    features_before = _feature_count(model)
    before, owners = _snapshot(model)
    sketches = [key for key, parents in owners.items() if name in parents]
    flags = (SW_DELETE_ABSORBED if delete_absorbed else 0) | (SW_DELETE_CHILDREN if delete_children else 0)
    rebuild = _delete_selected(model, feature, name, feature_type, flags)
    after, remaining_owners = _snapshot(model)
    shared = set()
    if delete_absorbed and name not in after:
        for sketch in sketches:
            # 不强制删除共享草图或仍被其他特征吸收的草图。
            if sketch not in after:
                continue
            if owners[sketch] != {name} or sketch in remaining_owners:
                shared.add(sketch)
                continue
            residual = find_feature(model, sketch)
            if residual is not None and _feature_type(residual) == before[sketch]:
                try:
                    children = get_com_member(residual, "GetChildren")
                except Exception:
                    # 无法确认引用关系时，保留草图并报告清理失败。
                    continue
                if children:
                    shared.add(sketch)
                    continue
                rebuild = _delete_selected(model, residual, sketch, before[sketch])
                after, remaining_owners = _snapshot(model)

    features_after = _feature_count(model)
    gone = name not in after
    kept = [key for key in sketches if key in after]
    failed = [key for key in kept if delete_absorbed and gone and key not in shared]
    removed = [key for key in dict.fromkeys([name, *before]) if key not in after]
    error = None
    if not gone:
        error = f"删除失败，特征仍存在: {name}"
    elif failed:
        error = f"特征已删除，但吸收草图仍存在: {failed}"
    return {
        "success": error is None,
        **({"error": error} if error else {}),
        "feature": name,
        "type": feature_type,
        "delete_absorbed": delete_absorbed,
        "delete_children": delete_children,
        "sketch_kept": bool(kept),
        "retained_shared_sketches": [key for key in kept if key in shared],
        "failed_sketches": failed,
        "deleted_features": removed,
        "deleted_sketches": [key for key in removed if before.get(key) in _SKETCH_TYPES],
        "feature_name": name,
        "feature_type": feature_type,
        "deleted": gone,
        "rebuild": rebuild,
        "features_before": features_before,
        "features_after": features_after,
        "bodies_before": bodies_before,
        "bodies_after": _body_count(model),
    }
