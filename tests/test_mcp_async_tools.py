"""同步工具进线程池（issue #65）：假 COM、真线程，不 mock 线程池。

覆盖：一个工具持锁阻塞时事件循环不被占、recover / health_check 不排队、普通工具锁超时返回
SolidWorksBusyTimeout、每个线程各自 CoInitialize、stdout 重定向按线程隔离。
"""
from __future__ import annotations

import asyncio
import inspect
import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp-server"))
import server  # noqa: E402

# 阻塞类用例里“很久”的上限，只用来防止测试自己挂死。
GUARD_SECONDS = 20


class RecordingPythoncom:
    """假 pythoncom：记录是哪些线程做了 CoInitialize。"""

    def __init__(self):
        self.threads: list[int] = []

    def CoInitialize(self):
        self.threads.append(threading.get_ident())


@pytest.fixture
def fake_com(monkeypatch):
    com = RecordingPythoncom()
    monkeypatch.setattr(server, "pythoncom", com)
    monkeypatch.setattr(server, "_automation_loaded", True)
    monkeypatch.setattr(server, "missing_com_dependencies", lambda: [])
    monkeypatch.setattr(server, "_artifact_access", lambda: type("A", (), {"publish": lambda self, p: []})())
    return com


@pytest.fixture
def blocking_connect(monkeypatch, fake_com):
    """让 solidworks_list_documents 在持锁区里卡住，直到测试放行。"""
    state = {
        "entered": threading.Event(),
        "release": threading.Event(),
        "threads": [],
    }

    def connect(**kwargs):
        state["threads"].append(threading.current_thread())
        state["entered"].set()
        assert state["release"].wait(GUARD_SECONDS), "测试没有放行阻塞的工具"
        return object(), None

    monkeypatch.setattr(server, "connect_solidworks", connect, raising=False)
    monkeypatch.setattr(server, "list_open_documents", lambda sw, **_kw: {"documents": []}, raising=False)
    yield state
    state["release"].set()  # 兜底，别让线程池里留着卡住的线程


def _call(name, params=None):
    return server.mcp._tool_manager.call_tool(name, {"params": params or {}}, convert_result=False)


async def _wait_set(event: threading.Event, seconds=GUARD_SECONDS):
    deadline = time.monotonic() + seconds
    while not event.is_set():
        assert time.monotonic() < deadline, "等待阻塞工具进入持锁区超时"
        await asyncio.sleep(0.01)


def test_recover_returns_locked_with_holder_and_dialogs_while_tool_blocks(monkeypatch, blocking_connect):
    dialog = {"handle": 7, "title": "SOLIDWORKS 模板", "class": "#32770"}
    seen_threads = []

    def windows():
        seen_threads.append(threading.current_thread().name)
        return None, [dialog], None

    monkeypatch.setattr(server, "_enumerate_solidworks_windows", windows)

    async def scenario():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        tick_task = asyncio.create_task(ticker())
        blocker = asyncio.create_task(_call("solidworks_list_documents"))
        await _wait_set(blocking_connect["entered"])
        ticks_before = ticks

        started = time.monotonic()
        recover = json.loads(await _call("solidworks_recover", {"probe_timeout_seconds": 0.5}))
        elapsed = time.monotonic() - started

        health = None
        health_started = time.monotonic()
        health = json.loads(await _call("solidworks_health_check", {
            "start_solidworks": True, "check_motion_type_library": False, "lock_timeout_seconds": 0.3,
        }))
        health_elapsed = time.monotonic() - health_started

        ticks_during = ticks - ticks_before
        stop = True
        await tick_task
        blocking_connect["release"].set()
        await blocker
        return recover, elapsed, health, health_elapsed, ticks_during

    recover, elapsed, health, health_elapsed, ticks_during = asyncio.run(scenario())

    assert recover["status"] == "locked"
    assert elapsed < 0.5 + 2.0
    assert recover["holder"]["tool"] == "solidworks_list_documents"
    assert recover["holder"]["acquired_at"] is not None
    assert recover["dialogs"] == [dialog]
    assert recover["probe"]["blocking_dialogs"] == [dialog]
    assert "手动关闭对话框" in recover["next_step"]
    assert seen_threads[0].startswith("sw-diag")

    assert health["status"] == "warning"
    assert health["checks"]["live_check"] == "skipped_busy"
    assert health["checks"]["holder"]["tool"] == "solidworks_list_documents"
    assert any("占用" in issue and "solidworks_list_documents" in issue for issue in health["issues"])
    assert health["checks"]["missing_com_dependencies"] == []
    assert health_elapsed < 0.3 + 2.0

    # 阻塞期间事件循环一直在转（recover + health_check 加起来至少 0.8 秒）。
    assert ticks_during >= 10
    assert blocking_connect["threads"][0].name.startswith("sw-tool")


def test_recover_reports_launching_hint_without_asking_to_kill(monkeypatch, blocking_connect):
    monkeypatch.setattr(server, "_enumerate_solidworks_windows", lambda: (None, [], None))
    original = blocking_connect

    def connect(**kwargs):
        server._note_solidworks_launch(f"{server.LAUNCHING_PREFIX}，最长约 3 分钟")
        original["entered"].set()
        assert original["release"].wait(GUARD_SECONDS)
        server._note_solidworks_launch(None)
        return object(), None

    monkeypatch.setattr(server, "connect_solidworks", connect, raising=False)

    async def scenario():
        blocker = asyncio.create_task(_call("solidworks_list_documents"))
        await _wait_set(original["entered"])
        recover = json.loads(await _call("solidworks_recover", {"probe_timeout_seconds": 0.3}))
        original["release"].set()
        await blocker
        return recover

    recover = asyncio.run(scenario())
    assert recover["status"] == "locked"
    assert "不要结束进程" in recover["next_step"]
    assert recover["holder"]["operation"].startswith(server.LAUNCHING_PREFIX)


def test_ordinary_tool_gets_busy_timeout_after_lock_wait(monkeypatch, blocking_connect):
    real_run_locked = server._run_locked
    monkeypatch.setattr(
        server, "_run_locked",
        lambda op, fmt, load_automation=True, timeout_seconds=0.3: real_run_locked(
            op, fmt, load_automation=load_automation, timeout_seconds=timeout_seconds),
    )

    async def scenario():
        blocker = asyncio.create_task(_call("solidworks_list_documents"))
        await _wait_set(blocking_connect["entered"])
        started = time.monotonic()
        second = json.loads(await _call("solidworks_list_documents"))
        elapsed = time.monotonic() - started
        blocking_connect["release"].set()
        first = json.loads(await blocker)
        return first, second, elapsed

    first, second, elapsed = asyncio.run(scenario())
    assert second["error_type"] == "SolidWorksBusyTimeout"
    assert second["holder"]["tool"] == "solidworks_list_documents"
    assert elapsed < 0.3 + 2.0
    assert first["status"] == "ok"


def test_each_pool_thread_initializes_its_own_com_apartment(monkeypatch, fake_com, blocking_connect):
    monkeypatch.setattr(server, "_enumerate_solidworks_windows", lambda: (None, [], None))
    real_run_locked = server._run_locked
    monkeypatch.setattr(
        server, "_run_locked",
        lambda op, fmt, load_automation=True, timeout_seconds=GUARD_SECONDS: real_run_locked(
            op, fmt, load_automation=load_automation, timeout_seconds=timeout_seconds),
    )
    op_threads: list[int] = []
    original_connect = server.connect_solidworks

    def connect(**kwargs):
        op_threads.append(threading.get_ident())
        return original_connect(**kwargs)

    monkeypatch.setattr(server, "connect_solidworks", connect, raising=False)

    async def scenario():
        first = asyncio.create_task(_call("solidworks_list_documents"))
        await _wait_set(blocking_connect["entered"])
        second = asyncio.create_task(_call("solidworks_list_documents"))  # 另一个线程，排队等锁
        await asyncio.sleep(0.2)
        blocking_connect["release"].set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert len(op_threads) == 2 and op_threads[0] != op_threads[1]
    for ident in op_threads:
        assert ident in fake_com.threads


def test_sync_tools_are_registered_as_async_with_unchanged_signature():
    tools = server.mcp._tool_manager._tools
    assert len(tools) >= 76
    for name, tool in tools.items():
        assert tool.is_async, name
        assert inspect.iscoroutinefunction(tool.fn), name
    recover = tools["solidworks_recover"]
    assert not inspect.iscoroutinefunction(recover.fn.__wrapped__)
    assert recover.name == "solidworks_recover"
    assert "probe_timeout_seconds" in json.dumps(recover.parameters)
    # 装饰器仍返回原函数：直接同步调用的用法保持不变。
    assert not inspect.iscoroutinefunction(server.solidworks_recover)
    # 已经是 async 的工具保持原样（不再包一层）。
    assert not hasattr(tools["sw_call_tool"].fn, "__wrapped__")


def test_stdout_redirect_is_per_thread_and_never_sticks(monkeypatch):
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    inside = threading.Event()
    other_done = threading.Event()

    def holder():
        with server._stdout_to_stderr():
            sys.stdout.write("A")
            inside.set()
            assert other_done.wait(GUARD_SECONDS)
            sys.stdout.write("a")

    thread = threading.Thread(target=holder)
    thread.start()
    assert inside.wait(GUARD_SECONDS)
    # 另一个线程交错进出：只影响它自己，不动持有线程，也不留下全局状态。
    with server._stdout_to_stderr():
        sys.stdout.write("B")
    sys.stdout.write("C")
    other_done.set()
    thread.join(GUARD_SECONDS)
    sys.stdout.write("D")

    assert err.getvalue() == "ABa"
    assert out.getvalue() == "CD"


def test_stdout_proxy_passes_buffer_through_for_the_transport(monkeypatch):
    class Stream:
        buffer = object()

        def write(self, text):
            return len(text)

        def flush(self):
            pass

    stream = Stream()
    monkeypatch.setattr(sys, "stdout", stream)
    with server._stdout_to_stderr():
        pass
    # stdio 传输在事件循环线程里读 sys.stdout.buffer，必须拿到原始流的 buffer。
    assert sys.stdout.buffer is stream.buffer


def test_cancelled_request_does_not_run_after_it_finally_gets_the_lock(monkeypatch, blocking_connect):
    real_run_locked = server._run_locked
    monkeypatch.setattr(
        server, "_run_locked",
        lambda op, fmt, load_automation=True, timeout_seconds=GUARD_SECONDS: real_run_locked(
            op, fmt, load_automation=load_automation, timeout_seconds=timeout_seconds),
    )
    runs = []
    original = server.connect_solidworks
    outcomes = []
    real_run = server._run_locked  # 已被上面的 lambda 包过一层，这里再记录返回值
    monkeypatch.setattr(
        server, "_run_locked",
        lambda *a, **k: outcomes.append(real_run(*a, **k)) or outcomes[-1],
    )

    def connect(**kwargs):
        runs.append(threading.current_thread().name)
        return original(**kwargs)

    monkeypatch.setattr(server, "connect_solidworks", connect, raising=False)

    async def scenario():
        first = asyncio.create_task(_call("solidworks_list_documents"))
        await _wait_set(blocking_connect["entered"])
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_call("solidworks_list_documents"), 0.3)
        blocking_connect["release"].set()
        await first
        await asyncio.sleep(0.5)  # 给被取消的线程拿锁、检查取消标记的时间

    asyncio.run(scenario())
    assert len(runs) == 1  # 被取消的第二次没有执行 operation
    assert any(json.loads(o).get("error_type") == "Cancelled" for o in outcomes)  # 它确实走到了取消分支
    assert server._sw_lock.acquire(timeout=1)  # 它也没有留着锁
    server._sw_lock.release()


def test_cancelled_marker_returns_cancelled_error_without_running_operation():
    ran = []
    server._tool_context.cancelled = threading.Event()
    server._tool_context.cancelled.set()
    try:
        result = json.loads(server._run_locked(lambda: ran.append(1) or {"status": "ok"},
                                               server.ResponseFormat.JSON, load_automation=False))
    finally:
        server._tool_context.cancelled = None
    assert result["status"] == "error" and result["error_type"] == "Cancelled"
    assert ran == [] and server._sw_lock.acquire(timeout=1)
    server._sw_lock.release()


def test_pool_queue_time_counts_against_lock_timeout():
    ran = []
    held, release = threading.Event(), threading.Event()

    def hold():
        with server._sw_lock:
            held.set()
            release.wait(GUARD_SECONDS)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(GUARD_SECONDS)
    server._tool_context.queued_at = time.monotonic() - 10  # 在池队列里已经排了 10 秒
    try:
        result = json.loads(server._run_locked(lambda: ran.append(1) or {"status": "ok"},
                                               server.ResponseFormat.JSON, load_automation=False,
                                               timeout_seconds=5))
    finally:
        server._tool_context.queued_at = None
        release.set()
        holder.join(GUARD_SECONDS)
    assert result["error_type"] == "SolidWorksBusyTimeout"
    assert ran == []


def test_sketch_cache_is_cleared_on_the_holding_thread_before_release(monkeypatch):
    cleared = []
    monkeypatch.setattr(server, "clear_sketch_selection_cache",
                        lambda *a: cleared.append((threading.get_ident(), server._lock_state["acquired_at"] is not None)),
                        raising=False)
    server._run_locked(lambda: {"status": "ok"}, server.ResponseFormat.JSON, load_automation=False)
    assert cleared == [(threading.get_ident(), True)]


def test_nested_run_locked_ignores_queue_deadline_and_clears_cache_once(monkeypatch):
    cleared = []
    monkeypatch.setattr(server, "clear_sketch_selection_cache", lambda *a: cleared.append(1), raising=False)
    inner = []

    def outer_op():
        # 外层已排队 10 秒用尽了 5 秒超时；内层是同线程重入，不该再被排队时间判超时。
        inner.append(json.loads(server._run_locked(lambda: {"status": "ok"}, server.ResponseFormat.JSON,
                                                   load_automation=False, timeout_seconds=5)))
        assert cleared == []  # 内层结束不清缓存
        return {"status": "ok"}

    server._tool_context.queued_at = time.monotonic() - 4.9
    try:
        server._run_locked(outer_op, server.ResponseFormat.JSON, load_automation=False, timeout_seconds=5)
    finally:
        server._tool_context.queued_at = None
    assert inner[0]["status"] == "ok"
    assert cleared == [1]


def test_expired_deadline_still_takes_a_free_lock():
    server._tool_context.queued_at = time.monotonic() - 10
    try:
        result = json.loads(server._run_locked(lambda: {"status": "ok"}, server.ResponseFormat.JSON,
                                               load_automation=False, timeout_seconds=5))
    finally:
        server._tool_context.queued_at = None
    assert result["status"] == "ok"
