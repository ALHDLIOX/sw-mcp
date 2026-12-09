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
    assert r"C:\Work\A.SLDPRT" in str(info.value)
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
