"""
Shared pytest fixtures for get_com_member tests (issue #16).

No SolidWorks and no pywin32 required. The get_com_member fixture stubs
sw_preflight temporarily during import, restoring sys.modules and sys.path
after the module. Placed in conftest.py so all test modules in tests/ share it
via pytest fixture discovery (no imports needed).
"""
import os
import sys
import tempfile
import types
import importlib.util
from contextlib import contextmanager
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")

# MCP 服务端在导入时读取运行模式。发布默认是 search（精简发现），而既有回归
# 针对的是完整工具面和逐工具行为，这里显式固定成 full，避免默认值变化悄悄
# 改变这些测试的语义；发现模式本身在 test_mcp_discovery.py 里单独覆盖。
os.environ.setdefault("SW_MCP_DISCOVERY", "full")
os.environ.setdefault("SW_MCP_APPROVAL", "client")
os.environ.setdefault(
    "SW_MCP_APPROVAL_DIR",
    os.path.join(tempfile.gettempdir(), "sw-mcp-test-approvals"),
)


@pytest.fixture(autouse=True)
def _reset_sw_connection_cache():
    """
    本 fork 的 sw_connect 按线程缓存已连接的 SolidWorks（088bdee）。pytest 在同一
    线程里跑所有用例，前一个用例连上的替身会被后一个用例直接复用，绕过它要测的
    附着逻辑。每个用例前后清掉；不主动导入 sw_connect（Mac 上导入会去装 pywin32）。
    """
    def clear():
        for name, module in list(sys.modules.items()):
            state = getattr(module, "_connection_state", None) if name.endswith("sw_connect") else None
            if state is not None and hasattr(state, "application"):
                state.application = None

    clear()
    yield
    clear()


@contextmanager
def _imported_sw_connect():
    """
    Context manager that imports sw_connect with stubbed sw_preflight.
    Yields the imported module. Restores sys.modules/sys.path on exit.
    """
    # Track EXACTLY what we modify - surgical isolation
    sw_preflight_existed = "sw_preflight" in sys.modules
    orig_sw_preflight = sys.modules.get("sw_preflight")
    path_inserted = SCRIPTS_DIR not in sys.path
    sw_connect_existed = "sw_connect_under_test" in sys.modules
    orig_sw_connect = sys.modules.get("sw_connect_under_test")

    # Stub sw_preflight: harmless placeholders, no-op ensure
    stub = types.ModuleType("sw_preflight")
    stub.import_com_dependencies = lambda: (object(), object(), object())
    stub.ensure_solidworks_installed = lambda: None
    sys.modules["sw_preflight"] = stub

    if path_inserted:
        sys.path.insert(0, SCRIPTS_DIR)

    try:
        spec = importlib.util.spec_from_file_location(
            "sw_connect_under_test", os.path.join(SCRIPTS_DIR, "sw_connect.py")
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        # Surgical teardown
        if sw_connect_existed and orig_sw_connect is not None:
            sys.modules["sw_connect_under_test"] = orig_sw_connect
        elif not sw_connect_existed and "sw_connect_under_test" in sys.modules:
            del sys.modules["sw_connect_under_test"]

        if path_inserted and SCRIPTS_DIR in sys.path:
            sys.path.remove(SCRIPTS_DIR)

        if sw_preflight_existed and orig_sw_preflight is not None:
            sys.modules["sw_preflight"] = orig_sw_preflight
        elif not sw_preflight_existed and "sw_preflight" in sys.modules:
            del sys.modules["sw_preflight"]


@pytest.fixture(scope="module")
def get_com_member():
    """Import get_com_member function without needing Windows/pywin32."""
    with _imported_sw_connect() as module:
        yield module.get_com_member


@pytest.fixture
def fake_com_obj():
    """Fake COM object with attributes and callables for testing."""
    class _Obj:
        color = "red"

        def GetTitle(self):
            return "part1"

        def Add(self, a, b):
            return a + b

        def RaiseError(self):
            raise RuntimeError("COM error")

    return _Obj


@pytest.fixture(scope="module")
def sw_connect():
    """Import sw_connect module without needing Windows/pywin32."""
    with _imported_sw_connect() as module:
        yield module


class FakeFeature:
    """Mock SolidWorks Feature."""
    Name = ""


class FakeFeatureManager:
    """Record FeatureCut4 arguments."""
    def __init__(self):
        self.cut_calls = []

    def FeatureCut4(self, *args):
        self.cut_calls.append(args)
        return FakeFeature()


class FakeModel:
    """Minimal model interface for extrude_cut."""
    def __init__(self):
        self.FeatureManager = FakeFeatureManager()

    def ClearSelection2(self, clear_all):
        return True


@pytest.fixture
def cut_model(monkeypatch):
    """Fake model with FeatureCut4 call recording and sketch selection bypassed."""
    # 仅切除测试加载 Windows 后端，纯 core/eval 测试无需导入 COM。
    from scripts import sw_part

    model = FakeModel()
    monkeypatch.setattr(sw_part, "_ensure_sketch_selected", lambda *args: None)
    return model
