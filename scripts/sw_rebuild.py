"""Session diagnostics around EditRebuild3 and opt-in backed-up saves."""
from datetime import datetime
from graphlib import TopologicalSorter
import math
import os
from pathlib import Path
import shutil

from .sw_documents import _describe, get_com_member, read_open_documents


def _path_key(path):
    # COM paths are literal. Never expand variables or fold distinct Unicode names.
    return os.path.normcase(os.path.abspath(path))


def _snapshot(sw):
    rows = {}
    for doc in read_open_documents(sw):
        row = _describe(doc)
        path = row["path"]
        key = _path_key(path) if path else ("unsaved", row["title"])
        if key in rows or (path and not os.path.isabs(path)):
            raise ValueError(f"Ambiguous document path: {path or row['title']}")
        rows[key] = (doc, row)
    return rows


def _geometry(model):
    from .sw_measure import collect_bounding_box, read_volume_mm3

    kind = get_com_member(model, "GetType")
    if kind == 1:
        box = collect_bounding_box(model)
        if box["errors"]:
            raise ValueError(f"Part bounds unavailable: {box['errors']}")
        volume = read_volume_mm3(model)
        if volume is None:
            raise ValueError("Part volume unavailable")
        return {"volume_mm3": [volume],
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


def _part_references(model, rows, *, configurations):
    """Group all nested instances by literal part path in the active assembly."""
    references = {}
    components = model.GetComponents(False)
    if components is None:
        raise ValueError("Component list unavailable")
    for component in components:
        path = get_com_member(component, "GetPathName")
        if not path:
            continue
        key = _path_key(path)
        if key not in rows or rows[key][1]["type"] != 1:
            continue
        names = references.setdefault(key, set())
        if configurations:
            try:
                name = get_com_member(component, "ReferencedConfiguration")
            except Exception:
                name = None
            names.add(name or "<unknown>")
    return references


def _configuration_errors(model, rows, candidates):
    references = _part_references(model, rows, configurations=True)
    for key in candidates:
        if key not in references:
            continue
        doc, row = rows[key]
        try:
            manager = get_com_member(doc, "ConfigurationManager")
            active = get_com_member(get_com_member(manager, "ActiveConfiguration"), "Name")
        except Exception:
            active = None
        uncovered = references[key] - {active}
        if uncovered:
            yield (f"{row['path']}: active configuration {active or '<unknown>'}, "
                   f"uncovered configurations: {', '.join(sorted(uncovered))}")


def _compare(before, after):
    return [{"item": key, "before": before.get(key), "after": after.get(key)}
            for key in sorted(before.keys() | after.keys())
            if key not in before or key not in after or len(before[key]) != len(after[key])
            or any(abs(a - b) > 1e-6 for a, b in zip(before[key], after[key]))]


def _candidates(rows, allowed, skipped):
    candidates = []
    for key, (_, row) in rows.items():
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
    return candidates


def _ordered(rows, candidates):
    # Query each assembly in its own configuration, including clean intermediates.
    # Instance depth in another assembly does not establish document dependencies.
    graph = TopologicalSorter()
    # Prefer parts when independent documents become ready together.
    for key, (_, row) in rows.items():
        if row["type"] == 1:
            graph.add(key)
    for key, (doc, row) in rows.items():
        graph.add(key)
        if row["type"] == 2:
            for component in doc.GetComponents(True) or ():
                path = get_com_member(component, "GetPathName")
                if not path:
                    continue
                if not os.path.isabs(path):
                    raise ValueError(f"Ambiguous component path: {path}")
                child = _path_key(path)
                if child in rows:
                    graph.add(key, child)
    selected = set(candidates)
    return [key for key in graph.static_order() if key in selected]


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
    result = dict(status="ok", backups=[], saved_paths=[], skipped=[], failed=[],
                  geometry_changed=None, geometry_diffs=[], geometry_errors=[])

    allowed = None if only_paths is None else {_path_key(p) for p in only_paths}
    assembly = get_com_member(model, "GetType") == 2

    def geometry(rows):
        snapshots = {}
        if not check_geometry:
            return snapshots
        targets = {None: model}
        if assembly:
            # Any session part may become a save candidate. Diagnostics only need referenced parts.
            try:
                keys = rows if save_dirty else _part_references(model, rows, configurations=False)
            except Exception as exc:
                return {None: str(exc)}
            targets.update({key: rows[key][0] for key in keys if rows[key][1]["type"] == 1})
        for key, doc in targets.items():
            try:
                values = _geometry(doc)
                if not all(math.isfinite(x) for series in values.values() for x in series):
                    raise ValueError("Non-finite geometry")
                snapshots[key] = values
            except Exception as exc:
                snapshots[key] = str(exc)
        return snapshots

    try:
        before = _snapshot(sw)
        initial = geometry(before)
        rebuilt = get_com_member(model, "EditRebuild3")
        after = _snapshot(sw)
    except ValueError as exc:
        return dict(result, status="blocked", message=str(exc))
    final = geometry(after)
    for phase, rows in (("before", before), ("after", after)):
        for flag in ("dirty", "needs_rebuild"):
            result[f"{flag}_{phase}"] = [row["path"] or row["title"]
                                       for _, row in rows.values() if row[flag]]
    result["newly_dirty"] = [row["path"] or row["title"] for key, (_, row) in after.items()
                             if row["dirty"] and (key not in before or not before[key][1]["dirty"])]
    candidates = _candidates(after, allowed, result["skipped"]) if save_dirty else final.keys()
    if check_geometry:
        targets = [None]
        if assembly:
            targets.extend(k for k in candidates if k is not None and after[k][1]["type"] == 1)
        for key in targets:
            if key is None:
                path = get_com_member(model, "GetPathName")
            else:
                row = after[key][1]
                path = row["path"] or row["title"]
            start, end = initial.get(key), final.get(key)
            if not isinstance(start, dict) or not isinstance(end, dict):
                error = start if not isinstance(start, dict) else end
                result["geometry_errors"].append(f"{path}: {error or 'Missing geometry snapshot'}")
                continue
            result["geometry_diffs"].extend(dict(diff, path=path) for diff in _compare(start, end))
        result["geometry_changed"] = bool(result["geometry_diffs"] or result["geometry_errors"])
    if not isinstance(rebuilt, int) or not rebuilt:
        return dict(result, status="failed", message="EditRebuild3 failed")
    if not save_dirty:
        return result
    snapshot_failed = bool(result["geometry_errors"])
    if assembly and any(after[k][1]["type"] == 1 for k in candidates):
        try:
            result["geometry_errors"].extend(_configuration_errors(model, after, candidates))
        except Exception as exc:
            result["geometry_errors"].append(f"Cannot verify referenced configurations: {exc}")
        if result["geometry_errors"]:
            result["geometry_changed"] = True
    if snapshot_failed or (result["geometry_changed"] and not allow_save_on_geometry_change):
        return dict(result, status="blocked", message=(
            "Geometry changed or unavailable. Protection covers this rebuild only. "
            "Review the model manually before saving. Do not retry blindly."))

    from .sw_connect import save_document

    active = get_com_member(model, "GetPathName")
    if not backup_dir and not active:
        return dict(result, status="blocked", message="Specify backup_dir for an unsaved active document")
    root = Path(backup_dir) if backup_dir else Path(active).parent / datetime.now().strftime("_rebuild_backup_%Y%m%d_%H%M%S")
    try:
        keys = _ordered(after, candidates) if candidates else []
    except Exception as exc:
        return dict(result, status="blocked", message=f"Cannot determine save order: {exc}")
    # Finish every backup before writing the first document. Stop on child failures.
    for stage in ("backup", "save"):
        for index, key in enumerate(keys):
            doc, row = after[key]
            path = row["path"]
            try:
                if stage == "backup":
                    result["backups"].append({"path": path, "backup": _backup(Path(path), root)})
                else:
                    current = get_com_member(doc, "GetPathName")
                    if not current or not os.path.isabs(current) or _path_key(current) != key:
                        raise ValueError("Document path changed")
                    if not save_document(doc):
                        raise RuntimeError("Save3 failed")
                    result["saved_paths"].append(path)
            except Exception as exc:
                result["failed"].append(dict(path=path, stage=stage, error=str(exc)))
                remaining = keys if stage == "backup" else keys[index + 1:]
                result["skipped"].extend(dict(path=after[k][1]["path"], reason="aborted")
                                         for k in remaining if k != key)
                return dict(result, status="failed")
    return result
