"""SolidWorks 文档打开兼容路径测试。"""
from pathlib import Path

import pytest

from scripts import sw_connect, sw_documents


class FakeModel:
    """@brief 最小文档对象。"""

    def __init__(self, path=r"C:\Work\part.sldprt"):
        self.GetPathName = lambda: path
        self.GetTitle = lambda: path.rsplit("\\", 1)[-1]


class ActivatingSolidWorks:
    """@brief 记录 ActivateDoc3 调用；stuck=True 时活动文档切不过去。"""

    def __init__(self, target, active, opened=True, stuck=False):
        self.target, self.ActiveDoc, self.opened, self.stuck = target, active, opened, stuck
        self.activated = []

    def GetOpenDocumentByName(self, _path):
        return self.target if self.opened else None

    def OpenDoc6(self, *_args):
        assert not self.opened, "不应重复打开已加载文档"
        _args[-1].value = 32
        self.ActiveDoc = self.target
        return self.target

    def ActivateDoc3(self, name, *_args):
        self.activated.append(name)
        if not self.stuck:
            self.ActiveDoc = self.target


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "part.sldprt"
    path.write_bytes(b"part")
    return path


@pytest.mark.parametrize("opened, already_active, activated", [
    (True, False, ["part.sldprt"]),  # 已打开但不是活动文档
    (True, True, []),                # 已经是活动文档
    (False, False, []),              # 新打开
])
def test_open_document_leaves_target_active(source, monkeypatch, opened, already_active, activated):
    """@brief 三种情况返回后目标都是活动文档，并报告 reused/active。"""
    monkeypatch.setattr(sw_connect, "count_top_level_documents", lambda _sw: 0)
    target, other = FakeModel(), FakeModel(r"C:\Work\other.sldprt")
    sw = ActivatingSolidWorks(target, target if already_active else other, opened=opened)
    state = {}

    assert sw_connect.open_document(sw, source, state=state) is target
    assert sw.ActiveDoc is target
    assert sw.activated == activated
    warnings = {"code": 0, "names": []} if opened else {"code": 32, "names": ["swFileLoadWarning_NeedsRegen"]}
    assert state == {"reused": opened, "active": True, "load_warnings": warnings, "needs_rebuild": None}


def test_open_document_raises_when_activation_fails(source):
    """@brief 切不过去时报错，即使 raise_on_error=False。"""
    sw = ActivatingSolidWorks(FakeModel(), FakeModel(r"C:\Work\other.sldprt"), stuck=True)
    state = {}

    with pytest.raises(sw_documents.ActivationMismatchError):
        sw_connect.open_document(sw, source, state=state)
    assert sw.activated == ["part.sldprt", r"C:\Work\part.sldprt"]
    assert state == {}


def test_open_document_reuses_existing_model(tmp_path):
    """@brief 装配体已加载组件时不重复调用 OpenDoc6。"""
    source = tmp_path / "part.sldprt"
    source.write_bytes(b"part")
    expected = FakeModel()

    class FakeSolidWorks:
        ActiveDoc = expected

        def GetOpenDocumentByName(self, path):
            assert Path(path) == source.resolve()
            return expected

        def OpenDoc6(self, *_args):
            raise AssertionError("不应重复打开已加载文档")

    assert sw_connect.open_document(FakeSolidWorks(), source) is expected


def test_open_document_falls_back_to_dynamic_proxy(tmp_path, monkeypatch):
    """@brief makepy 拒绝 by-ref VARIANT 时使用动态代理。"""
    source = tmp_path / "part.sldprt"
    source.write_bytes(b"part")
    expected = FakeModel()

    class GeneratedSolidWorks:
        _oleobj_ = object()
        ActiveDoc = expected

        def GetOpenDocumentByName(self, _path):
            return None

        def OpenDoc6(self, *_args):
            raise TypeError("int() argument must not be VARIANT")

    class DynamicSolidWorks:
        def OpenDoc6(self, _path, _doc_type, _options, _configuration, errors, warnings):
            errors.value = 0
            warnings.value = 0
            return expected

    monkeypatch.setattr(
        sw_connect.win32com_client.dynamic,
        "DumbDispatch",
        lambda ole_object, _name: DynamicSolidWorks() if ole_object is GeneratedSolidWorks._oleobj_ else None,
    )

    assert sw_connect.open_document(GeneratedSolidWorks(), source, silent=True) is expected


def test_step_import_falls_back_to_dynamic_loadfile4(tmp_path, monkeypatch):
    """@brief SW2026 LoadFile4 的 by-ref VARIANT 失败时也必须切换动态代理。"""
    source = tmp_path / "complex.step"
    source.write_bytes(b"ISO-10303-21")
    expected = FakeModel()
    import_data = object()

    class GeneratedSolidWorks:
        _oleobj_ = object()
        ActiveDoc = expected

        def GetOpenDocumentByName(self, _path):
            return None

        def GetImportFileData(self, _path):
            return import_data

        def LoadFile4(self, *_args):
            raise TypeError("int() argument must not be VARIANT")

    class DynamicSolidWorks:
        def LoadFile4(self, path, argument, data, errors):
            assert Path(path) == source.resolve()
            assert argument == "r"
            assert data is import_data
            errors.value = 0
            return expected

    monkeypatch.setattr(sw_connect, "ensure_default_templates", lambda _sw: True)
    monkeypatch.setattr(
        sw_connect.win32com_client.dynamic,
        "DumbDispatch",
        lambda ole_object, _name: DynamicSolidWorks()
        if ole_object is GeneratedSolidWorks._oleobj_
        else None,
    )

    assert sw_connect.open_document(GeneratedSolidWorks(), source) is expected
