"""已打开文档列表与激活的离线测试（假 COM 对象，不连 SolidWorks）。"""
from __future__ import annotations

import pytest

from scripts import sw_documents as docs


class FakeDoc:
    def __init__(self, title, path, doc_type=1, dirty=False, read_only=False):
        self.GetTitle = lambda: title
        self.GetPathName = lambda: path
        self.GetType = lambda: doc_type
        self.GetSaveFlag = lambda: dirty
        self.IsOpenedReadOnly = lambda: read_only


class FakeSW:
    """activate_land: 激活后实际落到的文档（可模拟回读不符）。"""

    def __init__(self, documents, active=None):
        self.documents = documents
        self.active = active
        self.activate_land = None
        self.activated = []
        self.opened = []

    def GetDocuments(self):
        return list(self.documents)

    @property
    def ActiveDoc(self):
        return self.active

    def ActivateDoc3(self, title, *_):
        self.activated.append(title)
        if self.activate_land is not None:
            self.active = self.activate_land
        else:
            self.active = next(d for d in self.documents if d.GetTitle() == title)


def all_top(_sw):
    """离线注入：把全部文档视为顶层（真机用 sw_connect.top_level_documents）。"""
    return {docs.normalize_path(d.GetPathName()) for d in _ALL}


A = FakeDoc("a.SLDPRT", r"C:\Work\A.SLDPRT", dirty=True)
B = FakeDoc("b.SLDASM", r"C:\Work\sub\B.SLDASM", doc_type=2, read_only=True)
_ALL = [A, B]


def test_list_fields_and_active_flag():
    result = docs.list_documents(FakeSW([A, B], active=B), top_level=all_top)
    assert result["active_path"] == r"C:\Work\sub\B.SLDASM"
    first, second = result["documents"]
    assert first == {"title": "a.SLDPRT", "path": r"C:\Work\A.SLDPRT", "type": 1,
                     "dirty": True, "read_only": False, "top_level": True, "active": False}
    assert second["type"] == 2 and second["read_only"] is True and second["active"] is True


def test_list_without_active_document():
    result = docs.list_documents(FakeSW([A], active=None), top_level=all_top)
    assert result["active_path"] is None
    assert result["documents"][0]["active"] is False


def test_activate_matches_path_case_and_separator_insensitive():
    sw = FakeSW([A, B], active=A)
    result = docs.activate_document(sw, "c:/work/SUB/b.sldasm")
    assert sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["opened"] is False


def test_activate_not_open_reports_open_documents():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.DocumentNotOpenError) as info:
        docs.activate_document(sw, r"C:\Work\Other.SLDPRT")
    # 只列文件名，不暴露目录
    listing = str(info.value).split("。", 1)[1]
    assert "A.SLDPRT" in listing and r"C:\Work" not in listing
    assert sw.activated == []


def test_activate_open_if_needed_uses_open_fn():
    sw = FakeSW([A], active=A)

    def open_fn(app, path):
        app.documents.append(B)

    result = docs.activate_document(sw, r"C:\Work\sub\B.SLDASM", open_if_needed=True, open_fn=open_fn)
    assert result["opened"] is True and sw.activated == ["b.SLDASM"]


def test_activate_readback_mismatch_raises():
    sw = FakeSW([A, B], active=A)
    sw.activate_land = A
    with pytest.raises(docs.ActivationMismatchError):
        docs.activate_document(sw, r"C:\Work\sub\B.SLDASM")


def test_list_marks_assembly_component_not_top_level():
    comp = FakeDoc("c.SLDPRT", r"C:\Work\C.SLDPRT")
    sw = FakeSW([A, comp], active=A)
    result = docs.list_documents(sw, top_level=lambda _sw: {docs.normalize_path(A.GetPathName())})
    assert [d["top_level"] for d in result["documents"]] == [True, False]


def test_list_unsaved_document_matched_by_title():
    new = FakeDoc("Part1", "")
    other = FakeDoc("Part2", "")
    result = docs.list_documents(FakeSW([new, other], active=other), top_level=lambda _sw: set())
    assert [d["active"] for d in result["documents"]] == [False, True]
    assert all(d["top_level"] for d in result["documents"])


class PseudoCallableDoc(FakeDoc):
    """模拟 win32com 动态分发的“伪可调用”ActiveDoc：能被调用，但调用即报找不到成员。"""

    def __call__(self):
        raise Exception("Member not found")


def test_pseudo_callable_active_doc_is_read_as_value():
    a = PseudoCallableDoc("a.SLDPRT", r"C:\Work\A.SLDPRT")
    sw = FakeSW([a], active=a)
    assert docs.list_documents(sw, top_level=lambda _s: {docs.normalize_path(a.GetPathName())})["active_path"] == a.GetPathName()
    b = PseudoCallableDoc("b.SLDASM", r"C:\Work\B.SLDASM")
    sw = FakeSW([a, b], active=a)
    assert docs.activate_document(sw, b.GetPathName())["status"] == "ok"


def test_activate_expands_env_and_user(monkeypatch):
    # %VAR% 形式只在 Windows 的 os.path 下展开，离线用 $VAR 验证展开确实发生
    monkeypatch.setenv("SWROOT", "C:/Work")
    sw = FakeSW([A], active=None)
    assert docs.activate_document(sw, "$SWROOT/a.sldprt")["status"] == "ok"


def test_activate_retries_with_full_path_on_title_clash():
    x1 = FakeDoc("X", r"C:\Work\X.SLDPRT")
    x2 = FakeDoc("X", r"C:\Work\X.SLDASM", doc_type=2)
    sw = FakeSW([x1, x2], active=x1)

    def activate(app, name):
        app.activated.append(name)
        app.active = x1 if name == "X" else next(d for d in app.documents if d.GetPathName() == name)

    result = docs.activate_document(sw, r"C:\Work\X.SLDASM", activate=activate)
    assert sw.activated == ["X", r"C:\Work\X.SLDASM"] and result["activated_path"] == x2.GetPathName()


def test_activate_open_if_needed_but_still_missing_raises():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.ActivationMismatchError):
        docs.activate_document(sw, r"C:\Work\B.SLDASM", open_if_needed=True, open_fn=lambda app, p: None)


# ---- issue #41：按文件名激活、歧义、列表截断 ---------------------------------------

def test_activate_by_unique_file_name_case_insensitive():
    sw = FakeSW([A, B], active=A)
    result = docs.activate_document(sw, "B.sldasm")
    assert sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["activated_path"] == r"C:\Work\sub\B.SLDASM"


def test_activate_ambiguous_file_name_lists_only_matches():
    x1 = FakeDoc("x.SLDPRT", r"C:\P1\X.SLDPRT")
    x2 = FakeDoc("x.SLDPRT", r"D:\P2\x.sldprt")
    sw = FakeSW([A, x1, x2], active=A)
    with pytest.raises(docs.AmbiguousDocumentError) as info:
        docs.activate_document(sw, "x.SLDPRT")
    text = str(info.value)
    assert r"C:\P1\X.SLDPRT" in text and r"D:\P2\x.sldprt" in text and "A.SLDPRT" not in text
    assert sw.activated == []


def test_activate_unknown_file_name_not_open():
    sw = FakeSW([A], active=A)
    with pytest.raises(docs.DocumentNotOpenError):
        docs.activate_document(sw, "Other.SLDPRT")
    # 只给文件名时不能打开（没有目录）
    with pytest.raises(docs.DocumentNotOpenError, match="完整路径"):
        docs.activate_document(sw, "Other.SLDPRT", open_if_needed=True, open_fn=lambda app, p: None)
    assert sw.activated == []


def test_not_open_listing_truncated_to_ten_with_total():
    many = [FakeDoc(f"p{i}.SLDPRT", rf"C:\Work\P{i}.SLDPRT") for i in range(59)]
    sw = FakeSW(many, active=many[0])
    with pytest.raises(docs.DocumentNotOpenError) as info:
        docs.activate_document(sw, r"C:\Work\Other.SLDPRT")
    text = str(info.value)
    assert "共 59 个" in text and "P9.SLDPRT" in text and "P10.SLDPRT" not in text


def test_is_bare_file_name():
    assert docs.is_bare_file_name("a.SLDPRT")
    assert not docs.is_bare_file_name(r"C:\Work\a.SLDPRT")
    assert not docs.is_bare_file_name("sub/a.SLDPRT")
    assert not docs.is_bare_file_name("C:a.SLDPRT")


def test_activate_by_file_name_with_open_if_needed_already_open_skips_open_fn():
    sw = FakeSW([A, B], active=A)
    calls = []
    result = docs.activate_document(sw, "b.sldasm", open_if_needed=True,
                                    open_fn=lambda app, p: calls.append(p))
    assert calls == [] and sw.activated == ["b.SLDASM"]
    assert result["status"] == "ok" and result["opened"] is False

# ---- close_documents --------------------------------------------------------

class CloseSW(FakeSW):
    """CloseDoc 会真的从列表里移除；关掉活动文档后前台落到列表里下一个（模拟 SolidWorks 乱切）。"""

    def __init__(self, documents, active=None, keep_open=()):
        super().__init__(documents, active)
        self.closed = []
        self.keep_open = set(keep_open)

    def CloseDoc(self, title):
        self.closed.append(title)
        if title in self.keep_open:
            return
        gone = next(d for d in self.documents if d.GetTitle() == title)
        self.documents.remove(gone)
        if self.active is gone or (self.documents and self.active is not None):
            # 关后台文档也让前台漂到第一个文档
            self.active = self.documents[0] if self.documents else None


def _trio():
    a = FakeDoc("A024.SLDASM", r"C:\W\A024.SLDASM", doc_type=2)
    b = FakeDoc("wrench_up.SLDPRT", r"C:\W\wrench_up.SLDPRT", dirty=True)
    c = FakeDoc("wrench_down.SLDPRT", r"C:\W\sub\wrench_down.SLDPRT", dirty=True)
    return a, b, c


def test_close_by_path_restores_active_document():
    a, b, c = _trio()
    sw = CloseSW([b, a, c], active=a)
    result = docs.close_documents(sw, [r"c:/w/SUB/wrench_down.sldprt"])
    assert sw.closed == ["wrench_down.SLDPRT"]
    assert [d.GetTitle() for d in sw.documents] == ["wrench_up.SLDPRT", "A024.SLDASM"]
    assert result["status"] == "ok"
    assert result["closed"] == [{"title": "wrench_down.SLDPRT", "path": r"C:\W\sub\wrench_down.SLDPRT",
                                 "saved": False, "discarded_changes": True}]
    # 关闭后前台被 SolidWorks 切到 wrench_up，应切回 A024
    assert sw.activated == ["A024.SLDASM"]
    assert result["active_path"] == r"C:\W\A024.SLDASM" and result["active_restored"] is True


def test_close_by_file_name_and_multiple_targets():
    a, b, c = _trio()
    sw = CloseSW([a, b, c], active=a)
    result = docs.close_documents(sw, ["WRENCH_UP.sldprt", "wrench_down"])
    assert sorted(sw.closed) == ["wrench_down.SLDPRT", "wrench_up.SLDPRT"]
    assert [d["title"] for d in result["closed"]] == ["wrench_up.SLDPRT", "wrench_down.SLDPRT"]
    assert sw.documents == [a]


def test_close_active_document_does_not_reactivate():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=b)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert sw.activated == [] and result["active_restored"] is False
    assert result["active_path"] == r"C:\W\A024.SLDASM"


def test_close_save_changes_saves_dirty_only():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    saved = []
    result = docs.close_documents(sw, ["wrench_up.SLDPRT", "A024.SLDASM"], save_changes=True,
                                  save=lambda m: saved.append(m.GetTitle()) or True)
    assert saved == ["wrench_up.SLDPRT"]
    assert result["closed"][0]["saved"] is True and result["closed"][0]["discarded_changes"] is False
    assert result["closed"][1]["saved"] is False and result["closed"][1]["discarded_changes"] is False


def test_close_save_failure_keeps_document_open():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"], save_changes=True, save=lambda m: False)
    assert sw.closed == [] and sw.documents == [a, b]
    assert result["status"] == "partial" and result["failed"][0]["reason"] == "保存失败，未关闭"


def test_close_without_save_discards_and_reports():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert result["closed"][0]["discarded_changes"] is True and result["closed"][0]["saved"] is False


def test_close_unresolved_target_closes_nothing():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    with pytest.raises(docs.CloseTargetError) as info:
        docs.close_documents(sw, ["wrench_up.SLDPRT", "missing.SLDPRT"])
    assert "missing.SLDPRT" in str(info.value) and "A024" not in str(info.value)
    assert sw.closed == []


def test_close_ambiguous_file_name_requires_full_path():
    x1 = FakeDoc("p.SLDPRT", r"C:\one\p.SLDPRT")
    x2 = FakeDoc("p.SLDPRT", r"C:\two\p.SLDPRT")
    sw = CloseSW([x1, x2], active=x1)
    with pytest.raises(docs.CloseTargetError, match="完整路径"):
        docs.close_documents(sw, ["p.SLDPRT"])
    assert sw.closed == []


def test_close_still_open_is_reported_not_claimed():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a, keep_open={"wrench_up.SLDPRT"})
    result = docs.close_documents(sw, ["wrench_up.SLDPRT"])
    assert result["status"] == "partial" and result["closed"] == []
    assert result["still_open"][0]["title"] == "wrench_up.SLDPRT"


def test_close_calls_on_closed_hook_and_dedupes_targets():
    a, b, c = _trio()
    sw = CloseSW([a, b], active=a)
    hooked = []
    docs.close_documents(sw, ["wrench_up.SLDPRT", r"C:\W\wrench_up.SLDPRT"], on_closed=hooked.append)
    assert hooked == [b] and sw.closed == ["wrench_up.SLDPRT"]
