"""Offline revolve checks with fake COM objects."""
import math
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def part(monkeypatch, sw_connect):
    import sys
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", sw_connect)
    from scripts import sw_preflight
    monkeypatch.setattr(sw_preflight, "import_com_dependencies", lambda: (object(), object(), object()))
    import importlib.util
    spec = importlib.util.find_spec("scripts.sw_part")
    sw_part = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, sw_part)
    spec.loader.exec_module(sw_part)
    monkeypatch.setattr(sw_part, "_ensure_sketch_selected", Mock())
    monkeypatch.setattr(sw_part, "preview_checkpoint", Mock())
    return sw_part


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_flags(part, cut, reverse):
    model = Mock()
    create = part.revolve_cut if cut else part.revolve_boss
    feature = create(model, "Sketch1", math.pi, reverse=reverse)
    call = model.FeatureManager.FeatureRevolve2
    assert feature is call.return_value
    assert call.call_args.args[3:5] == (cut, reverse)
    assert call.call_args.args[8] == math.pi
    part.preview_checkpoint.assert_called_once_with(model)


def test_creation_failure(part):
    model = Mock()
    model.FeatureManager.FeatureRevolve2.return_value = None
    with pytest.raises(RuntimeError, match="cut failed"):
        part.revolve_cut(model, "Sketch1", math.pi)
    part.preview_checkpoint.assert_not_called()


@pytest.fixture
def run(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server
    model = Mock()
    feature = Mock(Name="RevCut1")
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt: op())
    monkeypatch.setattr(server, "_active_part_required", lambda: (None, model))
    monkeypatch.setattr(server, "_model_summary", lambda m: {})
    monkeypatch.setattr(server, "get_com_member", getattr, raising=False)
    for operation in ("boss", "cut"):
        monkeypatch.setattr(server, "revolve_" + operation, Mock(return_value=feature), raising=False)

    def invoke(after, **kwargs):
        monkeypatch.setattr(server, "_safe_volume_mm3", Mock(side_effect=[100, after]))
        params = server.SolidWorksRevolveInput(sketch_name="Sketch1", **kwargs)
        return server.solidworks_revolve(params)

    return invoke, model, feature, server


def test_cut(run):
    invoke, model, feature, server = run
    result = invoke(80, cut=True, reverse_direction=True)
    server.revolve_cut.assert_called_once_with(model, "Sketch1", math.tau, None, reverse=True)
    assert result["operation"] == "cut"
    assert result["feature_name"] == feature.Name
    assert result["volume_before_mm3"] == 100
    assert result["volume_after_mm3"] == 80
    assert result["volume_delta_mm3"] == -20


@pytest.mark.parametrize("after", [100, 99.9999, 101])
def test_empty_cut_rollback(run, after):
    invoke, model, feature, _ = run
    with pytest.raises(RuntimeError, match=f"volume_before_mm3=100, volume_after_mm3={after}.*已回滚"):
        invoke(after, cut=True)
    feature.Select2.assert_called_once_with(False, 0)
    model.Extension.DeleteSelection2.assert_called_once_with(0)  # retain absorbed sketch


def test_warning(run):
    invoke, model, _, _ = run
    assert "相交" in invoke(100, cut=True, fail_on_no_volume_change=False)["warning"]
    assert "凸台" in invoke(100)["warning"]
    assert invoke(None, cut=True)["volume_check"] == "unavailable"
    model.Extension.DeleteSelection2.assert_not_called()


def test_default_boss(run):
    invoke, model, _, server = run
    result = invoke(120)
    server.revolve_boss.assert_called_once_with(model, "Sketch1", math.tau, None, reverse=False)
    assert result["operation"] == "boss"
    assert result["volume_delta_mm3"] == 20
