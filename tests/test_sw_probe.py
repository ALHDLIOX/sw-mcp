"""连接前探活（issue #56）的离线测试：假 COM 用 Event 模拟“调用卡住”，不碰真实 SolidWorks。"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import sw_probe, sw_restart  # noqa: E402
from scripts.sw_probe import ComProbe, probe_timeout_seconds  # noqa: E402
from scripts.sw_restart import (  # noqa: E402
    AutoRestartLimiter, HangTracker, RestartError, connect_with_auto_restart, hung_restart_seconds,
)

from test_sw_restart import FakeDoc, FakeSW, FakeWorld  # noqa: E402

PROG = "SldWorks.Application"


class HungSW:
    """RevisionNumber / GetDocuments 在 release 置位前一直阻塞，模拟被挂起的 STA。"""

    def __init__(self, release: threading.Event, pid=100):
        self.release, self.pid = release, pid
        self.calls = []

    @property
    def RevisionNumber(self):
        self.calls.append("RevisionNumber")
        self.release.wait()
        return "32.5.0"

    def GetDocuments(self):
        self.release.wait()
        return []

    def GetProcessID(self):
        self.release.wait()
        return self.pid


class OkSW:
    RevisionNumber = "32.5.0"


@pytest.fixture
def release():
    event = threading.Event()
    yield event
    event.set()  # 收尾时放开卡住的线程


def probe_threads():
    return [t for t in threading.enumerate() if t.name == "sw-com-probe" and t.is_alive()]


@pytest.fixture
def thread_baseline():
    """其它用例留下的空闲探活线程（各自的 ComProbe 实例）不算，只数本用例新增的。"""
    before = len(probe_threads())
    return lambda: len(probe_threads()) - before


# ---------------------------------------------------------------- ComProbe

def test_healthy_instance_returns_ok_quickly():
    probe = ComProbe()
    started = time.monotonic()
    results = [probe.run(PROG, None, 1.0, get_active_object=lambda p: OkSW()) for _ in range(20)]
    assert all(r.status == "ok" and r.value == "32.5.0" for r in results)
    assert (time.monotonic() - started) / 20 < 0.05  # 平时每次探活远低于几十毫秒


def test_callable_revision_member_is_supported():
    class MethodSW:
        def RevisionNumber(self):
            return "32.5.0"
    assert ComProbe().run(PROG, None, 1.0, get_active_object=lambda p: MethodSW()).value == "32.5.0"


def test_unreachable_instance_is_error_not_timeout():
    def missing(prog_id):
        raise OSError("MK_E_UNAVAILABLE")
    result = ComProbe().run(PROG, None, 1.0, get_active_object=missing)
    assert result.status == "error" and "MK_E_UNAVAILABLE" in result.error


def test_hung_call_times_out_without_blocking_caller(release):
    probe = ComProbe()
    started = time.monotonic()
    result = probe.run(PROG, None, 0.2, get_active_object=lambda p: HungSW(release))
    assert result.status == "timeout"
    assert 0.15 <= time.monotonic() - started < 1.5


def test_second_call_fails_fast_while_first_probe_is_stuck(release, thread_baseline):
    probe = ComProbe(grace_seconds=0.05)
    getter = lambda p: HungSW(release)  # noqa: E731
    assert probe.run(PROG, None, 0.1, get_active_object=getter).status == "timeout"
    time.sleep(0.15)  # 卡住的那次已经超过 timeout
    started = time.monotonic()
    again = probe.run(PROG, None, 0.1, get_active_object=getter)
    assert again.status == "timeout" and again.stuck_seconds >= 0.1
    assert time.monotonic() - started < 0.5       # 只多等一小段宽限，不再等一个完整超时（放宽以免慢 runner 偶发失败）
    assert thread_baseline() == 1                  # 没有为第二次调用另起线程


def test_stuck_call_returning_within_grace_is_reprobed_not_reported_as_hung(release):
    """recover 关掉弹框后：卡住的那次几毫秒内返回，新调用要真探一次并报 ok，而不是沿用上次的无响应。"""
    probe = ComProbe(grace_seconds=2.0)
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: HungSW(release)).status == "timeout"
    time.sleep(0.1)  # 已卡满超时
    threading.Timer(0.1, release.set).start()   # 弹框被关掉：卡住的调用在宽限内返回
    started = time.monotonic()
    fresh = probe.run(PROG, None, 0.5, get_active_object=lambda p: OkSW())
    assert fresh.status == "ok" and fresh.value == "32.5.0"   # 重新真探了一次
    assert time.monotonic() - started < 1.5


def test_stuck_call_still_stuck_after_grace_fails_fast(release):
    probe = ComProbe(grace_seconds=0.1)
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: HungSW(release)).status == "timeout"
    time.sleep(0.1)
    started = time.monotonic()
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: OkSW()).status == "timeout"
    assert time.monotonic() - started < 0.5


def test_probe_recovers_after_stuck_call_returns(release):
    probe = ComProbe()
    assert probe.run(PROG, None, 0.1, get_active_object=lambda p: HungSW(release)).status == "timeout"
    release.set()
    time.sleep(0.1)
    result = probe.run(PROG, None, 1.0, get_active_object=lambda p: OkSW())
    assert result.status == "ok"


def test_call_waits_for_stuck_probe_that_is_about_to_return(release, thread_baseline):
    probe = ComProbe()
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: HungSW(release)).status == "timeout"
    # 新调用的窗口还没到：卡住的那次在窗口内返回，就接着用同一线程跑这一次
    threading.Timer(0.1, release.set).start()
    result = probe.run(PROG, None, 5.0, get_active_object=lambda p: OkSW())
    assert result.status == "ok"
    assert thread_baseline() == 1


def test_many_timeouts_never_leak_threads(release, thread_baseline):
    probe = ComProbe()
    for _ in range(30):
        probe.run(PROG, None, 0.01, get_active_object=lambda p: HungSW(release))
    assert thread_baseline() == 1


def test_abandon_swaps_in_a_new_thread_and_old_one_exits(release, thread_baseline):
    probe = ComProbe()
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: HungSW(release)).status == "timeout"
    assert probe.abandon() is True
    assert probe.run(PROG, None, 1.0, get_active_object=lambda p: OkSW()).status == "ok"  # 新线程服务
    assert thread_baseline() == 2                   # 旧线程仍卡在调用里
    release.set()
    deadline = time.monotonic() + 2
    while thread_baseline() > 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert thread_baseline() == 1                   # 旧线程返回后退出，没有泄漏


def test_abandon_without_inflight_request_is_noop():
    probe = ComProbe()
    probe.run(PROG, None, 1.0, get_active_object=lambda p: OkSW())
    assert probe.abandon() is False


def test_probe_thread_does_its_own_coinitialize():
    seen = []
    probe = ComProbe(co_initialize=lambda: seen.append(threading.current_thread().name))
    assert probe.run(PROG, None, 1.0, get_active_object=lambda p: OkSW()).status == "ok"
    assert seen == ["sw-com-probe"]


def test_com_access_happens_only_on_probe_thread():
    names = []

    def getter(prog_id):
        names.append(threading.current_thread().name)
        return OkSW()
    ComProbe().run(PROG, None, 1.0, get_active_object=getter)
    assert names == ["sw-com-probe"]


@pytest.mark.parametrize("raw,expected", [(None, 12.0), ("", 12.0), ("30", 30.0), ("0", 0.0), ("-1", 0.0), ("abc", 12.0)])
def test_timeout_env(raw, expected):
    environ = {} if raw is None else {"SW_MCP_PROBE_TIMEOUT": raw}
    assert probe_timeout_seconds(environ) == expected


def test_zero_timeout_disables_probe():
    assert ComProbe().run(PROG, None, 0, get_active_object=lambda p: pytest.fail("不应取实例")).status == "disabled"


# ---------------------------------------------------------------- sw_connect 接线

@pytest.fixture
def connect_module(sw_connect, monkeypatch):
    """conftest 的 sw_connect（替身 preflight）；探活器换成独立实例，免得用例互相影响。"""
    module = sys.modules[sw_connect.probe_instance.__module__]
    monkeypatch.setattr(module, "_shared", ComProbe(grace_seconds=0))
    monkeypatch.setenv("SW_MCP_PROBE_TIMEOUT", "0.2")
    return sw_connect


def test_connect_raises_not_responding_and_never_touches_com_on_caller_thread(connect_module, release, monkeypatch):
    names = []

    class Win32:
        @staticmethod
        def GetActiveObject(prog_id):
            names.append(threading.current_thread().name)
            return HungSW(release)

    monkeypatch.setattr(connect_module, "win32com_client", Win32)
    monkeypatch.setattr(connect_module, "ensure_solidworks_installed", lambda: None)
    started = time.monotonic()
    with pytest.raises(connect_module.SolidWorksConnectionError) as caught:
        connect_module.connect_solidworks(wait_seconds=0)
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING"
    assert "solidworks_restart" in str(caught.value)
    assert time.monotonic() - started < 2
    assert names == ["sw-com-probe"]  # 调用线程没有碰卡死的实例，所以不会跟着卡住


def test_cached_connection_is_probed_too(connect_module, release, monkeypatch):
    class CachedSW:
        def __getattr__(self, name):
            raise AssertionError("缓存的代理在探活超时时不能被碰")
    connect_module._connection_state.application = CachedSW()
    monkeypatch.setattr(connect_module, "win32com_client",
                        type("W", (), {"GetActiveObject": staticmethod(lambda p: HungSW(release))}))
    monkeypatch.setattr(connect_module, "ensure_solidworks_installed", lambda: None)
    with pytest.raises(connect_module.SolidWorksConnectionError) as caught:
        connect_module.connect_solidworks(wait_seconds=0)
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING"


def test_healthy_probe_does_not_interfere_with_connect(connect_module, monkeypatch):
    monkeypatch.setattr(connect_module, "win32com_client",
                        type("W", (), {"GetActiveObject": staticmethod(lambda p: OkSW())}))
    connect_module.ensure_instance_responsive("SldWorks.Application")  # 不抛异常即通过


def test_disabled_probe_starts_no_thread_and_never_gets_the_instance(connect_module, monkeypatch):
    monkeypatch.setenv("SW_MCP_PROBE_TIMEOUT", "0")
    calls = []
    monkeypatch.setattr(connect_module, "win32com_client",
                        type("W", (), {"GetActiveObject": staticmethod(lambda p: calls.append(p))}))
    probe = sys.modules[connect_module.probe_instance.__module__].shared_probe()
    connect_module.ensure_instance_responsive("SldWorks.Application")
    assert calls == [] and probe._thread is None


def test_probe_failure_falls_through_to_existing_flow(connect_module, monkeypatch):
    def missing(prog_id):
        raise OSError("MK_E_UNAVAILABLE")
    monkeypatch.setattr(connect_module, "win32com_client", type("W", (), {"GetActiveObject": staticmethod(missing)}))
    connect_module.ensure_instance_responsive("SldWorks.Application")  # 没取到实例不是卡死，交给原流程


# ---------------------------------------------------------------- 自动重启（无响应路径）

class NotResponding(RuntimeError):
    code = "SW_INSTANCE_NOT_RESPONDING"


class HungWorld(FakeWorld):
    """进程在、已注册进 ROT，但对调用没有响应；重启后换成正常的新实例。"""

    def __init__(self, release, **kwargs):
        super().__init__(**kwargs)
        self.release = release

    def get_active_object(self, prog_id):
        if self.launched_at is not None and self.now - self.launched_at >= self.register_after:
            return FakeSW(self.new_pid)
        if self.launched_at is not None:
            raise OSError("MK_E_UNAVAILABLE")
        return HungSW(self.release, pid=self.pids[0])

    def connect_with_probe(self, calls):
        def connect():
            calls.append(1)
            result = sw_probe.probe_instance(PROG, None, 0.05, get_active_object=self.get_active_object)
            if result.status == "timeout":
                raise NotResponding("[SW_INSTANCE_NOT_RESPONDING] probe: 无响应")
            return ("sw", "model")
        return connect


@pytest.fixture
def hung(release, monkeypatch):
    monkeypatch.setattr(sw_probe, "_shared", ComProbe(grace_seconds=0))
    monkeypatch.setattr(sw_restart, "AUTO_REPROBE_SECONDS", 0.02)
    monkeypatch.setattr(sw_restart, "AUTO_SNAPSHOT_SECONDS", 0.02)
    monkeypatch.setattr(sw_restart, "_hang_tracker", HangTracker())  # 模块级计时每个用例独立
    world = HungWorld(release, com_docs=None)
    world.ages = {100: 3600.0}
    return world


def run_auto(world, calls=None, environ=None, limiter=None, tracker=None):
    """一次“工具调用进来”。除非另行指定，持续卡死时间设为 0（首次判定就重启），专测证据与重启流程；
    持续时间本身的行为见下面 test_hung_* 系列。"""
    return connect_with_auto_restart(
        world.connect_with_probe([] if calls is None else calls), platform=world.platform(),
        limiter=limiter or AutoRestartLimiter(clock=lambda: world.now),
        environ={"SW_MCP_HUNG_RESTART_SECONDS": "0"} if environ is None else environ, hang_tracker=tracker)


def test_probe_timeout_with_stuck_evidence_triggers_auto_restart(hung):
    calls = []
    started = time.monotonic()
    result, info = run_auto(hung, calls)
    assert result == ("sw", "model") and len(calls) == 2
    assert info["status"] == "ok" and info["auto_restarted"] is True
    assert hung.killed == [100] and len(hung.launched) == 1
    assert "SW_INSTANCE_NOT_RESPONDING" in info["message"] and "IsHungAppWindow" in info["message"]
    assert info["documents_before"]["readable"] is False and "无响应" in info["documents_before"]["error"]
    assert time.monotonic() - started < 5  # 卡死的实例没有拖住服务
    assert "已丢弃卡在旧实例上的探活线程" in info["log"]


def test_probe_timeout_but_cpu_growing_reports_error_without_killing(hung):
    hung.cpu_rate = {100: 0.8}   # 窗口冻结但 CPU 在涨：在忙
    with pytest.raises(RestartError) as caught:
        run_auto(hung)
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING"
    assert "仍在干活" in str(caught.value) and "solidworks_restart" in str(caught.value)
    assert hung.killed == [] and hung.launched == []


def test_probe_timeout_with_responsive_window_is_not_killed(hung):
    hung.windows = {100: "responsive"}
    with pytest.raises(RestartError) as caught:
        run_auto(hung)
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING" and "主窗口能响应" in str(caught.value)
    assert hung.killed == []


def test_probe_timeout_of_young_process_is_not_killed(hung):
    hung.ages = {100: 40.0}
    with pytest.raises(RestartError) as caught:
        run_auto(hung)
    assert "可能仍在加载" in str(caught.value) and hung.killed == []


def test_instance_that_recovers_during_probe_window_is_not_killed(hung, release):
    plat = hung.platform()
    real_sleep = plat.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if hung.now >= 3:          # 探测期内进程被恢复，卡住的调用返回
            release.set()
            time.sleep(0.1)
    plat.sleep = sleep
    limiter = AutoRestartLimiter(clock=lambda: hung.now)
    with pytest.raises(RestartError) as caught:
        connect_with_auto_restart(hung.connect_with_probe([]), platform=plat, limiter=limiter, environ={})
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING" and "COM 已可达" in str(caught.value)
    assert hung.killed == [] and limiter.acquire() is None  # 没杀，也没占额度


def test_restart_recheck_refuses_when_instance_answers_with_documents(hung, release):
    release.set()   # 复核快照时实例已能响应，且有未存盘文档：不杀
    time.sleep(0.01)
    hung.com_docs = None
    plat = hung.platform()
    plat.get_active_object = lambda prog_id: FakeSW(100, [FakeDoc("dirty", True)])
    result = restart_solidworks_auto(plat)
    assert result["status"] == "blocked" and result["error_code"] == "SW_INSTANCE_NOT_RESPONDING"
    assert result["documents_before"]["documents"][0]["dirty"] is True
    assert hung.killed == []


def test_manual_restart_of_hung_instance_does_not_block_and_needs_force(hung):
    """手动 solidworks_restart：卡死的已注册实例读不到清单，有限时间内按“读不到”拒绝，force 才杀。"""
    started = time.monotonic()
    result = sw_restart.restart_solidworks(confirm=True, platform=hung.platform())
    assert result["status"] == "blocked" and result["error_code"] == "SW_RESTART_DIRTY_UNKNOWN"
    assert result["documents_before"]["readable"] is False and "无响应" in result["documents_before"]["error"]
    assert hung.killed == [] and hung.launched == []
    assert time.monotonic() - started < 3
    forced = sw_restart.restart_solidworks(confirm=True, force=True, platform=hung.platform())
    assert forced["status"] == "ok" and hung.killed == [100]
    assert time.monotonic() - started < 5


def test_manual_restart_reads_documents_on_probe_thread_when_enabled_and_directly_when_off():
    names = []
    world = FakeWorld(com_docs=[FakeDoc("a", False)])
    plat = world.platform()
    real = plat.get_active_object

    def spy(prog_id):
        names.append(threading.current_thread().name)
        return real(prog_id)
    plat.get_active_object = spy
    sw_restart.restart_solidworks(confirm=True, platform=plat, environ={"SW_MCP_PROBE_TIMEOUT": "0"})
    assert names[0] != "sw-com-probe"
    names.clear()
    world2 = FakeWorld(com_docs=[FakeDoc("a", False)])
    plat2 = world2.platform()
    real2 = plat2.get_active_object
    plat2.get_active_object = lambda prog_id: (names.append(threading.current_thread().name), real2(prog_id))[1]
    sw_restart.restart_solidworks(confirm=True, platform=plat2, environ={})
    assert names[0] == "sw-com-probe"


def restart_solidworks_auto(plat):
    return sw_restart.restart_solidworks(confirm=True, force=True, auto=True, unresponsive=True, platform=plat)


# ---- 已注册实例持续卡死多久才重启（默认 300 秒；只在工具调用时检查）

CHECK_COST = sw_restart.AUTO_PROBE_SECONDS   # 每次检查在假时钟上占用的探测窗口


def check(world, tracker, environ=None, advance=0.0):
    """假时钟前进 advance 秒后，来一次工具调用。"""
    world.now += advance
    return run_auto(world, environ={} if environ is None else environ, tracker=tracker,
                    limiter=AutoRestartLimiter(clock=lambda: world.now))


def test_hung_default_is_300_seconds():
    assert hung_restart_seconds({}) == 300.0
    assert hung_restart_seconds({"SW_MCP_HUNG_RESTART_SECONDS": "60"}) == 60.0
    assert hung_restart_seconds({"SW_MCP_HUNG_RESTART_SECONDS": "0"}) == 0.0
    assert hung_restart_seconds({"SW_MCP_HUNG_RESTART_SECONDS": "abc"}) == 300.0
    assert hung_restart_seconds({"SW_MCP_HUNG_RESTART_SECONDS": "-5"}) == 0.0


def test_hung_first_check_only_reports_error_and_does_not_kill(hung):
    tracker = HangTracker()
    with pytest.raises(RestartError) as caught:
        check(hung, tracker)
    assert caught.value.code == "SW_INSTANCE_NOT_RESPONDING"
    assert "需连续 300 秒" in str(caught.value) and "没有后台定时器" in str(caught.value)
    assert caught.value.details["hung_seconds"] == 0 and caught.value.details["required_seconds"] == 300.0
    assert hung.killed == [] and hung.launched == []


def test_hung_4m59_is_not_killed_and_5m_is_killed(hung):
    tracker = HangTracker()
    with pytest.raises(RestartError):
        check(hung, tracker)
    with pytest.raises(RestartError) as caught:
        check(hung, tracker, advance=299 - CHECK_COST)   # 与首次判定相隔 4 分 59 秒
    assert caught.value.details["hung_seconds"] == 299
    assert hung.killed == []
    _, info = check(hung, tracker, advance=1 - CHECK_COST)  # 满 5 分钟
    assert info["status"] == "ok" and info["auto_restarted"] is True and hung.killed == [100]


def test_hung_every_check_in_between_must_still_show_evidence(hung):
    tracker = HangTracker()
    for advance in (0, 100 - CHECK_COST, 100 - CHECK_COST):
        with pytest.raises(RestartError):
            check(hung, tracker, advance=advance)
    assert hung.killed == []
    _, info = check(hung, tracker, advance=100 - CHECK_COST)
    assert info["status"] == "ok" and hung.killed == [100]


@pytest.mark.parametrize("recovery", ["window_responsive", "cpu_growing"])
def test_hung_recovery_in_between_resets_the_timer(hung, recovery):
    tracker = HangTracker()
    with pytest.raises(RestartError):
        check(hung, tracker)
    if recovery == "window_responsive":
        hung.windows = {100: "responsive"}
    else:
        hung.cpu_rate = {100: 0.8}
    with pytest.raises(RestartError) as caught:
        check(hung, tracker, advance=100)
    assert "hung_seconds" not in caught.value.details   # 走的是“没有卡死证据”分支，并清零
    hung.windows, hung.cpu_rate = {}, {}
    with pytest.raises(RestartError) as again:
        check(hung, tracker, advance=400)               # 距离第一次判定已超过 300 秒，但计时已清零重来
    assert again.value.details["hung_seconds"] == 0
    assert hung.killed == []


def test_hung_successful_probe_in_between_resets_the_timer(hung, release):
    tracker = HangTracker()
    with pytest.raises(RestartError):
        check(hung, tracker)
    release.set()                       # 实例恢复，别的工具调用探活成功
    time.sleep(0.1)
    assert sw_probe.shared_probe().run(PROG, None, 1.0, get_active_object=lambda p: OkSW()).status == "ok"
    second = threading.Event()
    try:
        hung.release = second           # 之后又卡死
        with pytest.raises(RestartError) as caught:
            check(hung, tracker, advance=400)
        assert caught.value.details["hung_seconds"] == 0 and hung.killed == []
    finally:
        second.set()


def test_hung_late_recovery_of_stuck_probe_resets_the_timer(hung, release):
    """两次检查之间没有任何调用，卡住的探活自己返回 ok（实例恢复过），之后又卡死：计时要清零。"""
    tracker = HangTracker()
    with pytest.raises(RestartError):
        check(hung, tracker)
    before = sw_probe.shared_probe().ok_count
    release.set()                       # 实例恢复，卡住的探活迟到地返回 ok，期间没有人调用 run
    deadline = time.monotonic() + 2
    while sw_probe.shared_probe().ok_count == before and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sw_probe.shared_probe().ok_count == before + 1
    second = threading.Event()
    try:
        hung.release = second           # PID 不变，又卡死
        with pytest.raises(RestartError) as caught:
            check(hung, tracker, advance=400)
        assert caught.value.details["hung_seconds"] == 0 and hung.killed == []
    finally:
        second.set()


def test_abandoned_threads_late_ok_is_not_counted(release):
    probe = ComProbe(grace_seconds=0)
    assert probe.run(PROG, None, 0.05, get_active_object=lambda p: HungSW(release)).status == "timeout"
    assert probe.abandon() is True
    release.set()
    time.sleep(0.1)
    assert probe.ok_count == 0


def test_hung_duration_is_configurable(hung):
    tracker = HangTracker()
    env = {"SW_MCP_HUNG_RESTART_SECONDS": "60"}
    with pytest.raises(RestartError):
        check(hung, tracker, environ=env)
    _, info = check(hung, tracker, environ=env, advance=60 - CHECK_COST)
    assert info["status"] == "ok" and hung.killed == [100]


def test_hung_timer_restarts_after_a_restart(hung):
    tracker = HangTracker()
    env = {"SW_MCP_HUNG_RESTART_SECONDS": "0"}
    check(hung, tracker, environ=env)
    assert tracker._since is None   # 处理过的卡死不带到下一次


def test_not_ready_path_ignores_hang_duration():
    """COM 连不上（NOT_READY）保持 #48 原逻辑：不受持续时间约束，首次满足证据就重启。"""
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    from test_sw_restart import make_connect
    _, info = connect_with_auto_restart(make_connect(world, []), platform=world.platform(),
                                        limiter=AutoRestartLimiter(clock=lambda: world.now), environ={},
                                        hang_tracker=HangTracker())
    assert info["status"] == "ok" and world.killed == [100]


def test_auto_restart_switch_off_reraises_not_responding(hung):
    with pytest.raises(NotResponding):
        run_auto(hung, environ={"SW_MCP_AUTO_RESTART": "0", "SW_MCP_HUNG_RESTART_SECONDS": "0"})
    assert hung.killed == []


def test_unresponsive_auto_restart_is_rate_limited(hung):
    limiter = AutoRestartLimiter(clock=lambda: hung.now)
    run_auto(hung, limiter=limiter)
    hung.launched_at = None   # 10 分钟内又卡死
    hung.pids = [200]
    hung.ages = {200: 3600.0}
    hung.now += 300
    with pytest.raises(RestartError) as caught:
        run_auto(hung, limiter=limiter)
    assert caught.value.code == "SW_RESTART_RATE_LIMITED"
    assert hung.killed == [100]


def test_not_ready_path_is_unchanged_by_probe(release):
    """进程在但取不到实例：仍是 NOT_READY 那套（GetActiveObject 判定），不碰探活线程。"""
    world = FakeWorld(com_docs=None)
    world.ages = {100: 3600.0}
    from test_sw_restart import make_connect
    _, info = connect_with_auto_restart(make_connect(world, []), platform=world.platform(),
                                        limiter=AutoRestartLimiter(clock=lambda: world.now), environ={})
    assert info["status"] == "ok" and world.killed == [100]


# ---------------------------------------------------------------- 工具层错误

def test_tool_error_marks_not_responding_as_blocked_with_suggestion():
    sys.path.insert(0, str(ROOT / "mcp-server"))
    import server

    class Err(RuntimeError):
        code = "SW_INSTANCE_NOT_RESPONDING"

    payload = json.loads(server._tool_error(Err("[SW_INSTANCE_NOT_RESPONDING] probe: 无响应")))
    assert payload["status"] == "blocked" and payload["error_code"] == "SW_INSTANCE_NOT_RESPONDING"
    assert "solidworks_restart" in payload["suggestion"]
