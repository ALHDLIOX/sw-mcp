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


@pytest.mark.parametrize("code,reason", [
    ("SW_RESTART_BREAKAWAY_DENIED", "Job 不允许 breakaway"),
    ("SW_RESTART_EXE_INVALID", "路径含引号"),
])
def test_failures_before_any_process_falls_back_to_dispatch_with_real_reason(world_for, code, reason):
    """@brief 还没起进程的失败（breakaway 被拒、路径非法）和找不到 exe 一样退回 Dispatch，warning 写真实原因。"""
    app = App()
    world = world_for(World(app, register_after=0.0))

    def denied(_):
        raise sw_restart.RestartError(code, reason)
    world.launch = denied
    sw, _, metadata = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert sw is app and world.dispatched == [PROG_ID]
    assert metadata["launch_method"] == "dispatch"
    (warning,) = metadata["warnings"]
    assert reason in warning and "还没有启动任何进程" in warning and "不在 ROT" in warning


def test_task_launch_failure_is_reported_without_dispatch(world_for):
    world = world_for(World(App(), register_after=0.0))

    def failed(_):
        raise sw_restart.RestartError("SW_RESTART_TASK_FAILED", "schtasks 返回 1")
    world.launch = failed
    with pytest.raises(sw_connect.SolidWorksConnectionError) as caught:
        sw_connect.connect_solidworks(wait_seconds=1)
    assert caught.value.code == "SW_RESTART_TASK_FAILED" and world.dispatched == []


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
    assert "不在 ROT" in warning and "solidworks_restart" in warning and "未找到 SLDWORKS.exe" in warning


def test_versioned_executable_missing_warning_names_the_year(world_for):
    world = world_for(World(App(revision="32.5.0"), exe=None))
    _, _, metadata = sw_connect.connect_solidworks(version=2024, wait_seconds=1, return_metadata=True)
    assert "未找到 SolidWorks 2024 的 SLDWORKS.exe" in metadata["warnings"][0]
    assert world.dispatched == ["SldWorks.Application.32"]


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


def test_second_call_after_launch_timeout_does_not_launch_again(world_for):
    """@brief 核心承诺：第一次 SW_LAUNCH_TIMEOUT 后进程已在，第二次只报 NOT_READY，不再启动。"""
    app = App()
    world = world_for(World(app, register_after=None), timeout="10")
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_LAUNCH_TIMEOUT"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert world.launched == [EXE] and world.processes == {app.pid: 2024}
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_INSTANCE_NOT_READY"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert world.launched == [EXE] and world.dispatched == []


def test_ready_timeout_after_executable_launch_keeps_the_process(world_for):
    """@brief 刚启动的实例进了 ROT 但没加载完：报 SW_START_TIMEOUT，不 ExitApp（稍后重试即可）。"""
    app = App()

    def not_ready():
        raise OSError("正在加载")
    app.RevisionNumber = not_ready
    world = world_for(World(app, register_after=0.0), timeout="0.3")
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_START_TIMEOUT"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert world.launched == [EXE] and app.exited is False


def test_ready_timeout_after_dispatch_fallback_still_closes_owned_instance(world_for):
    """@brief Dispatch 兜底拉起的实例没人连得上，就绪超时仍然退出（行为同 main）。"""
    app = App()
    app.RevisionNumber = lambda: (_ for _ in ()).throw(OSError("正在加载"))
    world = world_for(World(app, exe=None), timeout="0.3")
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_START_TIMEOUT"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert world.dispatched == [PROG_ID] and app.exited is True


def test_ready_wait_uses_only_the_remaining_launch_deadline(world_for, monkeypatch):
    """@brief 等 ROT 用掉 100 秒后，就绪等待只剩 20 秒，不重新计 120 秒。"""
    app = App()
    world = world_for(World(app, register_after=100.0), timeout="120")
    waits = []
    monkeypatch.setattr(sw_connect, "_wait_until_ready", lambda sw, seconds: waits.append(seconds))
    sw_connect.connect_solidworks(wait_seconds=1)
    assert waits and 19 <= waits[0] <= 21 and max(waits) <= 21


def test_cold_start_announces_launch_through_notifier(world_for, monkeypatch):
    world = world_for(World(App(), register_after=0.0), timeout="120")
    messages = []
    monkeypatch.setattr(sw_connect, "launch_notifier", messages.append)
    sw_connect.connect_solidworks(wait_seconds=1)
    assert len(messages) == 2 and "正在启动 SolidWorks" in messages[0] and "121" in messages[0] and messages[1] is None
    # 已有实例时不通知
    messages.clear()
    world.processes = {21920: 2024}
    world.launched_at = -1.0
    sw_connect._connection_state.application = None
    sw_connect.connect_solidworks(wait_seconds=1)
    assert messages == []


def test_version_is_wired_to_year_specific_executable_lookup(monkeypatch):
    seen = []
    monkeypatch.setattr(sw_connect, "_executable_for_year", lambda year: seen.append(year) or r"D:\SW2024\SLDWORKS.exe")
    monkeypatch.setattr(sw_connect, "win32com_client", SimpleNamespace(GetActiveObject=lambda n: None))
    assert sw_connect._launch_platform(2024).executable() == r"D:\SW2024\SLDWORKS.exe" and seen == [2024]
    monkeypatch.setattr(sw_restart, "_default_executable", lambda: "latest.exe")
    assert sw_connect._launch_platform(None).executable() == "latest.exe" and seen == [2024]


def test_task_mode_launches_through_scheduled_task(world_for, monkeypatch):
    """@brief 设了 SW_MCP_RESTART_TASK 时，connect 的启动也走 schtasks，不直接起 exe。"""
    app = App()
    world = world_for(World(app, register_after=0.0))
    ran = []
    monkeypatch.setenv("SW_MCP_RESTART_TASK", "sw-start")
    monkeypatch.setattr(sw_restart, "_launch_via_task", lambda name: ran.append(("task", name)))
    monkeypatch.setattr(sw_restart, "_launch_breakaway", lambda exe: ran.append(("exe", exe)))
    plat = world.platform()
    plat.launch = lambda exe: (sw_restart._default_launch(exe), world.launch(exe))
    monkeypatch.setattr(sw_connect, "_launch_platform", lambda version: plat)
    sw, _, _ = sw_connect.connect_solidworks(wait_seconds=1, return_metadata=True)
    assert ran == [("task", "sw-start")] and sw is app


def test_executable_for_year_reads_file_version_when_discovery_has_no_year(monkeypatch):
    items = [{"version": None, "executable": r"C:\SW\SLDWORKS.exe"}, {"version": "2026", "executable": "B.exe"}]
    monkeypatch.setattr("scripts.cad_installation.discover_installations", lambda product: items)
    assert sw_connect._executable_for_year(2024, read_year=lambda path: 2024) == r"C:\SW\SLDWORKS.exe"
    assert sw_connect._executable_for_year(2022, read_year=lambda path: 2024) is None
    assert sw_connect._executable_for_year(2026, read_year=lambda path: pytest.fail("年份已匹配不必读文件")) == "B.exe"


def test_busy_lock_during_cold_start_says_wait_not_kill(monkeypatch):
    """@brief 冷启动持锁时，别的调用拿不到锁，提示等待而不是结束进程。"""
    import json
    import threading
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server

    server._note_solidworks_launch("正在启动 SolidWorks，最长约 125 秒（加载中，请勿结束进程）")
    held, release = threading.Event(), threading.Event()

    def holder():
        with server._sw_lock:
            held.set()
            release.wait(5)
    thread = threading.Thread(target=holder)
    thread.start()
    held.wait(5)
    try:
        payload = json.loads(server._run_locked(lambda: {}, server.ResponseFormat.JSON, load_automation=False,
                                                timeout_seconds=0.05))
    finally:
        release.set()
        thread.join()
        server._lock_state["operation"] = None
    assert payload["holder"]["operation"].startswith("正在启动 SolidWorks")
    assert "不要结束进程" in payload["suggestion"] and "重启 SolidWorks" not in payload["suggestion"]


def test_launch_announcement_is_cleared_after_success_and_failure(world_for, monkeypatch):
    """@brief 冷启动结束（成功或失败）都通知 None，服务端据此恢复原来的 operation。"""
    messages = []
    monkeypatch.setattr(sw_connect, "launch_notifier", messages.append)
    world_for(World(App(), register_after=0.0))
    sw_connect.connect_solidworks(wait_seconds=1)
    assert len(messages) == 2 and "正在启动" in messages[0] and messages[1] is None
    messages.clear()
    sw_connect._connection_state.application = None
    world_for(World(App(), register_after=None), timeout="5")
    with pytest.raises(sw_connect.SolidWorksConnectionError, match="SW_LAUNCH_TIMEOUT"):
        sw_connect.connect_solidworks(wait_seconds=.01)
    assert len(messages) == 2 and messages[1] is None


def test_server_restores_previous_operation_after_cold_start():
    """@brief 冷启动结束后恢复调用前的 operation，之后被对话框卡住时 recover 不会还说“正在冷启动”。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server

    server._lock_state["operation"] = "solidworks_connect（可能正在自动重启 SolidWorks，最长约 3 分钟）"
    try:
        server._note_solidworks_launch("正在启动 SolidWorks，最长约 125 秒")
        assert server._lock_state["operation"].startswith("正在启动 SolidWorks")
        server._note_solidworks_launch(None)
        assert server._lock_state["operation"].startswith("solidworks_connect")
        server._note_solidworks_launch(None)  # 重复结束通知不改状态
        assert server._lock_state["operation"].startswith("solidworks_connect")
        server._lock_state["operation"] = None
        server._note_solidworks_launch("正在启动 SolidWorks，最长约 125 秒")
        server._note_solidworks_launch(None)
        assert server._lock_state["operation"] is None
    finally:
        server._lock_state["operation"] = None
        server._launch_announce.update(active=False, saved=None)
