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
from tests.test_sw_documents import CloseSW, FakeDoc, _two_assemblies, _with_components  # noqa: E402


_UNSET = object()


def sw_connect_get_com_member(obj, attr_name, *args, default=_UNSET):
    """和 sw_connect.get_com_member 同签名：位置参数是调用参数，默认值只能用 default=。"""
    try:
        member = getattr(obj, attr_name)
    except AttributeError:
        if default is not _UNSET:
            return default
        raise
    if args:
        return member(*args)
    return member() if callable(member) else member


def _call(monkeypatch, sw, params, save=lambda m: True, top_level=lambda _sw: set()):
    cleared = []
    # 和真实 _run_locked 一样过一遍 normalize_tool_payload，结果字段被当成失败标记时测试能看到
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, *a, **k: server.normalize_tool_payload(op()))
    for name, value in {
        "connect_solidworks": lambda wait_seconds=1: (sw, sw.ActiveDoc),
        "get_com_member": sw_connect_get_com_member,
        "document_needs_save": docs.needs_save_before_close,
        "read_top_level_paths": top_level,
        "save_document": lambda m, file_path=None, save_referenced=False: save(m),
        "close_open_documents": docs.close_documents,
        "sw_documents": docs,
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


def test_tool_returns_error_for_unopened_target(monkeypatch):
    a = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    sw = CloseSW([a], active=a)
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(paths=["x.SLDPRT"]))
    assert result["status"] == "error" and "x.SLDPRT" in result["message"] and "完整路径" in result["message"]
    assert sw.closed == []


def test_active_close_honours_save_changes(monkeypatch):
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    sw = CloseSW([b], active=b)
    saved = []
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True),
                      save=lambda m: saved.append(m) or True)
    assert saved == [b] and sw.closed == ["b.SLDPRT"] and result["saved_before_close"] is True


def test_active_close_without_saving_reports_ok(monkeypatch):
    # 318 真机：没东西要存时顶层 saved:false 被 normalize_tool_payload 改成 status:error
    for save_changes in (False, True):
        b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT")
        sw = CloseSW([b], active=b)
        result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=save_changes),
                          save=lambda m: pytest.fail("不该保存"))
        assert result["status"] == "ok" and result["saved_before_close"] is False and sw.closed == ["b.SLDPRT"]


def test_save_before_close_saves_references_only_for_assemblies(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "get_com_member", sw_connect_get_com_member, raising=False)
    monkeypatch.setattr(server, "save_document",
                        lambda m, file_path=None, save_referenced=False: calls.append((m.GetTitle(), save_referenced)) or True,
                        raising=False)
    asm = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    part = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT")
    assert server._save_before_close(asm) and server._save_before_close(part)
    assert calls == [("A.SLDASM", True), ("b.SLDPRT", False)]


def test_active_close_save_failure_keeps_document(monkeypatch):
    b = FakeDoc("b.SLDPRT", r"C:\W\b.SLDPRT", dirty=True)
    sw = CloseSW([b], active=b)
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True), save=lambda m: False)
    assert result["status"] == "error" and sw.closed == []


def test_active_close_saves_clean_assembly_when_its_component_changed(monkeypatch):
    # 审查 PR #49：不带 paths 关活动装配体时也要看组件；否则 CloseDoc 丢掉组件修改还报 ok、saved:false
    asm = FakeDoc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2)
    comp = FakeDoc("c.SLDPRT", r"C:\W\c.SLDPRT", dirty=True)
    _with_components(asm, comp)
    sw = CloseSW([asm, comp], active=asm, unload_with={"A.SLDASM": [comp]})
    saved = []
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True),
                      save=lambda m: saved.append(m.GetTitle()) or True,
                      top_level=lambda _sw: {docs.normalize_path(asm.GetPathName())})
    assert saved == ["A.SLDASM"] and result["status"] == "ok" and result["saved_before_close"] is True
    assert sw.closed[0] == "A.SLDASM"


def test_active_close_ignores_dirty_component_of_another_assembly(monkeypatch):
    a, b, ac, bc, top = _two_assemblies()
    sw = CloseSW([a, b, ac, bc], active=a, unload_with={"A.SLDASM": [ac]})
    saved = []
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(save_changes=True),
                      save=lambda m: saved.append(m.GetTitle()) or True, top_level=top)
    assert saved == [] and result["status"] == "ok" and result["saved_before_close"] is False
    assert sw.closed[0] == "A.SLDASM"


def test_save_before_close_passes_silent_and_save_referenced_to_save3(monkeypatch, sw_connect):
    """不用桩：_save_before_close 走真实的 sw_connect.save_document，断言 Save3 收到的选项值。"""
    import types as _types

    monkeypatch.setattr(sw_connect, "pythoncom", _types.SimpleNamespace(VT_BYREF=0x4000, VT_I4=3), raising=False)
    monkeypatch.setattr(sw_connect, "VARIANT", lambda *_a: _types.SimpleNamespace(value=0), raising=False)
    monkeypatch.setattr(server, "save_document", sw_connect.save_document, raising=False)
    monkeypatch.setattr(server, "get_com_member", sw_connect_get_com_member, raising=False)
    options = []

    class Doc(FakeDoc):
        def Save3(self, opts, _errors, _warnings):
            options.append(opts)
            return True

    assert server._save_before_close(Doc("A.SLDASM", r"C:\W\A.SLDASM", doc_type=2))
    assert server._save_before_close(Doc("b.SLDPRT", r"C:\W\b.SLDPRT"))
    assert options == [1 | 4, 1]  # swSaveAsOptions_Silent | SaveReferenced；零件只 Silent


def test_pathless_titles_option(monkeypatch):
    for extra in ({"paths": ["a.SLDPRT"]}, {"close_all": True}, {"save_changes": True}):
        with pytest.raises(ValueError, match="pathless_titles"):
            server.SolidWorksCloseDocumentsInput(pathless_titles=["x"], **extra)
    saved = FakeDoc("a.SLDPRT", r"C:\W\a.SLDPRT")
    sw = CloseSW([saved], active=saved)
    monkeypatch.setattr(server, "sw_documents", docs, raising=False)
    result, _ = _call(monkeypatch, sw, server.SolidWorksCloseDocumentsInput(pathless_titles=["a.SLDPRT"]))
    assert result["status"] == "error" and sw.closed == []


def _close_all(monkeypatch, sw, save=None):
    params = server.SolidWorksCloseDocumentsInput(close_all=True, save_changes=save is not None)
    return _call(monkeypatch, sw, params, save=save)[0]


def test_close_all_discards_dirty_without_active(monkeypatch):
    sw = CloseSW([FakeDoc("New", "", dirty=True)])
    calls = []

    def bulk(include_unsaved):
        calls.append(include_unsaved)
        sw.documents.clear()

    sw.CloseAllDocuments = bulk
    result = _close_all(monkeypatch, sw)
    assert calls == [True] and not sw.close_names
    assert result["status"] == "ok" and result["closed"] == "all"


def test_close_all_retries_assembly_first(monkeypatch):
    sw = CloseSW([FakeDoc("New", ""), FakeDoc("A", "/A.SLDASM", 2)])
    sw.CloseAllDocuments = lambda include: False
    assert _close_all(monkeypatch, sw)["closed"] == "all"
    assert sw.close_names == ["/A.SLDASM", "New"]


def test_close_all_reports_remaining(monkeypatch):
    sw = CloseSW([FakeDoc("New", "", dirty=True)], keep_open=["New"])
    sw.CloseAllDocuments = lambda include: True
    result = _close_all(monkeypatch, sw)
    assert sw.close_names == ["New"] * 3
    assert result["status"] == "partial" and result.get("closed") != "all"
    assert result["still_open"][0]["title"] == "New"
    assert result["still_open"][0]["dirty"] and result["failed"][0]["reason"]


def test_close_all_preserves_unsaved(monkeypatch):
    good = FakeDoc("Good", "/good", dirty=True)
    bad = FakeDoc("Bad", "/bad", dirty=True)
    new = FakeDoc("New", "", dirty=True)
    bad.Visible = new.Visible = True
    sw = CloseSW([good, bad, new])
    saved = []

    def save(model):
        saved.append((model, list(sw.close_names)))
        if model is good:
            model.GetSaveFlag = lambda: False
        return model is good

    result = _close_all(monkeypatch, sw, save=save)
    assert saved == [(good, []), (bad, [])]
    assert sw.close_names == ["/good"]
    assert result["status"] == "partial" and result.get("closed") != "all"
    for field in ("failed", "still_open"):
        assert {d["title"] for d in result[field]} == {"Bad", "New"}


def test_close_all_empty(monkeypatch):
    assert _close_all(monkeypatch, CloseSW([]))["status"] == "ok"


def test_close_all_keeps_assembly_when_component_save_fails(monkeypatch):
    part = FakeDoc("Part", "/part", dirty=True)
    assembly = FakeDoc("A", "/assembly", 2)
    sw = CloseSW([assembly, part], unload_with={"A": [part]})
    result = _close_all(monkeypatch, sw, save=lambda model: False)
    assert result["status"] == "partial" and not sw.close_names
    assert len(result["still_open"]) == 2


def test_save_subassembly_dirties_previously_checked_top(monkeypatch):
    top = FakeDoc("Top", "/top", 2)
    sub = FakeDoc("Sub", "/sub", 2, dirty=True)
    sw = CloseSW([top, sub])
    saved = []

    def save(model):
        saved.append(model)
        model.GetSaveFlag = lambda: False
        if model is sub:
            top.GetSaveFlag = lambda: True
        return True

    result = _close_all(monkeypatch, sw, save=save)
    assert saved == [sub, top]
    assert result["closed"] == "all"


def test_save_never_clears_dirty_flag(monkeypatch):
    sw = CloseSW([FakeDoc("Part", "/part", dirty=True)])
    calls = []
    result = _close_all(monkeypatch, sw, save=lambda m: calls.append(m) or True)
    assert len(calls) == 5 and not sw.close_names
    assert result["status"] == "partial" and result["failed"][0]["dirty"]


def test_drawing_kept_when_hidden_part_save_fails(monkeypatch):
    part = FakeDoc("Part", "/part", dirty=True)
    part.Visible = False
    sw = CloseSW([FakeDoc("Drawing", "/drawing", 3), part], unload_with={"Drawing": [part]})
    result = _close_all(monkeypatch, sw, save=lambda m: False)
    assert not sw.close_names and result["status"] == "partial"
    for field in ("still_open", "failed"):
        assert {d["title"] for d in result[field]} == {"Part", "Drawing"}


def test_close_all_requires_enumeration():
    with pytest.raises(AttributeError):
        docs.close_all_documents(object())
    sw = CloseSW([])
    sw.GetDocuments = lambda: None
    assert docs.close_all_documents(sw)["closed"] == "all"


def test_close_all_readback_failure():
    sw = CloseSW([FakeDoc("A", "/a")])

    def broken():
        raise RuntimeError("enumeration failed")

    sw.CloseAllDocuments = lambda include: setattr(sw, "GetDocuments", broken)
    with pytest.raises(RuntimeError, match="enumeration failed"):
        docs.close_all_documents(sw)


@pytest.mark.parametrize("dirty", [False, True])
def test_duplicate_pathless_titles_are_independent(monkeypatch, dirty):
    sw = CloseSW([FakeDoc("New", "", dirty=dirty) for _ in range(2)])
    result = _close_all(monkeypatch, sw, save=lambda m: True)
    assert not sw.close_names and result["status"] == "partial"
    assert len(result["failed"]) == len(result["still_open"]) == 2


@pytest.mark.parametrize("visible", [False, None])
def test_hidden_pathless_dirty_part_stops_all_closes(monkeypatch, visible):
    hidden = FakeDoc("New", "", dirty=True)
    hidden.Visible = visible
    front = FakeDoc("Front", "/front")
    front.Visible = True
    sw = CloseSW([front, hidden], active=front, unload_with={"Front": [hidden]})
    result = _close_all(monkeypatch, sw, save=lambda m: True)
    assert not sw.close_names and result["status"] == "partial"
    assert [d["title"] for d in result["still_open"]] == ["Front", "New"]
    assert any(d["title"] == "New" and "无路径" in d["reason"] for d in result["failed"])


def test_unexpected_unload_preserves_pathless_failure(monkeypatch):
    new = FakeDoc("New", "", dirty=True)
    new.Visible = True
    sw = CloseSW([FakeDoc("Front", "/front"), new], unload_with={"Front": [new]})
    result = _close_all(monkeypatch, sw, save=lambda m: True)
    assert result["status"] == "partial" and not result["still_open"]
    assert result["failed"][0]["title"] == "New"


def test_recheck_each_close_skips_newly_dirty_and_unloaded(monkeypatch):
    first, second, third = [FakeDoc(name, "/" + name) for name in "ABC"]
    second.Visible = True
    sw = CloseSW([first, second, third], unload_with={"A": [third]})
    close = sw.CloseDoc

    def close_and_dirty(name):
        close(name)
        second.GetSaveFlag = lambda: True

    sw.CloseDoc = close_and_dirty
    result = _close_all(monkeypatch, sw, save=lambda m: True)
    assert sw.close_names == ["/A"] and result["status"] == "partial"
    assert result["still_open"][0]["title"] == "B" and result["failed"][0]["dirty"]
