"""大结果的汇总与分页（issue #77）。

``inspect_hole_features``、``list_documents``、``list_components``、``interference_check``
在数据量大时返回过大，会被调用方拒收。本模块只做纯数据整形，不碰 COM：

- 调用方没指定 ``summary_only`` / ``limit`` / ``offset`` / ``name_filter`` 且数据量超过阈值时，
  默认返回汇总（总数、分类计数、出错项、取明细的提示）；
- 指定 ``limit`` / ``offset`` 取明细，返回 ``total`` / ``returned`` / ``offset`` / ``next_offset``；
- 数据量小时原样返回，输出与改动前一致。

参数命名与 ``inspect_native_geometry``（#5）保持一致。
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 默认返回汇总的阈值：超过才汇总
DOCUMENTS_THRESHOLD = 8
COMPONENTS_THRESHOLD = 30
INTERFERENCE_THRESHOLD = 15
HOLES_THRESHOLD = 40
# 汇总里列出的条数上限
SUMMARY_TOP_N = 10
BY_FILE_LIMIT = 30
FAILED_LIMIT = 20
ERRORS_LIMIT = 10
# 指定了 offset 或 name_filter 但没给 limit 时的默认页大小
DEFAULT_PAGE = 50
# 单条较大的明细用更小的页：文档带长路径、孔带坐标和轴
DOCUMENTS_PAGE = 30
HOLES_PAGE = 30

HOLE_SECTIONS = ("holes", "hole_groups", "slot_arc_candidates", "cylindrical_faces")


def paginate(items: List[Any], limit: Optional[int], offset: Optional[int],
             default_limit: int = DEFAULT_PAGE) -> Tuple[List[Any], Dict[str, Any]]:
    """切一页，返回 (这一页, 分页信息)。``next_offset`` 为 None 表示已取完。"""
    start = max(int(offset or 0), 0)
    size = int(limit) if limit else default_limit
    page = items[start:start + size]
    end = start + len(page)
    return page, {
        "total": len(items),
        "returned": len(page),
        "offset": start,
        "limit": size,
        "next_offset": end if end < len(items) else None,
    }


def detail_args(limit: int, name_filter: str = "", **extra: Any) -> Dict[str, Any]:
    """汇总里给调用方的“取第一页明细要带的参数”（与 #85 的 detail_args 同一约定）。"""
    args: Dict[str, Any] = {**extra, "limit": limit, "offset": 0}
    if name_filter:
        args["name_filter"] = name_filter
    return args


def is_default_call(*, summary_only: Optional[bool] = None, limit: Optional[int] = None,
                    offset: Optional[int] = None, name_filter: str = "", detail: bool = False) -> bool:
    """调用方是否一个参数都没指定（只有这时才按数据量自动汇总）。"""
    return summary_only is None and not limit and not offset and not name_filter and not detail


def file_name(path: Any) -> str:
    """路径的文件名部分（兼容 Windows 与 POSIX 分隔符）；没有路径返回“(无路径)”。"""
    text = str(path or "").strip()
    return re.split(r"[\\/]", text)[-1] if text else "(无路径)"


# ---- list_documents ---------------------------------------------------------

def shape_documents(result: Dict[str, Any], *, summary_only: Optional[bool] = None,
                    detail: bool = False, limit: Optional[int] = None,
                    offset: Optional[int] = None, name_filter: str = "") -> Dict[str, Any]:
    """整形 ``sw_documents.list_documents`` 的结果。

    数据量小且没给参数：原样返回（去掉 ``visible``，与改动前一致）；
    否则每项只给 title / path / dirty / visible，``detail=True`` 给完整字段；分页。
    """
    docs = list(result.get("documents") or [])
    needle = (name_filter or "").lower()
    if needle:
        docs = [d for d in docs if needle in f"{d.get('title', '')}\n{d.get('path', '')}".lower()]
    default_call = is_default_call(summary_only=summary_only, limit=limit, offset=offset,
                                   name_filter=name_filter, detail=detail)
    if default_call and len(docs) <= DOCUMENTS_THRESHOLD:
        legacy = [{k: v for k, v in d.items() if k != "visible"} for d in docs]
        return {**result, "documents": legacy}
    count = sum(d.get("needs_rebuild") is True for d in docs)
    keep = ("title", "path", "dirty", "visible", "needs_rebuild")
    if summary_only is True:
        compact = [{k: d.get(k) for k in keep} for d in docs]
        return {
            "active_path": result.get("active_path"),
            "summary": True,
            "total": len(docs),
            "dirty_count": sum(1 for d in docs if d.get("dirty")),
            "needs_rebuild_count": count,
            "hidden_count": sum(1 for d in docs if d.get("visible") is False),
            "titles": [d["title"] for d in compact[:BY_FILE_LIMIT]],
            "next_offset": None,
            "detail_args": detail_args(DOCUMENTS_PAGE, name_filter),
            "hint": "取明细请带上 detail_args 的参数，再按返回的 next_offset 翻页；detail=true 取完整字段。",
        }
    rows = docs if detail else [{k: d.get(k) for k in keep} for d in docs]
    page, meta = paginate(rows, limit, offset, DOCUMENTS_PAGE)
    out = {"active_path": result.get("active_path"), "documents": page, "needs_rebuild_count": count, **meta}
    if meta["next_offset"] is not None:
        out["hint"] = f"还有 {meta['total'] - meta['next_offset']} 项，用 offset={meta['next_offset']} 取下一页。"
    return out


# ---- list_components（汇总部分；明细仍在 sw_component_state） ---------------

def summarize_components(rows: Iterable[Dict[str, Any]], total: int, name_filter: str = "") -> Dict[str, Any]:
    """组件汇总。``rows`` 每项至少含 path / suppressed / hidden。"""
    rows = list(rows)
    by_file = Counter(file_name(r.get("path")) for r in rows)
    ranked = by_file.most_common()
    shown = ranked[:BY_FILE_LIMIT]
    return {
        "summary": True,
        "total": total,
        "hidden_count": sum(1 for r in rows if r.get("hidden") is True),
        "suppressed_count": sum(1 for r in rows if r.get("suppressed")),
        "file_count": len(ranked),
        "by_file": [{"file": name, "count": count} for name, count in shown],
        "other_files": max(len(ranked) - len(shown), 0),
        "next_offset": None,
        "detail_args": detail_args(DEFAULT_PAGE, name_filter),
        "hint": "取明细请带上 detail_args 的参数（recursive 照原样），再按返回的 next_offset 翻页；name_filter 按组件名过滤。",
    }


# ---- interference_check -----------------------------------------------------

def _pair_text(item: Dict[str, Any]) -> str:
    return "\n".join(f"{c.get('name', '')}\n{c.get('path', '')}" for c in item.get("components") or []).lower()


def _stable_key(item: Dict[str, Any]):
    """体积从大到小，再按组件名。SolidWorks 每次检测返回的顺序不固定（318 真机，#92），
    按检测顺序分页会重复和漏项，所以先排成确定的顺序再切页。"""
    names = sorted(str(c.get("name") or "") for c in item.get("components") or [])
    return (-(item.get("volume_mm3") or 0.0), names)


def shape_interference(result: Dict[str, Any], *, summary_only: Optional[bool] = None,
                       limit: Optional[int] = None, offset: Optional[int] = None,
                       name_filter: str = "") -> Dict[str, Any]:
    """整形 ``inspect_interference`` 的结果。未算出结果（blocked）或数据量小时原样返回。"""
    items = list(result.get("items") or [])
    if result.get("interference_count") is None:
        return result
    needle = (name_filter or "").lower()
    if needle:
        items = [i for i in items if needle in _pair_text(i)]
    default_call = is_default_call(summary_only=summary_only, limit=limit, offset=offset,
                                   name_filter=name_filter)
    if default_call and len(items) <= INTERFERENCE_THRESHOLD:
        return result
    base = {k: v for k, v in result.items() if k != "items"}
    items = sorted(items, key=_stable_key)
    if summary_only is True or (summary_only is None and default_call):
        ranked = items
        involved = Counter(c.get("name") for i in items for c in i.get("components") or [])
        return {
            **base,
            "summary": True,
            "total": len(items),
            "top_by_volume": ranked[:SUMMARY_TOP_N],
            "top_components": [{"name": n, "pairs": c} for n, c in involved.most_common(SUMMARY_TOP_N)],
            "next_offset": None,
            "detail_args": detail_args(DEFAULT_PAGE, name_filter),
            "hint": "top_by_volume 不是全部；取全部干涉对请带上 detail_args 的参数（按体积从大到小、再按组件名排序），再按 next_offset 翻页；查某个组件用 name_filter。",
        }
    page, meta = paginate(items, limit, offset)
    return {**base, "items": page, **meta}


# ---- inspect_hole_features --------------------------------------------------

def _hole_total(measurements: Dict[str, Any]) -> int:
    return sum(len(measurements.get(k) or []) for k in HOLE_SECTIONS)


def failed_checks(position_checks: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """不符合的期望孔。"""
    return [c for c in (position_checks or {}).get("checks") or [] if not c.get("passed")]


def _checks_brief(position_checks: Dict[str, Any]) -> Dict[str, Any]:
    checks = position_checks.get("checks") or []
    failed = failed_checks(position_checks)
    return {
        "status": position_checks.get("status"),
        "position_tolerance_mm": position_checks.get("position_tolerance_mm"),
        "diameter_tolerance_mm": position_checks.get("diameter_tolerance_mm"),
        "checked": len(checks),
        "failed_count": len(failed),
        "failed": failed[:FAILED_LIMIT],
        "unmatched_actual_count": position_checks.get("unmatched_actual_count"),
    }


def summarize_holes(measurements: Dict[str, Any]) -> Dict[str, Any]:
    """孔测量汇总：总数、按直径分组计数、出错信息。"""
    holes = measurements.get("holes") or []
    by_diameter = Counter(round(float(h.get("diameter_mm", 0.0)), 3) for h in holes)
    errors = list(measurements.get("errors") or [])
    return {
        "summary": True,
        "units": measurements.get("units"),
        "envelope_mm": measurements.get("envelope_mm"),
        "hole_count": measurements.get("hole_count", len(holes)),
        "by_diameter": [{"diameter_mm": d, "count": c}
                        for d, c in sorted(by_diameter.items(), key=lambda kv: (-kv[1], kv[0]))[:BY_FILE_LIMIT]],
        "diameter_kinds": len(by_diameter),
        "compound_hole_count": len(measurements.get("compound_holes") or []),
        "hole_group_count": len(measurements.get("hole_groups") or []),
        "slot_arc_candidate_count": len(measurements.get("slot_arc_candidates") or []),
        "cylindrical_face_count": len(measurements.get("cylindrical_faces") or []),
        "error_count": len(errors),
        "errors": errors[:ERRORS_LIMIT],
        "next_offset": None,
        "detail_args": detail_args(HOLES_PAGE, section="holes"),
        "hint": "取明细请带上 detail_args 的参数（section 可换 hole_groups/slot_arc_candidates/cylindrical_faces），"
                "再按 next_offset 翻页；summary_only=false 或 detail=true 取完整测量，大零件可能很大。",
    }


def shape_hole_result(measurements: Dict[str, Any], position_checks: Optional[Dict[str, Any]], *,
                      summary_only: Optional[bool] = None, detail: bool = False,
                      limit: Optional[int] = None, offset: Optional[int] = None,
                      section: str = "holes") -> Dict[str, Any]:
    """返回 ``{measurements, position_checks}`` 两块（不含 status / document，由调用方补）。

    - 带 expected_holes 失败且没要 detail：只给原因和不符合的项，不附测量数据；
    - 数据量小且没给参数：原样；大：汇总；给了 limit/offset：取 ``section`` 那一段的一页。
    """
    failed = position_checks is not None and position_checks.get("status") != "pass"
    if failed and not detail and summary_only is not False and not limit and not offset:
        return {
            "measurements": None,
            "position_checks": _checks_brief(position_checks),
            "failure_reason": (
                f"{len(failed_checks(position_checks))} 个期望孔与 B-Rep 实测不符"
                f"（共 {len(position_checks.get('checks') or [])} 个；"
                f"实测孔 {measurements.get('hole_count', len(measurements.get('holes') or []))} 个）。"
                "detail=true 取完整测量数据。"),
        }
    default_call = is_default_call(summary_only=summary_only, limit=limit, offset=offset, detail=detail)
    checks_big = position_checks is not None and len(position_checks.get("checks") or []) > HOLES_THRESHOLD
    if default_call and _hole_total(measurements) <= HOLES_THRESHOLD and not checks_big:
        return {"measurements": measurements, "position_checks": position_checks}
    brief = _checks_brief(position_checks) if position_checks is not None and not (limit or offset) else None
    if summary_only is True or default_call:
        return {"measurements": summarize_holes(measurements),
                "position_checks": brief if brief is not None else position_checks}
    if limit or offset:
        if section not in HOLE_SECTIONS:
            raise ValueError(f"section 只能是 {', '.join(HOLE_SECTIONS)}")
        page, meta = paginate(list(measurements.get(section) or []), limit, offset, HOLES_PAGE)
        out = summarize_holes(measurements)
        out.pop("summary")
        out.pop("hint")
        out.pop("detail_args")
        out.pop("next_offset")
        out.update(section=section, items=page, **meta)
        return {"measurements": out, "position_checks": position_checks}
    return {"measurements": measurements, "position_checks": position_checks}
