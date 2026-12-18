"""add_component 兜底流程（零件未打开）的离线测试，假 COM。"""
import importlib
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def sw_assembly(monkeypatch):
    """无 pywin32 的环境（Mac）也能导入 sw_assembly：导入期替换 COM 依赖，用完还原模块缓存。"""
    from scripts import sw_preflight

    stub = (types.SimpleNamespace(VT_BYREF=0, VT_I4=0, VT_DISPATCH=0), types.SimpleNamespace(), lambda *a: None)
    monkeypatch.setattr(sw_preflight, "import_com_dependencies", lambda *a, **k: stub)
    saved = {n: sys.modules.pop(n) for n in list(sys.modules)
             if n in ("scripts.sw_assembly", "scripts.sw_connect")}
    module = importlib.import_module("scripts.sw_assembly")
    globals()["sw_assembly"] = module
    yield module
    for n in ("scripts.sw_assembly", "scripts.sw_connect"):
        sys.modules.pop(n, None)
    sys.modules.update(saved)


class FakeDoc:
    def __init__(self, title, path=""):
        self.title = title
        self.path = path

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return self.path


class FakeAsm(FakeDoc):
    """零件没打开时 AddComponent 返回 None；部件已打开（open_part_done）后才成功。"""

    def __init__(self, title, path, sw):
        super().__init__(title, path)
        self.sw = sw
        self.add_calls = 0

    def AddComponent5(self, *args):
        self.add_calls += 1
        return object() if self.sw.part_open else None

    def AddComponent4(self, *args):
        return None


class FakeSw:
    def __init__(self, switch_works=True):
        self.part_open = False
        self.switch_works = switch_works
        self.ActiveDoc = None
        self.docs = {}
        self.activate_calls = []

    def ActivateDoc3(self, name, use_pref, option, errors):
        self.activate_calls.append(name)
        if not self.switch_works:
            return None
        for doc in self.docs.values():
            if name in (doc.title, doc.path):
                self.ActiveDoc = doc
        return None  # dynamic.Dispatch 下返回值不可信，只能回读


@pytest.fixture
def part_file(tmp_path):
    f = tmp_path / "p.SLDPRT"
    f.write_text("x")
    return f


def _setup(monkeypatch, part_file, title, path, switch_works=True):
    sw = FakeSw(switch_works)
    asm = FakeAsm(title, path, sw)
    part = FakeDoc("p.SLDPRT", str(part_file))
    sw.docs = {"asm": asm, "part": part}
    sw.ActiveDoc = asm

    def fake_open(sw_, p, read_only=False, silent=True, raise_on_error=False):
        sw_.part_open = True
        sw_.ActiveDoc = part  # 打开零件会把它切成活动文档
        return part

    monkeypatch.setattr(sw_assembly, "open_document", fake_open)
    return sw, asm, part


@pytest.mark.parametrize("title,path", [("Assem2", ""), ("a.SLDASM", "C:/w/a.SLDASM")])
def test_part_not_open_adds_in_one_call(monkeypatch, part_file, title, path):
    sw, asm, _ = _setup(monkeypatch, part_file, title, path)
    assert sw_assembly.add_component(asm, str(part_file), sw=sw) is not None
    assert sw.ActiveDoc is asm


@pytest.mark.parametrize("title,path", [("Assem2", ""), ("a.SLDASM", "C:/w/a.SLDASM")])
def test_switch_back_failure_reports_step_and_tries_restore(monkeypatch, part_file, title, path):
    sw, asm, part = _setup(monkeypatch, part_file, title, path, switch_works=False)
    sink = []
    assert sw_assembly.add_component(asm, str(part_file), sw=sw, error_sink=sink) is None
    assert "切回装配体" in sink[-1]
    # 先标题、有路径时再按路径各试一遍，失败后又整体恢复尝试一遍
    assert len(sw.activate_calls) == 2 * (2 if path else 1)
    assert sw.ActiveDoc is part  # 切换本身失效，假 COM 里零件仍在前台


def test_already_open_path_unchanged(monkeypatch, part_file):
    sw, asm, _ = _setup(monkeypatch, part_file, "a.SLDASM", "C:/w/a.SLDASM")
    sw.part_open = True
    opened = []
    monkeypatch.setattr(sw_assembly, "open_document", lambda *a, **k: opened.append(1))
    assert sw_assembly.add_component(asm, str(part_file), sw=sw) is not None
    assert asm.add_calls == 1 and not opened and not sw.activate_calls


def test_retry_add_component4_after_open(monkeypatch, part_file):
    sw, asm, _ = _setup(monkeypatch, part_file, "Assem2", "")
    result = object()
    calls = []

    def add4(*args):
        calls.append((sw.part_open, sw.ActiveDoc is asm))
        return result if sw.part_open else None

    monkeypatch.setattr(asm, "AddComponent5", lambda *args: None)
    monkeypatch.setattr(asm, "AddComponent4", add4)
    assert sw_assembly.add_component(asm, str(part_file), sw=sw) is result
    assert calls == [(False, True), (True, True)]
