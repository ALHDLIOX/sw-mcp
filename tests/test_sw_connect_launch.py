"""@brief issue #61：没有进程时 connect_solidworks 按可执行文件启动并经 ROT 附着，不再用 Dispatch 拉起。

全部用假进程、假 COM、假时钟，不碰真实 SolidWorks。真机待验证见 PR 描述。
"""
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scripts import sw_connect, sw_restart

EXE = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"
PROG_ID = "SldWorks.Application"


class App:
    """@brief 刚启动的实例替身。"""
    def __init__(self, pid=21920, revision="32.5.0"):
        self.pid, self.revision, self.exited, self.ActiveDoc, self.Visible = pid, revision, False, None, None

    def RevisionNumber(self):
        return self.revision

    def GetProcessID(self):
        return self.pid

    def ExitApp(self):
        self.exited = True


class World:
    """@brief 假世界：启动后 register_after 秒才进 ROT（None 表示一直不进），用假时钟推进。"""
    def __init__(self, app, register_after=0.0, exe=EXE, before=None):
        self.app, self.register_after, self.exe = app, register_after, exe
        self.now, self.launched_at = 0.0, None
        self.launched, self.dispatched, self.attach_names = [], [], []
        self.processes = {} if before is None else before

    def get_active_object(self, name):
        self.attach_names.append(name)
        if self.launched_at is None or self.register_after is None or self.now - self.launched_at < self.register_after:
            raise OSError(-2147221021, "Operation unavailable")
        return self.app

    def launch(self, executable):
        self.launched.append(executable)
        self.launched_at = self.now
        self.processes = {**self.processes, self.app.pid: 2024}

    def sleep(self, seconds):
        self.now += seconds

    def platform(self):
        return sw_restart.Platform(executable=lambda: self.exe, launch=self.launch,
                                   get_active_object=self.get_active_object,
                                   clock=lambda: self.now, sleep=self.sleep)

    def dispatch(self, prog_id):
        self.dispatched.append(prog_id)
        return self.app


@pytest.fixture
def world_for(monkeypatch):
    """@brief 装配假世界：无需 pywin32、不启动真实进程、不等真实时间。"""
    def install(world, timeout="120"):
        monkeypatch.setattr(sw_connect, "ensure_solidworks_installed", lambda: None)
        monkeypatch.setattr(sw_connect, "ensure_instance_responsive", lambda prog_id: None)
        monkeypatch.setattr(sw_connect, "solidworks_processes", lambda: dict(world.processes))
        monkeypatch.setattr(sw_connect, "_LaunchGuard", contextlib.nullcontext)
        monkeypatch.setattr(sw_connect, "_launch_platform", lambda version: world.platform())
        # 就绪等待里的真实 sleep 不该被命中：假实例读 RevisionNumber 一次就成功
        monkeypatch.setattr(sw_connect, "win32com_client", SimpleNamespace(
            GetActiveObject=world.get_active_object, Dispatch=world.dispatch))
        monkeypatch.setenv("SW_MCP_RESTART_TIMEOUT", timeout)
        monkeypatch.delenv("SW_ATTACH_EXISTING_DISPATCH", raising=False)
        monkeypatch.delenv("SW_MCP_RESTART_TASK", raising=False)
        return world
    return install


def test_no_process_launches_executable_and_attaches_through_rot(world_for):
    app = App()
    world = world_for(World(app, register_after=6.0))
    sw, _, metadata = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert sw is app
    assert world.launched == [EXE]
    assert world.dispatched == []  # 不再经 COM 激活拉起（带 -Embedding、不进 ROT）
    assert metadata["launch_method"] == "executable"
    assert metadata["started_by_cad_studio"] is True and metadata["process_id"] == 21920
    assert "warnings" not in metadata
    assert app.Visible is True  # 新启动的实例照旧遵循 visible
    assert set(world.attach_names) == {PROG_ID}


def test_versioned_request_attaches_by_versioned_prog_id(world_for):
    app = App(revision="32.5.0")
    world = world_for(World(app, register_after=0.0))
    _, _, metadata = sw_connect.connect_solidworks(version=2024, wait_seconds=1, return_metadata=True)
    assert metadata["requested_version"] == 2024 and metadata["actual_version"] == 2024
    assert set(world.attach_names) == {"SldWorks.Application.32"}


def test_other_version_running_still_launches_requested_version(world_for):
    app = App(pid=900, revision="34.0.0")
    world = world_for(World(app, register_after=0.0, before={7: 2024}))
    _, _, metadata = sw_connect.connect_solidworks(version=2026, wait_seconds=1, return_metadata=True)
    assert world.launched == [EXE] and world.dispatched == []
    assert metadata["started_by_cad_studio"] is True and metadata["actual_version"] == 2026


def test_never_registered_in_rot_times_out_with_clear_error(world_for):
    app = App()
    world = world_for(World(app, register_after=None), timeout="30")
    with pytest.raises(sw_connect.SolidWorksConnectionError) as caught:
        sw_connect.connect_solidworks(wait_seconds=1)
    assert caught.value.code == "SW_LAUNCH_TIMEOUT"
    assert "30 秒" in str(caught.value) and EXE in str(caught.value)
    assert world.launched == [EXE]
    assert world.dispatched == []  # 超时不再 Dispatch 兜底：进程可能仍在加载，重复拉起会出两个实例
    assert world.now >= 30  # 超时沿用 SW_MCP_RESTART_TIMEOUT
    assert app.exited is False  # 没取到实例，不杀进程


def test_launch_wait_follows_restart_timeout_setting(world_for):
    app = App()
    world = world_for(World(app, register_after=90.0), timeout="120")
    sw, _, _ = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert sw is app and world.now >= 90  # wait_seconds=1 不会把冷启动卡成超时


def test_launch_action_failure_is_reported_without_dispatch(world_for):
    world = world_for(World(App(), register_after=0.0))

    def denied(_):
        raise sw_restart.RestartError("SW_RESTART_BREAKAWAY_DENIED", "Job 不允许 breakaway")
    world.launch = denied
    with pytest.raises(sw_connect.SolidWorksConnectionError) as caught:
        sw_connect.connect_solidworks(wait_seconds=1)
    assert caught.value.code == "SW_RESTART_BREAKAWAY_DENIED" and "breakaway" in str(caught.value)
    assert world.dispatched == []


def test_unexpected_launch_error_becomes_launch_failed(world_for):
    world = world_for(World(App(), register_after=0.0))

    def boom(_):
        raise OSError("拒绝访问")
    world.launch = boom
    with pytest.raises(sw_connect.SolidWorksConnectionError) as caught:
        sw_connect.connect_solidworks(wait_seconds=1)
    assert caught.value.code == "SW_LAUNCH_FAILED" and "拒绝访问" in str(caught.value)
    assert world.dispatched == []


def test_executable_not_found_falls_back_to_dispatch_with_warning(world_for):
    app = App()
    world = world_for(World(app, exe=None))
    sw, _, metadata = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert sw is app and world.dispatched == [PROG_ID] and world.launched == []
    assert metadata["launch_method"] == "dispatch"
    (warning,) = metadata["warnings"]
    assert "不在 ROT" in warning and "solidworks_restart" in warning


def test_existing_instance_in_rot_is_attached_without_launching(world_for):
    app = App(pid=7)
    world = world_for(World(app, register_after=0.0, before={7: 2024}))
    world.launched_at = -1.0  # 已经在 ROT 里
    sw, _, metadata = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert sw is app and world.launched == [] and world.dispatched == []
    assert metadata["started_by_cad_studio"] is False
    assert "launch_method" not in metadata and "warnings" not in metadata


def test_unready_existing_instance_still_blocks_duplicate_launch(world_for):
    app = App(pid=7)
    world = world_for(World(app, register_after=None, before={7: 2024}))
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_INSTANCE_NOT_READY"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert world.launched == [] and world.dispatched == []


def test_version_specific_executable_lookup(monkeypatch):
    items = [{"version": "2026", "executable": "A.exe"}, {"version": "2024", "executable": "B.exe"}]
    monkeypatch.setattr("scripts.cad_installation.discover_installations", lambda product: items)
    assert sw_connect._executable_for_year(2024) == "B.exe"
    assert sw_connect._executable_for_year(2022) is None


def test_launch_solidworks_rejects_quoted_path_without_launching():
    world = World(App(), exe='C:\\x"y\\SLDWORKS.exe')
    with pytest.raises(sw_restart.RestartError) as caught:
        sw_restart.launch_solidworks(platform=world.platform())
    assert caught.value.code == "SW_RESTART_EXE_INVALID" and world.launched == []


def test_solidworks_connect_payload_carries_launch_method_and_warnings(monkeypatch):
    """@brief 兜底拉起的不进 ROT 后果要出现在工具返回里；原有 2 元组替身仍兼容。"""
    import json
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server

    class Sw:
        GetProcessID = 123
        RevisionNumber = "34.1.1"

    metadata = {"launch_method": "dispatch", "warnings": ["不在 ROT 里"]}
    monkeypatch.setattr(server, "connect_solidworks", lambda **kw: (Sw(), None, metadata), raising=False)
    monkeypatch.setattr(server, "get_com_member", lambda obj, name: getattr(obj, name), raising=False)
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt: json.dumps(op()))
    result = json.loads(server.solidworks_connect(server.SolidWorksConnectInput()))
    assert result["launch_method"] == "dispatch" and result["warnings"] == ["不在 ROT 里"]
    monkeypatch.setattr(server, "connect_solidworks", lambda **kw: (Sw(), None), raising=False)
    result = json.loads(server.solidworks_connect(server.SolidWorksConnectInput()))
    assert "warnings" not in result and "launch_method" not in result
