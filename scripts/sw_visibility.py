"""List and change sketch/reference visibility without opening or saving documents."""
import ntpath

from scripts.sw_component_state import _member, _opt_member
from scripts.sw_feature_tree import FeatureTreeOps, SW_ASSEMBLY, _iter_top_features, _SKETCH_TYPES

TYPES = _SKETCH_TYPES + ("RefPlane", "RefAxis", "RefPoint", "CoordSys")
REMINDER = "已修改内存中的显隐状态且未保存；如需落盘，请确认后自底向上保存修改的文档，并在父装配中重建重存（可用 solidworks_rebuild_check）。隐藏草图会改变 GetPartBox 包围盒，核对几何不变请比对体积与组件变换。"


def _key(path):
    return ntpath.normcase(ntpath.normpath(path)) if path else ""


def _documents(root, recursive):
    docs = {}
    skipped = []

    def add(model, name=None):
        path = _member(model, "GetPathName") or ""
        key = _key(path) or (id(model) if name is not None else "")
        if key not in docs:
            docs[key] = (model, dict(document_path=path, document_title=_opt_member(model, "GetTitle") or "",
                                     component_names=[]))
        if name is not None:
            docs[key][1]["component_names"].append(name)

    add(root)
    if recursive and _member(root, "GetType") == SW_ASSEMBLY:
        # TopLevelOnly=False includes nested instances with qualified Name2.
        for component in _member(root, "GetComponents", False) or ():
            name = ""
            try:
                name = _member(component, "Name2")
                state = _opt_member(component, "GetSuppression2")
                if state in (1, 4):
                    reason = "lightweight"
                elif state == 0 or (state is None and _member(component, "IsSuppressed")):
                    reason = "suppressed"
                else:
                    model = _member(component, "GetModelDoc2")
                    if model is not None:
                        add(model, name)
                        continue
                    reason = "unloaded"
            except Exception as exc:
                reason = str(exc)
            skipped.append(dict(component_name=name, reason=reason))
    return docs, skipped


def _features(docs, types):
    if types is not None and (not types or set(types).difference(TYPES)):
        raise ValueError(f"types must be a nonempty subset of {TYPES}")
    for key, (model, info) in docs.items():
        for feature in _iter_top_features(model):
            kind = _member(feature, "GetTypeName2")
            if kind in (types or TYPES):
                row = dict(info, feature_type=kind, feature_name=_member(feature, "Name"),
                           visible=FeatureTreeOps.visibility(feature, kind))
                yield key, model, feature, row


def list_visible(root, types=None, recursive=True):
    docs, skipped = _documents(root, recursive)
    rows = [row for _, _, _, row in _features(docs, types) if row["visible"] == "shown"]
    return dict(features=rows, skipped_components=skipped)


def _change(model, feature, kind, visible):
    if not feature.Select2(False, 0):
        raise RuntimeError("Select2 failed")
    try:
        if kind in _SKETCH_TYPES:
            _member(model, "UnblankSketch" if visible else "BlankSketch")
        else:
            _member(model, "UnBlankRefGeom" if visible else "BlankRefGeom")
    finally:
        clear = getattr(model, "ClearSelection2", None)
        if clear:
            clear(True)


def set_visibility(root, hide_all=False, targets=None, visible=False, types=None, recursive=True):
    if hide_all:
        if visible or targets is not None:
            raise ValueError("hide_all cannot be combined with visible=true or targets")
    elif not targets or types is not None:
        raise ValueError("Specify targets or hide_all=true. types requires hide_all=true.")
    root_key = _key(_member(root, "GetPathName"))
    pending = {(_key(t.get("document_path")) or root_key, t["feature_name"]): t for t in targets or []}
    docs, skipped = _documents(root, recursive if hide_all else any(k != root_key for k, _ in pending))
    changed, failed, unchanged, modified = [], [], [], []
    desired = "shown" if visible else "hidden"
    # Finish scanning before changing selection or modifying any document.
    for key, model, feature, row in list(_features(docs, types)):
        if hide_all:
            if row["visible"] != "shown":
                continue
        elif pending.pop((key, row["feature_name"]), None) is None:
            continue
        if row["visible"] == desired:
            unchanged.append(row)
            continue
        error = None
        try:
            _change(model, feature, row["feature_type"], visible)
        except Exception as exc:
            error = str(exc)
        row["before"] = row["visible"]
        row["visible"] = FeatureTreeOps.visibility(feature, row["feature_type"])
        if row["visible"] == desired:
            if row["document_path"] not in modified:
                modified.append(row["document_path"])
        if error or row["visible"] != desired:
            failed.append(dict(row, error=error or f"Visible readback expected {desired}"))
        else:
            changed.append(row)
    failed.extend(dict(t, error="Document or supported feature not found") for t in pending.values())
    return dict(changed=changed, failed=failed, unchanged=unchanged, modified_documents=modified,
                skipped_components=skipped, reminder=REMINDER if modified else "")
