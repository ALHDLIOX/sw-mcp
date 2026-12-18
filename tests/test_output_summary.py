"""issue #77：4 个工具的大结果汇总与分页，离线（假数据，不连 SolidWorks）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_component_state as cs  # noqa: E402
from scripts import sw_output_summary as osum  # noqa: E402
from scripts import sw_documents  # noqa: E402

LIMIT_BYTES = 10 * 1024


def size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8"))


def walk(fetch, **kw):
    """按 next_offset 翻页取全，返回所有明细。"""
    out, offset = [], 0
    while offset is not None:
        page = fetch(offset=offset, **kw)
        out.extend(page["_rows"])
        offset = page["next_offset"]
    return out


# ---- list_documents ---------------------------------------------------------

def doc_result(n):
    docs = [{"title": f"零件{i}.SLDPRT", "path": f"C:/Users/someone/Documents/Projects/glassfish/assemblies/mechanism/sub-assembly-{i}/零件{i}.SLDPRT", "type": 1,
             "dirty": i % 7 == 0, "read_only": False, "top_level": i % 2 == 0, "active": i == 0,
             "visible": i % 5 != 0} for i in range(n)]
    return {"documents": docs, "active_path": "C:/work/零件0.SLDPRT"}


def test_documents_small_unchanged():
    result = doc_result(3)
    shaped = osum.shape_documents(result)
    assert shaped["documents"] == [{k: v for k, v in d.items() if k != "visible"} for d in result["documents"]]
    assert set(shaped) == {"documents", "active_path"}


def test_documents_large_default_is_compact_and_pages_cover_all():
    result = doc_result(400)
    shaped = osum.shape_documents(result)
    assert size(shaped) < LIMIT_BYTES
    assert set(shaped["documents"][0]) == {"title", "path", "dirty", "visible", "needs_rebuild"}
    assert shaped["total"] == 400 and shaped["next_offset"] == 30
    rows = walk(lambda offset: {**(p := osum.shape_documents(result, limit=50, offset=offset)),
                                "_rows": p["documents"]})
    assert [d["title"] for d in rows] == [d["title"] for d in result["documents"]]


def test_documents_detail_and_filter():
    result = doc_result(20)
    full = osum.shape_documents(result, detail=True, name_filter="零件1")
    assert "read_only" in full["documents"][0] and full["total"] == 11
    summary = osum.shape_documents(result, summary_only=True)
    assert summary["summary"] is True and summary["total"] == 20 and size(summary) < LIMIT_BYTES


def test_list_documents_with_visible_flag():
    class M:
        def __init__(self, vis):
            self.Visible, self.GetPathName, self.GetTitle, self.GetType = vis, "C:/a.SLDPRT", "a", 1
            self.GetSaveFlag, self.IsOpenedReadOnly = False, False
    out = sw_documents.list_documents(object(), documents=lambda sw: [M(False)], active=lambda sw: None,
                                      top_level=lambda sw: set(), with_visible=True)
    assert out["documents"][0]["visible"] is False
    plain = sw_documents.list_documents(object(), documents=lambda sw: [M(False)], active=lambda sw: None,
                                        top_level=lambda sw: set())
    assert "visible" not in plain["documents"][0]


# ---- list_components --------------------------------------------------------

class Comp:
    def __init__(self, i, hidden=False, suppressed=False):
        self.Name2 = f"BOLT-{i}<1>" if i % 2 else f"PLATE-{i}<1>"
        self.GetPathName = f"C:/lib/{'bolt' if i % 2 else 'plate' + str(i % 3)}.SLDPRT"
        self.ReferencedConfiguration = "默认"
        self.IsSuppressed = suppressed
        self.Visible = 0 if hidden else 1
        self.Transform2 = type("T", (), {"ArrayData": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.001, 0.002, 0.003, 1.0]})()


class Asm:
    def __init__(self, n):
        self.comps = [Comp(i, hidden=i % 10 == 0, suppressed=i % 25 == 0) for i in range(n)]

    def GetComponents(self, top_only):
        return self.comps


def ops():
    return cs.ComponentOps(is_fixed=lambda c: False)


def test_components_small_unchanged():
    out = cs.list_components(Asm(5), ops())
    assert set(out) == {"total", "returned", "truncated", "components"} and out["returned"] == 5


def test_components_large_default_summary_small():
    out = cs.list_components(Asm(600), ops())
    assert out["summary"] is True and out["total"] == 600
    assert out["hidden_count"] == 60 and out["suppressed_count"] == 24
    assert sum(f["count"] for f in out["by_file"]) == 600
    assert size(out) < LIMIT_BYTES


def test_components_paging_covers_all():
    asm = Asm(600)
    rows = walk(lambda offset: (lambda p: {**p, "_rows": p["components"]})(
        cs.list_components(asm, ops(), limit=150, offset=offset)))
    assert [r["name"] for r in rows] == [c.Name2 for c in asm.comps]
    filtered = cs.list_components(asm, ops(), name_filter="plate-1", limit=5)
    assert filtered["total"] > 5 and filtered["next_offset"] == 5


def test_components_summary_only_false_forces_detail():
    out = cs.list_components(Asm(100), ops(), summary_only=False, limit=40)
    assert out["returned"] == 40 and "components" in out


# ---- interference_check -----------------------------------------------------

def interference_result(n):
    items = [{"index": i, "name": None, "volume_mm3": float(i % 97) + i / 1000,
              "components": [{"name": f"A-{i % 40}<1>", "path": f"C:/lib/a{i % 40}.SLDPRT"},
                             {"name": f"B-{i % 13}<1>", "path": f"C:/lib/b{i % 13}.SLDPRT"}]} for i in range(n)]
    return {"status": "warn", "interference_count": n, "items": items, "severity": "major",
            "manual_review_required": True, "options": {}, "errors": [], "max_volume_mm3": 97.0}


def test_interference_small_unchanged():
    result = interference_result(5)
    assert osum.shape_interference(result) is result


def test_interference_blocked_unchanged():
    blocked = {"status": "blocked", "interference_count": None, "items": [], "errors": ["x"]}
    assert osum.shape_interference(blocked) is blocked


def test_interference_large_summary_top_by_volume():
    result = interference_result(300)
    out = osum.shape_interference(result)
    assert size(out) < LIMIT_BYTES and out["summary"] is True and "items" not in out
    assert out["interference_count"] == 300 and len(out["top_by_volume"]) == osum.SUMMARY_TOP_N
    vols = [i["volume_mm3"] for i in out["top_by_volume"]]
    assert vols == sorted(vols, reverse=True) and vols[0] == max(i["volume_mm3"] for i in result["items"])


def test_interference_paging_covers_all_and_filter():
    result = interference_result(300)
    rows = walk(lambda offset: (lambda p: {**p, "_rows": p["items"]})(
        osum.shape_interference(result, limit=100, offset=offset)))
    assert sorted(r["index"] for r in rows) == list(range(300))
    vols = [r["volume_mm3"] for r in rows]
    assert vols == sorted(vols, reverse=True)
    filt = osum.shape_interference(result, name_filter="b-0<1>", limit=1000)
    assert filt["total"] == len([i for i in range(300) if i % 13 == 0]) and filt["next_offset"] is None


def test_interference_paging_stable_when_detection_order_changes():
    # 318 真机：每次检测返回的顺序不同；按 offset 翻页仍要不重不漏（#92）
    import random
    result = interference_result(60)
    calls = {"n": 0}

    def page(offset):
        shuffled = dict(result, items=random.Random(calls["n"]).sample(result["items"], 60))
        calls["n"] += 1
        p = osum.shape_interference(shuffled, limit=15, offset=offset)
        return {**p, "_rows": p["items"]}

    rows = walk(page)
    assert sorted(r["index"] for r in rows) == list(range(60)) and calls["n"] == 4


# ---- inspect_hole_features --------------------------------------------------

def fake_checks(m, expected_n, bad):
    """按 validate_hole_positions 的返回结构手造验收结果（bad 为不符合的序号集合）。"""
    checks = [{"id": f"h{i}", "passed": i not in bad, "expected_diameter_mm": 3.2,
               "expected_position_mm": [float(i), 2.0, 0.0], "actual_diameter_mm": 3.2,
               "diameter_error_mm": 0.0, "position_error_mm": 0.0 if i not in bad else 5.0,
               "evidence_scope": "B-Rep diameter and axis position only"} for i in range(expected_n)]
    return {"status": "fail" if bad else "pass", "position_tolerance_mm": 0.1, "diameter_tolerance_mm": 0.05,
            "checks": checks, "unmatched_actual_count": max(0, len(m["holes"]) - expected_n + len(bad))}


def hole_measurements(n, diameters=(3.2, 5.0, 8.0, 10.5)):
    holes = [{"diameter_mm": diameters[i % len(diameters)], "position_mm": [float(i), 2.0, 0.0],
              "axis": [0.0, 0.0, 1.0], "axial_length_mm": 4.0, "through_state": "unknown",
              "through_evidence": "B-Rep cylinder boundaries cannot distinguish blind from through",
              "measurement_source": "B-Rep internal cylindrical face"} for i in range(n)]
    faces = [{**h, "origin_mm": h["position_mm"], "internal": True, "area_mm2": 1.0, "body_index": 0,
              "face_index": i} for i, h in enumerate(holes)]
    return {"units": "mm", "envelope_mm": {"length": 1, "width": 2, "height": 3}, "holes": holes,
            "compound_holes": [], "slot_arc_candidates": [], "cylindrical_faces": faces,
            "hole_count": n, "hole_groups": [{"segment_count": 1, "segments": [h]} for h in holes],
            "errors": [f"圆柱面读取失败 {i}" for i in range(30)]}


def test_holes_small_unchanged():
    m = hole_measurements(5)
    out = osum.shape_hole_result(m, None)
    assert out["measurements"] is m and out["position_checks"] is None


def test_holes_large_default_summary():
    m = hole_measurements(1500)
    assert size(m) > 200_000
    out = osum.shape_hole_result(m, None)
    assert size(out) < LIMIT_BYTES
    s = out["measurements"]
    assert s["hole_count"] == 1500 and sum(d["count"] for d in s["by_diameter"]) == 1500
    assert s["error_count"] == 30 and len(s["errors"]) == osum.ERRORS_LIMIT


@pytest.mark.parametrize("section,key", [("holes", 1500), ("hole_groups", 1500), ("cylindrical_faces", 1500)])
def test_holes_paging_covers_all(section, key):
    m = hole_measurements(1500)
    rows = walk(lambda offset: (lambda p: {**p["measurements"], "_rows": p["measurements"]["items"]})(
        osum.shape_hole_result(m, None, limit=500, offset=offset, section=section)))
    assert len(rows) == key


def test_holes_detail_returns_full():
    m = hole_measurements(100)
    assert osum.shape_hole_result(m, None, detail=True)["measurements"] is m


def test_holes_failure_is_trimmed_and_detail_restores():
    m = hole_measurements(60)
    checks = fake_checks(m, 4, {1, 3})
    assert checks["status"] == "fail"
    out = osum.shape_hole_result(m, checks)
    assert out["measurements"] is None and "failure_reason" in out
    assert out["position_checks"]["failed_count"] == len([c for c in checks["checks"] if not c["passed"]])
    assert all(not c["passed"] for c in out["position_checks"]["failed"])
    assert size(out) < LIMIT_BYTES
    full = osum.shape_hole_result(m, checks, detail=True)
    assert full["measurements"] is m and full["position_checks"] is checks


def test_holes_pass_with_many_expected_is_brief():
    m = hole_measurements(100)
    checks = fake_checks(m, 100, set())
    assert checks["status"] == "pass"
    out = osum.shape_hole_result(m, checks)
    assert out["position_checks"]["checked"] == 100 and out["position_checks"]["failed_count"] == 0
    assert size(out) < LIMIT_BYTES


def test_hole_section_validated():
    with pytest.raises(ValueError):
        osum.shape_hole_result(hole_measurements(5), None, limit=2, section="bogus")


# ---- 工具输入模型 -----------------------------------------------------------

def test_server_inputs_accept_paging_params():
    import server
    assert server.SolidWorksListComponentsInput().limit is None
    server.SolidWorksHoleInspectionInput(summary_only=True, section="cylindrical_faces", limit=10, offset=0)
    server.SolidWorksInterferenceInput(limit=5, offset=5, name_filter="a")
    server.SolidWorksListDocumentsInput(detail=True, limit=3)


def _patch_server(monkeypatch, server):
    class NoArtifacts:
        def publish(self, payload):
            return None

    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "_coinitialize", lambda: None)
    monkeypatch.setattr(server, "_artifact_access", lambda: NoArtifacts())
    monkeypatch.setattr(server, "_model_summary", lambda m: {"title": "x"})


def test_server_hole_tool_failure_payload_is_trimmed(monkeypatch):
    import server
    _patch_server(monkeypatch, server)
    m = hole_measurements(60)
    monkeypatch.setattr(server, "_active_part_required", lambda: (object(), object()))
    monkeypatch.setattr(server, "collect_geometry_measurements", lambda model: m, raising=False)
    monkeypatch.setattr(server, "validate_hole_positions", lambda *a, **k: fake_checks(m, 4, {2}), raising=False)
    exp = [server.HoleExpectationInput(id="h", diameter_mm=3.2, position_mm=(0, 0, 0))]
    out = json.loads(server.solidworks_inspect_hole_features(
        server.SolidWorksHoleInspectionInput(expected_holes=exp)))
    assert out["status"] == "failed" and out["measurements"] is None and out["failure_reason"]
    assert out["position_checks"]["failed"][0]["id"] == "h2"
    full = json.loads(server.solidworks_inspect_hole_features(
        server.SolidWorksHoleInspectionInput(expected_holes=exp, detail=True)))
    assert full["measurements"]["hole_count"] == 60


def test_server_interference_tool_default_summary(monkeypatch):
    import server
    _patch_server(monkeypatch, server)
    monkeypatch.setattr(server, "_active_assembly_required", lambda: (object(), object()))
    monkeypatch.setattr(server, "inspect_interference", lambda *a, **k: interference_result(300), raising=False)
    out = json.loads(server.solidworks_interference_check())
    assert out["summary"] is True and out["interference_count"] == 300 and out["document"] == {"title": "x"}
    page = json.loads(server.solidworks_interference_check(server.SolidWorksInterferenceInput(limit=100, offset=200)))
    assert page["returned"] == 100 and page["next_offset"] is None


# ---- detail_args：照它调用必须拿到第一页明细（与 #85 一致） -----------------

def test_documents_detail_args_gives_first_page():
    result = doc_result(100)
    s = osum.shape_documents(result, summary_only=True)
    assert s["next_offset"] is None
    page = osum.shape_documents(result, **s["detail_args"])
    assert page["returned"] == len(page["documents"]) > 0 and page["offset"] == 0 and size(page) < LIMIT_BYTES


def test_components_detail_args_gives_first_page():
    asm = Asm(100)
    s = cs.list_components(asm, ops(), name_filter="plate", summary_only=True)
    assert s["summary"] is True and s["next_offset"] is None and s["detail_args"]["name_filter"] == "plate"
    page = cs.list_components(asm, ops(), **s["detail_args"])
    assert "components" in page and page["returned"] > 0 and page["total"] == s["total"]


def test_interference_detail_args_gives_first_page():
    result = interference_result(300)
    s = osum.shape_interference(result)
    assert s["next_offset"] is None
    page = osum.shape_interference(result, **s["detail_args"])
    assert page["returned"] == 50 and page["next_offset"] == 50 and "items" in page


def test_holes_detail_args_gives_first_page():
    m = hole_measurements(1500)
    s = osum.shape_hole_result(m, None)["measurements"]
    assert s["next_offset"] is None
    page = osum.shape_hole_result(m, None, **s["detail_args"])["measurements"]
    assert page["returned"] == 30 and page["next_offset"] == 30 and page["items"][0] == m["holes"][0]
