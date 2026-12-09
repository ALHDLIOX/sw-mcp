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


A = FakeDoc("a.SLDPRT", r"C:\Work\A.SLDPRT", dirty=True)
B = FakeDoc("b.SLDASM", r"C:\Work\sub\B.SLDASM", doc_type=2, read_only=True)


def test_list_fields_and_active_flag():
    result = docs.list_documents(FakeSW([A, B], active=B))
    assert result["active_path"] == r"C:\Work\sub\B.SLDASM"
    first, second = result["documents"]
    assert first == {"title": "a.SLDPRT", "path": r"C:\Work\A.SLDPRT", "type": 1,
                     "dirty": True, "read_only": False, "active": False}
    assert second["type"] == 2 and second["read_only"] is True and second["active"] is True


def test_list_without_active_document():
    result = docs.list_documents(FakeSW([A], active=None))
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
