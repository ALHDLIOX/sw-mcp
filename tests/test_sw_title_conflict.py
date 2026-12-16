"""STEP 导入与已打开文档重名、关无路径文档、65536 错误信息（issue #103，假 COM）。"""
from __future__ import annotations

import os

import pytest

from scripts import sw_connect
from scripts import sw_documents as docs
from tests.test_sw_documents import CloseSW, FakeDoc

PART = r"C:\W\pA.SLDPRT"


class Doc(FakeDoc):
    """可改标题的文档；retitle=False 模拟 SetTitle2 不生效。"""

    def __init__(self, title, path="", retitle=True, **kwargs):
        super().__init__(title, path, **kwargs)
        self.title = title
        self.GetTitle = lambda: self.title
        self.retitle = retitle

    def SetTitle2(self, name):
        if self.retitle:
            self.title = name
        return self.retitle


class SW(CloseSW):
    """CloseDoc 按完整路径或标题取列表里第一个（和真机的歧义一致）。"""

    def CloseDoc(self, name):
        self.close_names.append(name)
        gone = next(d for d in self.documents if name in (d.GetPathName(), d.GetTitle()))
        self.documents.remove(gone)


class ImportSW(SW):
    def __init__(self, documents, errors=0):
        super().__init__(documents, documents[0] if documents else None)
        self.loaded = []
        self.errors = errors

    def GetOpenDocumentByName(self, _path):
        return None

    def GetImportFileData(self, _path):
        return object()

    def LoadFile4(self, path, _arg, _data, errors):
        self.loaded.append(path)
        model = Doc("pA.SLDPRT")
        self.documents.append(model)
        self.active = model
        return model

    def OpenDoc6(self, _path, _type, _options, _config, errors, _warnings):
        errors.value = self.errors
        return None


@pytest.fixture
def step(tmp_path, monkeypatch):
    monkeypatch.setattr(sw_connect, "ensure_default_templates", lambda _sw: True)
    source = tmp_path / "pA.step"
    source.write_bytes(b"ISO-10303-21")
    return str(source)


@pytest.mark.parametrize("title,path", [("pA.SLDPRT", PART), ("pA", ""), ("PA.sldasm", r"C:\W\PA.sldasm")])
def test_import_refused_when_title_taken(step, title, path):
    sw = ImportSW([Doc(title, path)])
    with pytest.raises(docs.DocumentTitleConflictError) as info:
        sw_connect.open_document(sw, step, raise_on_error=True)
    assert info.value.code == "DOCUMENT_TITLE_CONFLICT" and title in str(info.value)
    assert sw.loaded == []
    assert sw_connect.open_document(sw, step) is None and sw.loaded == []


def test_import_proceeds_without_conflict_or_when_allowed(step):
    other = ImportSW([Doc("pA.SLDDRW", r"C:\W\pA.SLDDRW"), Doc("pB.SLDPRT", r"C:\W\pB.SLDPRT")])
    assert sw_connect.open_document(other, step, raise_on_error=True) is not None
    internal = ImportSW([Doc("pA.SLDPRT", PART)])
    assert sw_connect.open_document(internal, step, raise_on_error=True, allow_title_conflict=True) is not None
    assert len(internal.loaded) == 1


def test_native_import_checks_title():
    from scripts.sw_native_wire import invoke_native

    target = os.path.abspath("pA.SLDPRT")  # invoke_native 要求本机绝对路径
    sw = ImportSW([Doc("pA.SLDPRT", target)])
    with pytest.raises(docs.DocumentTitleConflictError):
        invoke_native(sw, target, "import", step_path=os.path.abspath("pA.step"))


def test_close_pathless_keeps_saved_same_title():
    saved, imported = Doc("pA.SLDPRT", PART), Doc("pA.SLDPRT")
    sw = SW([saved, imported], active=saved)
    result = docs.close_pathless_documents(sw, ["pa.sldprt"])
    assert result["status"] == "ok" and sw.documents == [saved]
    assert sw.close_names[0].startswith("swmcp_step_")
    assert result["closed"][0]["title"] == "pA.SLDPRT" and result["active_path"] == PART


def test_close_pathless_refuses_when_retitle_fails():
    saved, imported = Doc("pA.SLDPRT", PART), Doc("pA.SLDPRT", retitle=False)
    sw = SW([saved, imported], active=saved)
    result = docs.close_pathless_documents(sw, ["pA.SLDPRT"])
    assert result["status"] == "partial" and sw.close_names == [] and sw.documents == [saved, imported]


def test_close_pathless_unknown_title_closes_nothing():
    sw = SW([Doc("pA.SLDPRT", PART), Doc("x")])
    with pytest.raises(docs.CloseTargetError):
        docs.close_pathless_documents(sw, ["x", "pA.SLDPRT"])
    assert sw.close_names == []


def test_same_title_open_error_names_blocker(tmp_path):
    part = tmp_path / "pA.SLDPRT"
    part.write_bytes(b"x")
    sw = ImportSW([Doc("pA.SLDPRT")], errors=65536)
    with pytest.raises(sw_connect.SolidWorksDocumentOpenError) as info:
        sw_connect.open_document(sw, str(part), raise_on_error=True)
    assert info.value.code == "DOCUMENT_TITLE_CONFLICT"
    assert 'pathless_titles=["pA.SLDPRT"]' in str(info.value)


class AsmSW(SW):
    """关无路径装配体时，随它加载的有路径组件一起卸载。"""

    def __init__(self, documents, component):
        super().__init__(documents, documents[0])
        self.component = component

    def CloseDoc(self, name):
        super().CloseDoc(name)
        if name == "Assem1" and self.component in self.documents:
            self.documents.remove(self.component)


def test_close_pathless_assembly_unloading_component_is_not_mismatch():
    comp = Doc("c.SLDPRT", r"C:\W\c.SLDPRT")
    other = Doc("d.SLDPRT", r"C:\W\d.SLDPRT")
    asm = Doc("Assem1")
    sw = AsmSW([other, asm, comp], comp)
    result = docs.close_pathless_documents(
        sw, ["Assem1"], top_level=lambda _sw: {docs.normalize_path(other.GetPathName())})
    assert result["status"] == "ok" and sw.documents == [other]
    # 不给 top_level 时仍按多关处理（旧行为）
    sw = AsmSW([other, Doc("Assem1"), comp], comp)
    assert "error" in docs.close_pathless_documents(sw, ["Assem1"])
