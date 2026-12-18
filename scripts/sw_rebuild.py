"""Session diagnostics around EditRebuild3 and opt-in backed-up saves."""
from datetime import datetime
import math
from pathlib import Path
import shutil

from .sw_documents import _describe, get_com_member, normalize_path, read_open_documents


def _snapshot(sw):
    rows = {}
    for doc in read_open_documents(sw):
        row = _describe(doc)
        key = normalize_path(row["path"]) or ("unsaved", row["title"])
        rows[key] = (doc, row)
    return rows


def _geometry(model):
    from .sw_measure import collect_bounding_box, read_volume_mm3

    kind = get_com_member(model, "GetType")
    if kind == 1:
        box = collect_bounding_box(model)
        return {"volume_mm3": [read_volume_mm3(model)],
                "bounds_mm": box["min_corner_mm"] + box["max_corner_mm"]}
    if kind != 2:
        raise ValueError("Geometry check requires a part or assembly")
    result = {}
    components = model.GetComponents(False)
    if components is None:
        raise ValueError("Component list unavailable")
    for component in components:
        name = get_com_member(component, "Name2")
        matrix = get_com_member(get_com_member(component, "Transform2"), "ArrayData")
        if not matrix or not name or name in result:
            raise ValueError(f"Invalid component snapshot: {name}")
        result[name] = list(matrix)
    return result


def _compare(before, after):
    return [{"item": key, "before": before.get(key), "after": after.get(key)}
            for key in sorted(before.keys() | after.keys())
            if key not in before or key not in after or len(before[key]) != len(after[key])
            or any(abs(a - b) > 1e-6 for a, b in zip(before[key], after[key]))]


def _ordered(rows, allowed, skipped):
    # Name2 includes the full instance hierarchy. Use maximum depth for shared parts.
    depths = {}
    candidates = []
    for key, (doc, row) in rows.items():
        if row["type"] == 2:
            for component in doc.GetComponents(False) or ():
                path = normalize_path(get_com_member(component, "GetPathName"))
                depth = get_com_member(component, "Name2").count("/") + 1
                depths[path] = max(depths.get(path, 0), depth)
        if not row["dirty"]:
            continue
        if not row["path"]:
            reason = "no_path"
        elif allowed is not None and key not in allowed:
            reason = "outside_only_paths"
        elif row["read_only"]:
            reason = "read_only"
        elif not Path(row["path"]).is_file():
            reason = "missing_file"
        else:
            candidates.append(key)
            continue
        skipped.append({"path": row["path"], "title": row["title"], "reason": reason})
    return sorted(candidates, key=lambda k: (rows[k][1]["type"], -depths.get(k, 0), k))


def _backup(source, root):
    source = source.absolute()
    # Keep drive/UNC identities distinct and create each destination exclusively.
    drive = source.drive.replace(":", "").replace("\\", "_") or "root"
    target = root / drive / Path(*source.parts[1:])
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("Unsafe backup path")
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    return str(target)


def rebuild_check(sw, model, *, save_dirty=False, backup_dir=None, check_geometry=True,
                  only_paths=None, allow_save_on_geometry_change=False):
    result = dict(status="ok", backups=[], saved=[], skipped=[], failed=[],
                  geometry_changed=None, geometry_diffs=[], geometry_errors=[])

    def geometry():
        if check_geometry:
            try:
                values = _geometry(model)
                if not all(math.isfinite(x) for series in values.values() for x in series):
                    raise ValueError("Non-finite geometry")
                return values
            except Exception as exc:
                result["geometry_errors"].append(str(exc))
        return None

    before = _snapshot(sw)
    initial = geometry()
    rebuilt = get_com_member(model, "EditRebuild3")
    after = _snapshot(sw)
    final = geometry()
    for phase, rows in (("before", before), ("after", after)):
        for flag in ("dirty", "needs_rebuild"):
            result[f"{flag}_{phase}"] = [row["path"] or row["title"]
                                       for _, row in rows.values() if row[flag]]
    result["newly_dirty"] = [row["path"] or row["title"] for key, (_, row) in after.items()
                             if row["dirty"] and (key not in before or not before[key][1]["dirty"])]
    if initial is not None and final is not None:
        result["geometry_diffs"] = _compare(initial, final)
        result["geometry_changed"] = bool(result["geometry_diffs"])
    if not isinstance(rebuilt, int) or not rebuilt:
        return dict(result, status="failed", message="EditRebuild3 failed")
    if not save_dirty:
        return result
    if result["geometry_errors"] or (result["geometry_changed"] and not allow_save_on_geometry_change):
        return dict(result, status="blocked", message="Geometry changed or unavailable. Review manually before saving.")

    from .sw_connect import save_document

    active = get_com_member(model, "GetPathName")
    if not backup_dir and not active:
        return dict(result, status="blocked", message="Specify backup_dir for an unsaved active document")
    root = Path(backup_dir) if backup_dir else Path(active).parent / datetime.now().strftime("_rebuild_backup_%Y%m%d_%H%M%S")
    allowed = None if only_paths is None else {normalize_path(p) for p in only_paths}
    keys = _ordered(after, allowed, result["skipped"])
    # Finish every backup before writing the first document. Stop on child failures.
    for stage in ("backup", "save"):
        for index, key in enumerate(keys):
            doc, row = after[key]
            path = row["path"]
            try:
                if stage == "backup":
                    result["backups"].append({"path": path, "backup": _backup(Path(path), root)})
                else:
                    if normalize_path(get_com_member(doc, "GetPathName")) != key:
                        raise ValueError("Document path changed")
                    if not save_document(doc):
                        raise RuntimeError("Save3 failed")
                    result["saved"].append(path)
            except Exception as exc:
                result["failed"].append(dict(path=path, stage=stage, error=str(exc)))
                remaining = keys if stage == "backup" else keys[index + 1:]
                result["skipped"].extend(dict(path=after[k][1]["path"], reason="aborted")
                                         for k in remaining if k != key)
                return dict(result, status="failed")
    return result
