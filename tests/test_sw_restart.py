"""solidworks_restart 与自动重启的离线测试：假进程、假 COM，不碰真实 SolidWorks。"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import sw_restart  # noqa: E402
from scripts.sw_restart import (  # noqa: E402
    AutoRestartLimiter, Platform, RestartError, auto_restart_enabled, connect_with_auto_restart,
    restart_solidworks,
)

EXE = r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe"


class FakeDoc:
    def __init__(self, title, dirty, path=""):
        self.title, self.dirty, self.path = title, dirty, path

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return self.path

    def GetSaveFlag(self):
        if self.dirty is None:
            raise RuntimeError("读不到")
        return self.dirty


class FakeSW:
    RevisionNumber = "34.0"

    def __init__(self, pid, docs=()):
        self.pid, self.docs = pid, list(docs)

    def GetDocuments(self):
        return self.docs

    def GetProcessID(self):
        return self.pid


class FakeWorld:
    """一个可前进的假时钟加假进程表；register_after 秒后新实例注册进 ROT。"""

    def __init__(self, pids=(100,), com_docs=None, register_after=10.0, exe=EXE, kill_works=True,
                 log_file=None):
        self.now = 0.0
        self.pids = list(pids)
        self.com_docs = com_docs          # None 表示 COM 不可达
        self.register_after = register_after
        self.exe = exe
        self.kill_works = kill_works
        self.launched_at = None
        self.killed, self.launched, self.events = [], [], []
        self.new_pid = 200
        self.ages = {}
        self.sessions = {}      # pid -> 是否与服务同会话；默认同会话
        self.windows = {}       # pid -> "hung"/"responsive"/"none"；默认 hung
        self.log_file = log_file
        self.launch_error = None
        self.cpu_rate = {}      # pid -> 每个假时钟秒增加的 CPU 秒数；默认 0（不占 CPU）

    def get_active_object(self, prog_id):
        assert prog_id == "SldWorks.Application"
        if self.launched_at is not None:
            if self.now - self.launched_at >= self.register_after:
                return FakeSW(self.new_pid)
            raise OSError("MK_E_UNAVAILABLE")
        if self.com_docs is None:
            raise OSError("MK_E_UNAVAILABLE")
        return FakeSW(self.pids[0], self.com_docs)

    def kill(self, pid):
        self.events.append(("kill", pid))
        self.killed.append(pid)
        if self.kill_works and pid in self.pids:
            self.pids.remove(pid)

    def launch(self, exe):
        if self.launch_error:
            raise self.launch_error
        self.events.append(("launch", exe))
        self.launched.append(exe)
        self.launched_at = self.now
        self.pids.append(self.new_pid)

    def sleep(self, seconds):
        self.now += seconds

    def platform(self):
        return Platform(
            list_pids=lambda: list(self.pids), kill=self.kill, launch=self.launch,
            executable=lambda: self.exe, get_active_object=self.get_active_object,
            memory_mb=lambda pid: 1234.5, process_age=lambda pid: self.ages.get(pid),
            cpu_seconds=lambda pid: self.cpu_rate.get(pid, 0.0) * self.now + 50.0,
            same_session=lambda pid: self.sessions.get(pid, True),
            window_state=lambda pid: self.windows.get(pid, "hung"),
            log_file=lambda: self.log_file,
            clock=lambda: self.now, sleep=self.sleep,
        )


# ---------------------------------------------------------------- 手动重启

def test_requires_confirm_and_touches_nothing():
    world = FakeWorld(com_docs=[FakeDoc("a", True)])
    result = restart_solidworks(platform=world.platform())
    assert result["status"] == "blocked"
    assert result["error_code"] == "SW_RESTART_CONFIRM_REQUIRED"
    assert result["restarted"] is False
    assert world.killed == [] and world.launched == []


def test_refuses_dirty_documents_without_force_and_lists_them():
    world = FakeWorld(com_docs=[FakeDoc("clean", False), FakeDoc("dirty.SLDPRT", True, r"D:\x\dirty.SLDPRT")])
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["status"] == "blocked"
    assert result["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS"
    assert [d["title"] for d in result["dirty_documents"]] == ["dirty.SLDPRT"]
    assert result["dirty_documents"][0]["path"] == r"D:\x\dirty.SLDPRT"
    assert world.killed == [] and world.launched == []


def test_unreadable_dirty_state_is_treated_as_dirty():
    world = FakeWorld(com_docs=[FakeDoc("mystery", None)])
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS"
    assert [d["title"] for d in result["unknown_documents"]] == ["mystery"]
    assert world.killed == []


def test_force_restarts_despite_dirty_and_logs_dirty_list(caplog):
    world = FakeWorld(com_docs=[FakeDoc("dirty.SLDPRT", True)])
    with caplog.at_level(logging.INFO, logger="sw_mcp.restart"):
        result = restart_solidworks(confirm=True, force=True, platform=world.platform())
    assert result["status"] == "ok"
    assert "dirty.SLDPRT" in caplog.text and "未存盘 1 个" in caplog.text
    assert any("dirty.SLDPRT" in line for line in result["log"])


def test_clean_documents_restart_returns_pid_memory_and_elapsed():
    world = FakeWorld(com_docs=[FakeDoc("clean", False)], register_after=10.0)
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["status"] == "ok" and result["restarted"] is True
    assert result["auto_restarted"] is False
    assert result["killed_pids"] == [100]
    assert result["new_pid"] == 200
    assert result["memory_mb"] == 1234.5
    assert 10.0 <= result["elapsed_seconds"] < 20.0
    # 先杀后启，且启动命令用的是发现到的 exe 原始路径（引号由启动函数负责）
    assert world.events == [("kill", 100), ("launch", EXE)]


def test_unreachable_com_restarts_and_logs_unreadable():
    world = FakeWorld(com_docs=None)
    result = restart_solidworks(confirm=True, force=True, platform=world.platform())
    assert result["status"] == "ok"
    assert result["documents_before"]["readable"] is False
    assert any("读不到" in line for line in result["log"])


def test_no_process_just_starts():
    world = FakeWorld(pids=())
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["status"] == "ok" and result["killed_pids"] == []
    assert world.launched == [EXE]


def test_start_timeout_reports_error_without_killing_again():
    world = FakeWorld(com_docs=None, register_after=10_000.0)
    result = restart_solidworks(confirm=True, force=True, timeout_seconds=30, platform=world.platform())
    assert result["status"] == "error"
    assert result["error_code"] == "SW_RESTART_TIMEOUT"
    assert result["still_starting"] is True
    assert result["next_action"] == "solidworks_health_check"
    assert "勿重复重启" in result["message"]
    assert result["timeout_seconds"] == 30
    assert result["new_pids"] == [200]
    assert world.killed == [100] and len(world.launched) == 1
    assert any("SW_RESTART_TIMEOUT" in line for line in result["log"])


def test_timeout_env_is_used_and_defaults_to_120():
    assert sw_restart._timeout_seconds(None, {}) == 120.0
    assert sw_restart._timeout_seconds(None, {"SW_MCP_RESTART_TIMEOUT": "45"}) == 45.0
    assert sw_restart._timeout_seconds(None, {"SW_MCP_RESTART_TIMEOUT": "bad"}) == 120.0
    assert sw_restart._timeout_seconds(7, {"SW_MCP_RESTART_TIMEOUT": "45"}) == 7.0
    world = FakeWorld(com_docs=None, register_after=100.0)
    ok = restart_solidworks(confirm=True, force=True, platform=world.platform(), environ={})
    assert ok["status"] == "ok"  # 100 秒内注册，默认 120 秒足够
    world = FakeWorld(com_docs=None, register_after=100.0)
    late = restart_solidworks(confirm=True, force=True, platform=world.platform(), environ={"SW_MCP_RESTART_TIMEOUT": "20"})
    assert late["error_code"] == "SW_RESTART_TIMEOUT"


def test_missing_executable_aborts_before_killing():
    world = FakeWorld(com_docs=None, exe=None)
    result = restart_solidworks(confirm=True, force=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_EXE_NOT_FOUND"
    assert world.killed == [] and world.launched == []


def test_kill_that_does_not_take_effect_does_not_launch():
    world = FakeWorld(com_docs=None, kill_works=False)
    result = restart_solidworks(confirm=True, force=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_KILL_FAILED"
    assert world.launched == []


def test_unenumerable_processes_abort():
    plat = FakeWorld().platform()
    plat.list_pids = lambda: None
    assert restart_solidworks(confirm=True, platform=plat)["error_code"] == "SW_PROCESS_STATE_UNAVAILABLE"


# ---------------------------------------------------------------- 自动重启

class NotReady(RuntimeError):
    code = "SW_INSTANCE_NOT_READY"


def make_connect(world, calls):
    """未重启前抛 SW_INSTANCE_NOT_READY；重启（启动过）之后成功。"""
    def connect():
        calls.append(1)
        if world.launched_at is None:
            raise NotReady("[SW_INSTANCE_NOT_READY] attach: 已有实例尚不可连接")
        return ("sw", "model")
    return connect


def auto(world, limiter=None, environ=None, calls=None):
    return connect_with_auto_restart(
        make_connect(world, [] if calls is None else calls), platform=world.platform(),
        limiter=limiter or AutoRestartLimiter(clock=lambda: world.now), environ={} if environ is None else environ)


def test_auto_restart_kills_hung_window_and_logs(caplog):
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    calls = []
    with caplog.at_level(logging.INFO, logger="sw_mcp.restart"):
        result, info = auto(world, calls=calls)
    assert result == ("sw", "model") and len(calls) == 2
    assert info["status"] == "ok" and info["auto_restarted"] is True
    assert "已自动重启" in info["message"] and "IsHungAppWindow" in info["message"]
    assert world.killed == [100]
    assert "自动" in caplog.text and "读不到" in caplog.text
    assert world.now >= sw_restart.AUTO_PROBE_SECONDS  # 探测窗口不沿用调用方的短等待


def test_auto_restart_kills_old_process_with_no_main_window():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    world.windows = {100: "none"}
    _, info = auto(world)
    assert info["status"] == "ok" and "没有主窗口" in info["message"]


def test_responsive_window_is_not_killed_and_reason_is_reported():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    world.windows = {100: "responsive"}
    with pytest.raises(RestartError) as caught:
        auto(world)
    assert caught.value.code == "SW_INSTANCE_NOT_READY"
    assert "主窗口能响应" in str(caught.value) and "权限级别" in str(caught.value)
    assert world.killed == [] and world.launched == []


def test_young_process_without_window_is_not_killed():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 40.0}
    world.windows = {100: "none"}
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    with pytest.raises(RestartError) as caught:
        auto(world, limiter=limiter)
    assert caught.value.code == "SW_INSTANCE_NOT_READY" and "仅 40 秒" in str(caught.value)
    assert world.killed == []
    assert limiter.acquire() is None  # 没占频率额度


def test_busy_cpu_means_working_not_stuck():
    # 窗口冻结（hung）但 CPU 在涨：正在重建，不杀
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    world.cpu_rate = {100: 0.8}
    with pytest.raises(RestartError) as caught:
        auto(world)
    assert caught.value.code == "SW_INSTANCE_NOT_READY"
    assert "仍在干活" in str(caught.value)
    assert world.killed == [] and world.launched == []


def test_unreadable_cpu_time_is_not_evidence():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    plat = world.platform()
    plat.cpu_seconds = lambda pid: None
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(make_connect(world, []), platform=plat,
                                  limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert "CPU 时间读不到" in str(caught.value)
    assert world.killed == []


def test_hung_window_of_young_process_is_not_killed():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 40.0}   # 刚启动，还在加载插件
    with pytest.raises(RestartError) as caught:
        auto(world)
    assert "可能仍在加载" in str(caught.value)
    assert world.killed == []


def test_blocked_recheck_refunds_the_rate_limit_slot():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    plat = world.platform()
    reachable = {"on": False}
    real = plat.get_active_object

    def flaky(prog_id):
        # 探测期不可达，复核快照时变得可达
        if reachable["on"]:
            return FakeSW(100, [FakeDoc("dirty", True)])
        return real(prog_id)
    plat.get_active_object = flaky
    real_window = plat.window_state

    def window(pid):
        # 探测的最后一轮采样之后 COM 才变得可达，于是走到 restart 内部的复核
        reachable["on"] = world.now >= sw_restart.AUTO_PROBE_SECONDS
        return real_window(pid)
    plat.window_state = window
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(make_connect(world, []), platform=plat, limiter=limiter, environ={})
    assert caught.value.code == "SW_INSTANCE_NOT_READY"
    assert "复核时 COM 可达" in str(caught.value)  # 确认走的是 restart 内部复核而不是探测期
    assert world.killed == []
    assert limiter.acquire() is None  # 额度已退还


def test_unknown_window_state_is_not_evidence():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    world.windows = {100: None}
    with pytest.raises(RestartError):
        auto(world)
    assert world.killed == []


def test_intermittent_hang_is_not_persistent_evidence():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    plat = world.platform()
    seq = iter(["hung", "responsive"] * 50)
    plat.window_state = lambda pid: next(seq)
    with pytest.raises(RestartError):
        connect_with_auto_restart(make_connect(world, []), platform=plat,
                                  limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert world.killed == []


def test_other_session_process_is_never_touched():
    world = FakeWorld(pids=(100, 101), com_docs=None)
    world.ages = {100: 3600.0, 101: 3600.0}
    world.sessions = {100: True, 101: False}
    _, info = auto(world)
    assert world.killed == [100]            # 另一会话的 101 不碰
    assert info["killed_pids"] == [100]


def test_only_other_session_processes_means_no_restart():
    world = FakeWorld(pids=(101,), com_docs=None)
    world.ages = {101: 3600.0}
    world.sessions = {101: False}
    with pytest.raises(RestartError) as caught:
        auto(world)
    assert "不在本服务所在会话" in str(caught.value)
    assert world.killed == []


def test_session_unknown_is_treated_as_foreign():
    world = FakeWorld(com_docs=None)
    world.sessions = {100: None}
    with pytest.raises(RestartError):
        auto(world)
    assert world.killed == []


def test_com_reachable_during_probe_is_error_not_kill():
    world = FakeWorld(com_docs=[FakeDoc("dirty", True)])
    world.ages = {100: 3600.0}
    with pytest.raises(RestartError) as caught:
        auto(world)
    assert caught.value.code == "SW_INSTANCE_NOT_READY" and "COM 已可达" in str(caught.value)
    assert world.killed == []


def test_restart_itself_refuses_auto_when_com_reachable():
    # 复核竞态：探测之后 COM 变得可达，restart 内部再拦一次
    world = FakeWorld(com_docs=[FakeDoc("dirty", True)])
    result = restart_solidworks(confirm=True, force=True, auto=True, platform=world.platform())
    assert result["status"] == "blocked" and result["error_code"] == "SW_INSTANCE_NOT_READY"
    assert world.killed == []


@pytest.mark.parametrize("value", ["0", "false", "OFF", "no"])
def test_auto_restart_switch_off_reraises_original(value):
    world = FakeWorld(com_docs=None)
    with pytest.raises(NotReady):
        auto(world, environ={"SW_MCP_AUTO_RESTART": value})
    assert world.killed == [] and world.launched == []


def test_switch_defaults_on_and_other_errors_pass_through():
    assert auto_restart_enabled({}) and auto_restart_enabled({"SW_MCP_AUTO_RESTART": "1"})
    assert not auto_restart_enabled({"SW_MCP_AUTO_RESTART": "0"})
    world = FakeWorld()

    class Other(RuntimeError):
        code = "SW_LAUNCH_FAILED"

    def connect():
        raise Other("别的错误")
    with pytest.raises(Other):
        connect_with_auto_restart(connect, platform=world.platform(), environ={})
    assert world.killed == []


def test_auto_restart_rate_limited_to_once_per_window():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0, 200: 3600.0}
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    auto(world, limiter=limiter)
    world.launched_at = None   # 10 分钟内实例又卡死
    world.com_docs = None
    world.now += 300
    with pytest.raises(RestartError) as caught:
        auto(world, limiter=limiter)
    assert caught.value.code == "SW_RESTART_RATE_LIMITED"
    assert world.killed == [100]
    world.now += 400           # 窗口过后可以再来一次
    world.launched_at = None
    world.pids = [300]
    world.ages = {300: 3600.0}
    _, info = auto(world, limiter=limiter)
    assert info["status"] == "ok"


def test_failed_auto_restart_still_counts_against_limit():
    world = FakeWorld(com_docs=None, register_after=10_000.0)
    world.ages = {100: 3600.0, 200: 3600.0}
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    env = {"SW_MCP_RESTART_TIMEOUT": "20"}
    with pytest.raises(RestartError) as first:
        auto(world, limiter=limiter, environ=env)
    assert first.value.code == "SW_RESTART_TIMEOUT"
    world.launched_at = None
    with pytest.raises(RestartError) as second:
        auto(world, limiter=limiter, environ=env)
    assert second.value.code == "SW_RESTART_RATE_LIMITED"


def test_post_restart_connect_failure_is_reported_with_restart_info():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}

    def connect():
        raise NotReady("仍然不可达")
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(connect, platform=world.platform(),
                                  limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert caught.value.code == "SW_RESTART_CONNECT_FAILED"
    assert caught.value.details["auto_restart"]["status"] == "ok"


# ---------------------------------------------------------------- MCP 注册与分级

def _server():
    sys.path.insert(0, str(ROOT / "mcp-server"))
    import server
    return server


def test_restart_tool_registered_and_classified_destructive():
    server = _server()
    from policy import Effect, classify, requires_approval

    assert "solidworks_restart" in server.mcp._tool_manager._tools
    effect, note = classify("solidworks_restart", {"params": {"confirm": True}})
    assert effect is Effect.DESTRUCTIVE and requires_approval(effect) and "未存盘" in note


def test_restart_tool_without_confirm_returns_blocked_json():
    server = _server()
    payload = json.loads(server.solidworks_restart(server.SolidWorksRestartInput()))
    assert payload["status"] == "blocked"
    assert payload["error_code"] == "SW_RESTART_CONFIRM_REQUIRED"


def test_restart_input_rejects_unknown_fields_and_bad_timeout():
    server = _server()
    with pytest.raises(ValueError):
        server.SolidWorksRestartInput(unknown=True)
    with pytest.raises(ValueError):
        server.SolidWorksRestartInput(start_timeout_seconds=0)


def test_server_connect_wrapper_restarts_and_reports(monkeypatch):
    server = _server()
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    monkeypatch.setattr(server, "connect_solidworks", make_connect(world, []), raising=False)
    monkeypatch.setattr(server, "_restart_platform", world.platform)
    monkeypatch.setattr(sw_restart, "_limiter", AutoRestartLimiter())  # 模块级额度每个用例独立
    monkeypatch.delenv("SW_MCP_AUTO_RESTART", raising=False)
    result, info = server._connect_with_auto_restart()
    assert result == ("sw", "model") and info["auto_restarted"] is True


def test_health_check_reports_auto_restart_as_warning(monkeypatch):
    server = _server()
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}

    class Sw:
        def GetProcessID(self):
            return 200

        def RevisionNumber(self):
            return "34.1.1"

    def connect():
        if world.launched_at is None:
            raise NotReady("x")
        return (Sw(), None)

    monkeypatch.setattr(server, "connect_solidworks", lambda **kw: connect(), raising=False)
    monkeypatch.setattr(server, "_restart_platform", world.platform)
    monkeypatch.setattr(sw_restart, "_limiter", AutoRestartLimiter())  # 模块级额度每个用例独立
    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "missing_com_dependencies", lambda: [])
    monkeypatch.setattr(server, "solidworks_installed", lambda: True)
    monkeypatch.setattr(server, "get_com_member",
                        lambda obj, name, *a, **k: getattr(obj, name)(), raising=False)
    monkeypatch.setattr(server, "count_top_level_documents", lambda sw: 0, raising=False)
    monkeypatch.setattr(server, "document_budget", lambda: 8, raising=False)
    monkeypatch.delenv("SW_MCP_AUTO_RESTART", raising=False)
    payload = json.loads(server.solidworks_health_check(
        server.SolidWorksHealthCheckInput(start_solidworks=True, check_motion_type_library=False)))
    assert payload["status"] == "warning", payload
    assert payload["checks"]["auto_restart"]["auto_restarted"] is True
    assert any("已自动重启" in issue for issue in payload["issues"])


def test_forget_restarted_instance_clears_thread_cache(monkeypatch):
    server = _server()
    import types
    state = types.SimpleNamespace(application="stale")
    fake = types.SimpleNamespace(_connection_state=state)
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", fake)
    monkeypatch.setattr(server, "clear_sketch_selection_cache", lambda *a: None, raising=False)
    server._forget_restarted_instance()
    assert state.application is None


def test_restart_heartbeats_during_cold_start():
    world = FakeWorld(register_after=8)
    events = []
    result = restart_solidworks(confirm=True, force=True, platform=world.platform(),
                                on_progress=lambda done, total, msg: events.append((world.now, msg)))
    assert result["status"] == "ok"
    assert [t for t, msg in events if "ROT" in msg] == [0, 2, 4, 6, 8]
    for stage in ("探活", "停止", "正在启动"):
        assert any(stage in msg for _, msg in events)


def test_restart_cancel_during_rot_leaves_new_process_running():
    world = FakeWorld(register_after=90)
    result = restart_solidworks(confirm=True, force=True, platform=world.platform(),
                                is_cancelled=lambda: world.now >= 4)
    assert result["error_code"] == "SW_RESTART_CANCELLED"
    assert world.now == 4 and world.killed == [100] and world.pids == [200]


def test_restart_cancel_during_shutdown_skips_launch():
    world = FakeWorld(kill_works=False)
    result = restart_solidworks(confirm=True, force=True, platform=world.platform(),
                                is_cancelled=lambda: world.now >= 1)
    assert result["error_code"] == "SW_RESTART_CANCELLED"
    assert world.now == 1 and not world.launched


def test_restart_detects_exit_after_delayed_process_appearance():
    world = FakeWorld(pids=(), register_after=90)
    plat = world.platform()
    plat.list_pids = lambda: [200] if world.now == 2 else []
    result = restart_solidworks(confirm=True, platform=plat)
    assert result["error_code"] == "SW_RESTART_PROCESS_EXITED"
    assert 4 < world.now < 5


def test_restart_retries_busy_rot_instance(monkeypatch):
    world = FakeWorld(pids=(), register_after=0)
    calls = []

    def revision(self):
        calls.append(world.now)
        if len(calls) == 1:
            raise OSError("RPC_E_CALL_REJECTED")
        return "34.0"

    monkeypatch.setattr(FakeSW, "RevisionNumber", revision)
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["status"] == "ok" and calls == [0, 2]


@pytest.mark.parametrize("foreign", [True, False])
def test_restart_tolerates_foreign_pid_or_single_empty_snapshot(foreign):
    world = FakeWorld(pids=(), register_after=4)
    world.sessions[999] = False
    plat = world.platform()

    def snapshot():
        if world.launched_at is None:
            return []
        if world.now == 0:
            return [999] if foreign else [200]
        if world.now == 2 or (foreign and world.now < 4):
            return []
        return [200]

    plat.list_pids = snapshot
    result = restart_solidworks(confirm=True, platform=plat)
    assert result["status"] == "ok" and result["new_pid"] == 200


def test_restart_reserves_final_retry_before_deadline():
    world = FakeWorld(pids=(), register_after=9)
    result = restart_solidworks(confirm=True, timeout_seconds=10, platform=world.platform())
    assert result["status"] == "ok" and 9 <= world.now < 10


def test_restart_keeps_slow_probe_across_heartbeats(monkeypatch):
    world = FakeWorld(pids=(), register_after=0)
    calls, beats = [], []

    def revision(self):
        calls.append(self.pid)
        time.sleep(2.2)
        return "34.0"

    monkeypatch.setattr(FakeSW, "RevisionNumber", revision)
    result = restart_solidworks(confirm=True, platform=world.platform(), timeout_seconds=7,
                                on_progress=lambda done, total, msg: beats.append(msg))
    assert result["status"] == "ok" and calls == [200]
    assert sum("ROT" in msg for msg in beats) >= 2


def test_restart_keeps_confirmed_pid_when_session_lookup_fails():
    world = FakeWorld(pids=(), register_after=4)
    plat = world.platform()
    plat.same_session = lambda pid: True if world.now == 0 else None
    result = restart_solidworks(confirm=True, platform=plat)
    assert result["status"] == "ok" and result["new_pid"] == 200
    assert world.now == 4
