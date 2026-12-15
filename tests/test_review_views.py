"""review_active 的视角、缩放到组件、隐藏其余、状态恢复（issue #35）离线测试：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_review_views as rv  # noqa: E402


@pytest.fixture(autouse=True)
def sw_review(monkeypatch):
    """Mac 上 sw_review 导入会去装 pywin32：换成桩依赖后重新导入真实源码，测试结束自动还原。"""
    import scripts.sw_preflight as preflight
    connect = types.ModuleType("scripts.sw_connect")
    connect.connect_solidworks = connect.open_document = lambda *a, **k: None
    connect.get_com_member = lambda obj, name, *a, **k: (
        getattr(obj, name)(*a) if a else (getattr(obj, name)() if callable(getattr(obj, name)) else getattr(obj, name)))
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", connect)
    monkeypatch.setattr(preflight, "import_com_dependencies", lambda *a, **k: (object(), object(), object()))
    monkeypatch.delitem(sys.modules, "scripts.sw_review", raising=False)
    module = importlib.import_module("scripts.sw_review")
    monkeypatch.setitem(sys.modules, "scripts.sw_review", module)
    return module


class FakeTransform:
    def __init__(self, data):
        self.ArrayData = list(data)


class FakeView:
    def __init__(self):
        self.Orientation3 = FakeTransform([1, 0, 0, 0, 1, 0, 0, 0, 1])
        self.Scale2 = 0.5
        self.Translation3 = (0.1, 0.2, 0.3)


class FakeComp:
    def __init__(self, name, visible=1, selectable=True):
        self.Name2 = name
        self.Visible = visible
        self.selectable = selectable
        self.select_calls = []

    def Select4(self, append, callout, mark):
        self.select_calls.append(append)
        return self.selectable


class FakeSW:
    def __init__(self):
        self.prefs = {691: True, 220: False, 579: 1}

    def GetUserPreferenceToggle(self, p):
        return self.prefs[p]

    def SetUserPreferenceToggle(self, p, v):
        self.prefs[p] = v

    def GetUserPreferenceIntegerValue(self, p):
        return self.prefs[p]

    def SetUserPreferenceIntegerValue(self, p, v):
        self.prefs[p] = v


class FakeModel:
    GetTitle = ""
    SelectionManager = None

    def __init__(self, comps, doc_type=2):
        self.comps = comps
        self.doc_type = doc_type
        self.ActiveView = FakeView()
        self.calls = []
        self.selected = []

    def GetType(self):
        return self.doc_type

    def GetComponents(self, top_level_only):
        return [c for c in self.comps if not top_level_only or "/" not in c.Name2]

    def ShowNamedView2(self, name, view_id):
        self.calls.append(("show", name, view_id))
        # 摆视角会改方向 / 缩放
        self.ActiveView.Orientation3 = FakeTransform([0, 1, 0, 1, 0, 0, 0, 0, -1])
        self.ActiveView.Scale2 = 9.0

    def ViewZoomtofit2(self):
        self.calls.append(("fit",))
        self.ActiveView.Scale2 = 1.0

    def ViewZoomToSelection(self):
        self.calls.append(("zoom_selection", tuple(c.Name2 for c in self.selected)))
        self.ActiveView.Scale2 = 7.0
        self.ActiveView.Translation3 = (5.0, 5.0, 5.0)

    def GraphicsRedraw2(self):
        pass

    def ClearSelection2(self, flag):
        self.selected = []

    def SaveBMP(self, path, w, h):
        self.calls.append(("save", Path(path).name, w, h))
        Path(path).write_bytes(b"BM")
        return True


def _ops(model, **overrides):
    """假选择：Select4 要空 Dispatch（pywin32），测试里换成按 Select4 结果直接记录。"""
    def select(m, comps):
        m.ClearSelection2(True)
        for i, comp in enumerate(comps):
            if not comp.Select4(i > 0, None, False):
                raise RuntimeError(f"无法选中组件: {comp.Name2}")
            m.selected.append(comp)
    return rv.ViewOps(select_components=select, **overrides)


def _asm():
    return FakeModel([FakeComp("WRENCH-1"), FakeComp("BOLT-1"), FakeComp("SUB-1"), FakeComp("SUB-1/NUT-1"), FakeComp("HIDDEN-1", visible=0)])


def _fake_run_review(model, output_dir, basename, preview_saver=None):
    paths = preview_saver(model, output_dir, basename)
    return {"previews": paths, "evaluation": {}}, str(Path(output_dir) / "r.json")


def _run(tmp_path, model, sw=None, ops=None, run_review=_fake_run_review, **kwargs):
    return rv.run_review_with_state_guard(
        sw or FakeSW(), model, tmp_path, "t", ops=ops or _ops(model), run_review=run_review, **kwargs)


def _view_state(model):
    v = model.ActiveView
    return list(v.Orientation3.ArrayData), v.Scale2, tuple(v.Translation3)


def test_default_views_fit_and_restore(tmp_path):
    model = _asm()
    before = _view_state(model)
    out = _run(tmp_path, model)
    assert [c for c in model.calls if c[0] == "save"][0][2:] == (1600, 1000)
    assert len([c for c in model.calls if c[0] == "save"]) == 4
    assert ("fit",) in model.calls and not any(c[0] == "zoom_selection" for c in model.calls)
    assert out["restore"]["failures"] == [] and out["restore"]["view"] == "restored"
    assert _view_state(model) == before


def test_views_and_zoom_to_components_use_zoom_selection_not_fit(tmp_path):
    model = _asm()
    out = _run(tmp_path, model, views=["front", "MyNamed"], zoom_to_components=["wrench-1", "SUB-1/NUT-1"],
               image_width=800, image_height=600)
    assert not any(c == ("fit",) for c in model.calls)
    assert model.calls.count(("zoom_selection", ("WRENCH-1", "SUB-1/NUT-1"))) == 2
    assert ("show", "", 1) in model.calls and ("show", "MyNamed", -1) in model.calls
    saves = [c for c in model.calls if c[0] == "save"]
    assert [s[1] for s in saves] == ["t_front.bmp", "t_MyNamed.bmp"] and saves[0][2:] == (800, 600)
    assert out["zoomed_components"] == ["WRENCH-1", "SUB-1/NUT-1"]
    assert out["restore"]["view"] == "restored"


def test_hide_others_hides_and_restores_visibility(tmp_path):
    model = _asm()
    seen = {}

    def run(model_, output_dir, basename, preview_saver=None):
        seen.update({c.Name2: c.Visible for c in model_.comps})
        return _fake_run_review(model_, output_dir, basename, preview_saver)

    out = _run(tmp_path, model, run_review=run, zoom_to_components=["SUB-1/NUT-1"], hide_others=True)
    assert seen["WRENCH-1"] == 0 and seen["BOLT-1"] == 0 and seen["SUB-1"] == 1
    assert set(out["hidden_components"]) == {"WRENCH-1", "BOLT-1"}
    assert {c.Name2: c.Visible for c in model.comps} == {
        "WRENCH-1": 1, "BOLT-1": 1, "SUB-1": 1, "SUB-1/NUT-1": 1, "HIDDEN-1": 0}
    assert out["restore"]["visibility"] == "restored"


def test_error_midway_still_restores_everything(tmp_path):
    model = _asm()
    sw = FakeSW()
    before = _view_state(model)

    def boom(model_, output_dir, basename, preview_saver=None):
        sw.prefs[691] = False  # 假装中途有人动了偏好
        preview_saver(model_, output_dir, basename)
        raise RuntimeError("导出炸了")

    with pytest.raises(RuntimeError, match="导出炸了") as info:
        _run(tmp_path, model, sw=sw, run_review=boom, zoom_to_components=["WRENCH-1"], hide_others=True)
    assert "未恢复" not in str(info.value)
    assert _view_state(model) == before
    assert all(c.Visible == (0 if c.Name2 == "HIDDEN-1" else 1) for c in model.comps)
    assert sw.prefs == {691: True, 220: False, 579: 1}


def test_restore_failure_is_reported_not_silent(tmp_path):
    model = _asm()
    sw = FakeSW()

    ops = _ops(model, write_preference=lambda *_a: None)  # 写不进去

    def run(model_, output_dir, basename, preview_saver=None):
        sw.prefs[579] = 2
        return _fake_run_review(model_, output_dir, basename, preview_saver)

    out = _run(tmp_path, model, sw=sw, ops=ops, run_review=run)
    assert out["restore"]["preferences"]["579"] == "failed"
    assert any("579" in f for f in out["restore"]["failures"])


def test_restore_failure_is_appended_to_error(tmp_path):
    model = _asm()
    ops = _ops(model, set_visible=lambda comp, visible: None if visible else setattr(comp, "Visible", 0))

    def boom(model_, output_dir, basename, preview_saver=None):
        raise RuntimeError("导出炸了")

    with pytest.raises(RuntimeError, match="导出炸了.*组件显隐未恢复.*BOLT-1"):
        _run(tmp_path, model, ops=ops, run_review=boom, zoom_to_components=["WRENCH-1"], hide_others=True)


def test_unknown_component_reports_candidates_before_touching_state(tmp_path):
    model = _asm()
    with pytest.raises(RuntimeError, match=r"未找到组件 'WRENCH-2'.*WRENCH-1"):
        _run(tmp_path, model, zoom_to_components=["WRENCH-2"], hide_others=True)
    assert model.calls == [] and all(c.Visible == (0 if c.Name2 == "HIDDEN-1" else 1) for c in model.comps)


def test_zoom_needs_assembly(tmp_path):
    with pytest.raises(RuntimeError, match="装配体"):
        _run(tmp_path, FakeModel([], doc_type=1), zoom_to_components=["A"])


def test_real_review_flow_passes_saver_and_skips_initial_fit(sw_review, monkeypatch, tmp_path):
    """build_review_report 给了 preview_saver 就不预先 ZoomToFit。"""
    model = _asm()
    calls = []
    model.ForceRebuild3 = lambda top_only: True
    monkeypatch.setattr(sw_review, "collect_model_summary", lambda m: {"type": 0})
    monkeypatch.setattr(sw_review, "collect_geometry_measurements", lambda m: {})
    monkeypatch.setattr(sw_review, "evaluate_review_report", lambda r: {})
    report = sw_review.build_review_report(model, tmp_path, "x", preview_saver=lambda m, d, b: calls.append(b) or [])
    assert calls == ["x"] and ("fit",) not in model.calls and report["previews"] == []


def test_server_tool_runs_without_params(monkeypatch, tmp_path):
    import server
    model = _asm()
    sw = FakeSW()
    seen = {}

    def guarded(sw_, model_, output_dir, basename, **kwargs):
        seen.update(output_dir=output_dir, basename=basename, **kwargs)
        return {"report": {"evaluation": {}, "checks": {}, "previews": []}, "report_path": "r.json",
                "restore": {"view": "restored", "failures": []}, "zoomed_components": [], "hidden_components": []}

    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, *a, **k: server.normalize_tool_payload(op()))
    monkeypatch.setattr(server, "_active_model_required", lambda: (sw, model))
    monkeypatch.setattr(server, "_model_summary", lambda m: {"title": "A"})
    monkeypatch.setattr(server.sw_review_views, "run_review_with_state_guard", guarded)
    monkeypatch.setattr(server, "run_review", lambda *a, **k: None, raising=False)
    result = server.solidworks_review_active()
    assert result["status"] == "ok" and result["restore_failures"] == []
    assert Path(result["output_dir"]).parent == Path(server.SERVER_DIR).parent / "output" / "review"
    assert seen["views"] is None and seen["zoom_to_components"] == [] and seen["hide_others"] is False


def test_hide_others_without_targets_is_rejected():
    import server
    with pytest.raises(ValueError, match="zoom_to_components"):
        server.SolidWorksReviewInput(hide_others=True)
