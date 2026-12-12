"""solidworks_restart 与自动重启的离线测试：假进程、假 COM，不碰真实 SolidWorks。"""
from __future__ import annotations

import json
import logging
import sys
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
    def __init__(self, pid, docs=()):
        self.pid, self.docs = pid, list(docs)

    def GetDocuments(self):
        return self.docs

    def GetProcessID(self):
        return self.pid


class FakeWorld:
    """一个可前进的假时钟加假进程表；register_after 秒后新实例注册进 ROT。"""

    def __init__(self, pids=(100,), com_docs=None, register_after=10.0, exe=EXE, kill_works=True):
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
    result = restart_solidworks(confirm=True, platform=world.platform())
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
    result = restart_solidworks(confirm=True, timeout_seconds=30, platform=world.platform())
    assert result["status"] == "error"
    assert result["error_code"] == "SW_RESTART_TIMEOUT"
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
    ok = restart_solidworks(confirm=True, platform=world.platform(), environ={})
    assert ok["status"] == "ok"  # 100 秒内注册，默认 120 秒足够
    world = FakeWorld(com_docs=None, register_after=100.0)
    late = restart_solidworks(confirm=True, platform=world.platform(), environ={"SW_MCP_RESTART_TIMEOUT": "20"})
    assert late["error_code"] == "SW_RESTART_TIMEOUT"


def test_missing_executable_aborts_before_killing():
    world = FakeWorld(com_docs=None, exe=None)
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_EXE_NOT_FOUND"
    assert world.killed == [] and world.launched == []


def test_kill_that_does_not_take_effect_does_not_launch():
    world = FakeWorld(com_docs=None, kill_works=False)
    result = restart_solidworks(confirm=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_KILL_FAILED"
    assert world.launched == []


def test_unenumerable_processes_abort():
    plat = FakeWorld().platform()
    plat.list_pids = lambda: None
    assert restart_solidworks(confirm=True, platform=plat)["error_code"] == "SW_PROCESS_STATE_UNAVAILABLE"


def test_default_launch_quotes_path_and_rejects_embedded_quote(monkeypatch):
    seen = {}
    monkeypatch.setattr(sw_restart.subprocess, "Popen", lambda cmd, **kwargs: seen.update(cmd=cmd, kwargs=kwargs))
    sw_restart._default_launch(EXE)
    assert seen["cmd"] == f'cmd.exe /c start "" "{EXE}"'
    with pytest.raises(RestartError):
        sw_restart._default_launch('C:\\bad"path\\SLDWORKS.exe')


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


def test_auto_restart_triggers_on_instance_not_ready(caplog):
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    calls = []
    with caplog.at_level(logging.INFO, logger="sw_mcp.restart"):
        result, info = connect_with_auto_restart(make_connect(world, calls), platform=world.platform(),
                                                 limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert result == ("sw", "model") and len(calls) == 2
    assert info["status"] == "ok" and info["auto_restarted"] is True
    assert "已自动重启" in info["message"] and "SW_INSTANCE_NOT_READY" in info["message"]
    assert world.killed == [100]
    assert "自动" in caplog.text and "读不到" in caplog.text


def test_auto_restart_forces_even_when_com_readable_with_dirty_docs():
    world = FakeWorld(com_docs=[FakeDoc("dirty", True)])
    world.ages = {100: 3600.0}
    _, info = connect_with_auto_restart(make_connect(world, []), platform=world.platform(),
                                        limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert info["status"] == "ok"
    assert any("dirty" in line for line in info["log"])  # 能读到就一并写进日志


@pytest.mark.parametrize("value", ["0", "false", "OFF", "no"])
def test_auto_restart_switch_off_reraises_original(value):
    world = FakeWorld(com_docs=None)
    with pytest.raises(NotReady):
        connect_with_auto_restart(make_connect(world, []), platform=world.platform(),
                                  environ={"SW_MCP_AUTO_RESTART": value})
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
    connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ={})
    # 10 分钟内第二次：实例又不可达
    world.launched_at = None
    world.com_docs = None
    world.now += 300
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ={})
    assert caught.value.code == "SW_RESTART_RATE_LIMITED"
    assert world.killed == [100]  # 第二次没有再杀
    # 窗口过后可以再来一次
    world.now += 400
    world.launched_at = None
    world.pids = [300]
    world.ages = {300: 3600.0}
    _, info = connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ={})
    assert info["status"] == "ok"


def test_failed_auto_restart_still_counts_against_limit():
    world = FakeWorld(com_docs=None, register_after=10_000.0)
    world.ages = {100: 3600.0}
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    env = {"SW_MCP_RESTART_TIMEOUT": "20"}
    with pytest.raises(RestartError) as first:
        connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ=env)
    assert first.value.code == "SW_RESTART_TIMEOUT"
    world.launched_at = None  # 新实例仍不可达，connect 再次报 NOT_READY
    world.ages[200] = 3600.0
    with pytest.raises(RestartError) as second:
        connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ=env)
    assert second.value.code == "SW_RESTART_RATE_LIMITED"


def test_young_process_is_not_auto_killed_and_does_not_use_quota():
    world = FakeWorld(com_docs=None)
    world.ages = {100: 20.0}
    limiter = AutoRestartLimiter(clock=lambda: world.now)
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(make_connect(world, []), platform=world.platform(), limiter=limiter, environ={})
    assert caught.value.code == "SW_INSTANCE_NOT_READY"
    assert world.killed == []
    assert limiter.acquire() is None  # 额度没被占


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
