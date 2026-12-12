"""solidworks_close_documents 的输入契约与工具层行为（假 COM，不连 SolidWorks）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(ROOT / "mcp-server"))

import server  # noqa: E402
from scripts import sw_documents as docs  # noqa: E402
from tests.test_sw_documents import CloseSW, FakeDoc  # noqa: E402


def _call(monkeypatch, sw, params, save=lambda m: True):
    cleared = []
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, *a, **k: op())
    for name, value in {
        "connect_solidworks": lambda wait_seconds=1: (sw, sw.ActiveDoc),
        "get_com_member": docs.get_com_member,
        "save_document": save,
        "close_open_documents": docs.close_documents,
        "CloseTargetError": docs.CloseTargetError,
        "clear_sketch_selection_cache": lambda model=None: cleared.append(model),
    }.items():
        monkeypatch.setattr(server, name, value, raising=False)
    result = server.solidworks_close_documents(params)
    return result, cleared


def test_paths_and_close_all_are_mutually_exclusive():
    with pytest.raises(ValueError, match="close_all"):
        server.SolidWorksCloseDocumentsInput(paths=["a.SLDPRT"], close_all=True)


def test_defaults_keep_existing_behaviour():
    params = server.SolidWorksCloseDocumentsInput()
    assert params.paths == [] and params.close_all is False and params.save_changes is False
    assert "ACTIVE" in (server.solidworks_close_documents.__doc__ or "")


def test_tool_closes_only_listed_documents(monkeypatch):
    a = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    sw = CloseSW([b, a], active=a)
    result, cleared = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(paths=["b.SLDPRT"]))
    assert result["status"] == "ok" and sw.closed == ["b.SLDPRT"]
    assert result["closed"][0]["discarded_changes"] is True
    assert result["active_path"] == r"C:\W\A.SLDASM" and cleared == [b]


def test_tool_returns_short_error_for_unopened_target(monkeypatch):
    a = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    sw = CloseSW([a], active=a)
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(paths=["x.SLDPRT"]))
    assert result["status"] == "error" and "x.SLDPRT" in result["message"] and "A.SLDASM" not in result["message"]
    assert sw.closed == []


def test_active_close_honours_save_changes(monkeypatch):
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    sw = CloseSW([b], active=b)
    saved = []
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True),
                      save=lambda m: saved.append(m) or True)
    assert saved == [b] and sw.closed == ["b.SLDPRT"] and result["saved"] is True


def test_active_close_save_failure_keeps_document(monkeypatch):
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    sw = CloseSW([b], active=b)
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True), save=lambda m: False)
    assert result["status"] == "error" and sw.closed == []
