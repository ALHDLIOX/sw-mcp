"""solidworks_restart 抢占（#69）的离线测试：真线程制造持锁卡死，假进程表代替真实 SolidWorks。"""
from __future__ import annotations

import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp-server"))

from scripts import sw_restart  # noqa: E402
from scripts.sw_restart import restart_solidworks  # noqa: E402
from tests.test_sw_restart import FakeDoc, FakeWorld  # noqa: E402

import server  # noqa: E402


class StuckHolder:
    """一个持着 SW 锁、卡在“COM 调用”里的真线程；kill 后 COM 调用抛 RPC 错误并释放锁。"""

    def __init__(self, tool="solidworks_list_documents"):
        self.rpc_dead = threading.Event()
        self.held = threading.Event()
        self.error = None
        self.tool = tool
        self.thread = threading.Thread(target=self._run, name="stuck-holder")

    def _run(self):
        server._tool_context.name = self.tool
        assert server._acquire_sw_lock(1)
        self.held.set()
        try:
            self.rpc_dead.wait(20)  # 模态框里卡住的 COM 调用
            if self.rpc_dead.is_set():
                self.error = "RPC 服务器不可用"
        finally:
            server._release_sw_lock()

    def start(self):
        self.thread.start()
        assert self.held.wait(5)
        return self

    def stop(self):
        self.rpc_dead.set()
        self.thread.join(5)


@pytest.fixture
def holder():
    h = StuckHolder()
    yield h
    h.stop()
    server._lock_state.update({"acquired_at": None, "thread": None, "operation": None, "tool": None})
    server._preempt_state.update({"until": 0.0, "pids": []})


@pytest.fixture
def world(monkeypatch):
    w = FakeWorld(com_docs=None, register_after=0.0)  # 默认 COM 不可达：读不到文档（SW 卡死）
    real_kill = w.kill

    def kill(pid):
        real_kill(pid)
        if holder_ref:
            holder_ref[0].rpc_dead.set()  # 进程没了，持锁线程的 COM 调用马上报 RPC 错误

    holder_ref: list = []
    w.kill_hook = holder_ref
    w.kill = kill
    monkeypatch.setattr(server, "_restart_platform", w.platform)
    return w


def fake_connect(monkeypatch, pid):
    """不导入真实 sw_connect（会按需装 COM 依赖），只给服务一个“最近连过的 PID”。"""
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", types.SimpleNamespace(last_connected_pid=pid))


def call(**kwargs):
    return json.loads(server.solidworks_restart(server.SolidWorksRestartInput(**kwargs)))


def test_without_force_busy_lock_returns_timeout_with_holder(holder, world):
    holder.start()
    payload = call(confirm=True, lock_timeout_seconds=0.05)
    assert payload["error_type"] == "SolidWorksBusyTimeout"
    assert payload["holder"]["tool"] == "solidworks_list_documents"
    assert world.killed == [] and not holder.rpc_dead.is_set()


def test_force_preempts_kills_and_reattaches(holder, world):
    world.kill_hook.append(holder)
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
    assert payload["status"] == "ok" and payload["restarted"] is True and payload["preempted"] is True
    assert world.killed == [100] and payload["new_pid"] == 200
    assert holder.error == "RPC 服务器不可用"          # 原持锁线程收到异常并释放了锁
    assert payload["unsaved_check"] == "unreadable" and "无法确认未存盘文档" in payload["message"]
    assert payload["holder"]["tool"] == "solidworks_list_documents"
    assert "saved" not in payload
    assert server._sw_lock.acquire(timeout=1)          # 抢占结束后锁已释放
    server._sw_lock.release()


def test_force_preempt_requires_confirm(holder, world):
    holder.start()
    payload = call(force=True, lock_timeout_seconds=0.05)
    assert payload["status"] == "blocked" and payload["error_code"] == "SW_RESTART_CONFIRM_REQUIRED"
    assert world.killed == []


def test_preempt_refuses_readable_dirty_documents_even_with_force(holder, world):
    world.com_docs = [FakeDoc("a.SLDPRT", True)]
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
    assert payload["status"] == "blocked" and payload["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS"
    assert world.killed == [] and not holder.rpc_dead.is_set()


def test_preempt_with_readable_clean_documents_proceeds(holder, world):
    world.com_docs = [FakeDoc("a.SLDPRT", False)]
    world.kill_hook.append(holder)
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
    assert payload["status"] == "ok" and payload["unsaved_check"] == "readable"


def test_holder_never_releases_returns_within_cap(holder, world):
    holder.start()  # 不挂 kill_hook：持锁线程对杀进程无反应
    started = time.monotonic()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
    assert time.monotonic() - started < 5
    assert payload["status"] == "error" and payload["error_code"] == "SW_RESTART_HOLDER_STILL_RUNNING"
    assert "原请求的线程仍未退出" in payload["message"]
    assert payload["holder"]["tool"] == "solidworks_list_documents"
    assert payload["killed_pids"] == [100] and world.launched == []


def test_retry_without_process_takes_lock_before_launching(holder, world):
    """没有进程可杀时也先拿锁再拉起：持锁线程还没退出就不拉起，退出后才拉起。"""
    holder.start()
    call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
    assert world.pids == []
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
    assert payload["error_code"] == "SW_RESTART_HOLDER_STILL_RUNNING" and "已不在" in payload["message"]
    assert "重启 MCP 服务" in payload["message"] and world.launched == []
    holder.rpc_dead.set()
    holder.thread.join(5)
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
    assert payload["status"] == "ok" and world.launched == [world.exe]


def test_failure_after_kill_still_reports_preempt_and_unsaved_check(holder, world):
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
    assert payload["preempted"] is True and payload["unsaved_check"] == "unreadable"
    assert payload["target_source"] == "only_same_session"


@pytest.mark.parametrize("tool", [
    "solidworks_save_document", "solidworks_export_active", "solidworks_pack_and_go",
    "solidworks_close_documents", "solidworks_create_basic_part", "solidworks_document_units",
    "solidworks_replace_imported_body", "solidworks_set_custom_properties", "some_future_tool",
])
def test_preempt_refused_unless_holder_is_read_only(world, tool):
    """白名单：持锁工具不是 policy 里的只读类（含未登记的新工具）一律不抢占，返回持锁工具名。"""
    h = StuckHolder(tool).start()
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
        assert payload["error_code"] == "SW_RESTART_HOLDER_IS_WRITE" and tool in payload["message"]
        assert payload["holder"]["tool"] == tool and payload["holder_tool"] == tool
        assert world.killed == [] and not h.rpc_dead.is_set()
    finally:
        h.stop()
        server._lock_state.update({"acquired_at": None, "thread": None, "operation": None, "tool": None})


@pytest.mark.parametrize("tool", ["solidworks_list_edges", "solidworks_inspect_features", "solidworks_mass_properties",
                                  "solidworks_interference_check", "solidworks_connect", "solidworks_review_active",
                                  "solidworks_review_drawing"])
def test_preempt_allowed_for_read_only_holders(world, tool):
    h = StuckHolder(tool)
    world.kill_hook.append(h)
    h.start()
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
        assert payload["status"] == "ok" and payload["preempted"] is True
    finally:
        h.stop()
        server._lock_state.update({"acquired_at": None, "thread": None, "operation": None, "tool": None})


@pytest.mark.parametrize("swap_at", ["probe", "stop_progress"])
def test_holder_swapped_before_kill_aborts(holder, world, monkeypatch, swap_at):
    """探活或发送停止通知期间原持锁者结束、排队的保存接手：杀进程前复核发现换人，放弃，什么都不杀。"""
    saving, release = threading.Event(), threading.Event()

    def saver():
        holder.thread.join(5)
        server._tool_context.name = "solidworks_save_document"
        assert server._acquire_sw_lock(5)
        saving.set()
        release.wait(10)
        server._release_sw_lock()

    saver_thread = threading.Thread(target=saver)

    def switch_to_saver():
        if not saver_thread.is_alive() and not saving.is_set():
            saver_thread.start()
            holder.rpc_dead.set()
            assert saving.wait(5)

    def get_active_object(prog_id):
        if swap_at == "probe":
            switch_to_saver()
        raise OSError("MK_E_UNAVAILABLE")

    def progress(done, total, message):
        if swap_at == "stop_progress" and "正在停止" in message:
            switch_to_saver()

    plat = world.platform()
    plat.get_active_object = get_active_object
    monkeypatch.setattr(server, "_restart_platform", lambda: plat)
    monkeypatch.setattr(server, "_report_progress", progress)
    holder.start()
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
        assert payload["error_code"] == "SW_RESTART_HOLDER_CHANGED" and world.killed == [] and world.pids == [100]
    finally:
        release.set()
        saver_thread.join(5)


def test_preempt_refused_while_holder_is_cold_starting(holder, world):
    holder.start()
    server._lock_state["operation"] = server.LAUNCHING_PREFIX + "，最长约 125 秒"
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
    assert payload["error_code"] == "SW_RESTART_PREEMPT_REFUSED" and world.killed == []


def test_force_default_lock_wait_is_long(monkeypatch):
    monkeypatch.delenv("SW_MCP_RESTART_LOCK_TIMEOUT", raising=False)
    assert server._restart_lock_timeout() == 60.0


def test_document_from_other_instance_is_not_reported_as_readable(holder, world, monkeypatch):
    """ROT 里是另一个实例（PID 100，有未存盘文档），目标是 101：按读不到处理，不误拒也不谎报 readable。"""
    fake_connect(monkeypatch, 101)
    world.pids = [100, 101]
    world.com_docs = [FakeDoc("other.SLDPRT", True)]   # FakeWorld 的 ROT 实例是 pids[0]=100
    world.kill_hook.append(holder)
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
    assert payload["status"] == "ok" and world.killed == [101]
    assert payload["unsaved_check"] == "unreadable" and payload["target_source"] == "last_connected"
    assert "无法确认未存盘文档" in payload["message"]


@pytest.mark.parametrize("cancel_on_kill", [False, True])
def test_queued_request_takes_lock_then_second_restart_does_not_kill_new_instance(
        holder, world, monkeypatch, cancel_on_kill):
    """排队请求在抢占后先拿到锁并冷启动：抢占方说明“被接手”，窗口内再次 restart 不杀新实例。"""
    got_lock, hold = threading.Event(), threading.Event()
    cancelled = threading.Event()
    monkeypatch.setattr(server._tool_context, "cancelled", cancelled, raising=False)

    def queued():
        holder.thread.join(5)            # 等原持锁线程退出再拿锁，模拟排队请求抢先
        server._tool_context.name = "solidworks_list_documents"   # 只读类：不被白名单挡，才能走到冷启动窗口标记
        assert server._acquire_sw_lock(5)
        world.pids.append(200)           # 它冷启动起了新实例
        got_lock.set()
        hold.wait(10)
        server._release_sw_lock()

    queued_thread = threading.Thread(target=queued)
    real_kill = world.kill

    def kill(pid):
        real_kill(pid)
        if cancel_on_kill:
            cancelled.set()
        queued_thread.start()
        assert got_lock.wait(5)

    world.kill = kill
    world.kill_hook.append(holder)
    holder.start()
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
        if cancel_on_kill:
            assert payload["error_code"] == "SW_RESTART_CANCELLED"
            assert world.killed == [100] and not world.launched
            cancelled.clear()
        else:
            assert payload["error_code"] == "SW_RESTART_HOLDER_CHANGED" and "接手" in payload["message"]
        killed_before = list(world.killed)
        again = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=1)
        assert again["error_code"] == "SW_RESTART_PREEMPT_IN_PROGRESS"
        assert world.killed == killed_before and 200 in world.pids
    finally:
        hold.set()
        queued_thread.join(5)
        server._preempt_state.update({"until": 0.0, "pids": []})


def test_preempt_kills_only_the_connected_pid(holder, world, monkeypatch):
    fake_connect(monkeypatch, 101)
    world.pids = [100, 101]
    world.kill_hook.append(holder)
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
    assert payload["status"] == "ok" and world.killed == [101]
    assert 100 in world.pids and payload["untouched_pids"] == [100]


def test_preempt_refuses_when_target_ambiguous(holder, world, monkeypatch):
    fake_connect(monkeypatch, None)
    world.pids = [100, 101]
    holder.start()
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
    assert payload["error_code"] == "SW_RESTART_PREEMPT_AMBIGUOUS" and world.killed == []


def test_preempt_requires_force_at_function_level(world):
    result = restart_solidworks(confirm=True, preempt=True, platform=world.platform())
    assert result["error_code"] == "SW_RESTART_PREEMPT_FORCE_REQUIRED" and world.killed == []


def test_free_lock_with_force_keeps_normal_path(world):
    payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
    assert payload["status"] == "ok" and "preempted" not in payload
    assert world.killed == [100]


# #87 真机：review_active 的重建会把文档（含装配体子件）标脏；抢占时放行 review 开始前干净的文档。
ASM = r"C:\out\b84_asm.SLDASM"
SUB1 = r"C:\out\b92_asm.SLDASM"
SUB2 = r"C:\out\b91_boss.SLDPRT"


def _review_holder(clean_paths, tool="solidworks_review_active"):
    h = StuckHolder(tool)
    h.start()
    server._lock_state["review_clean_paths"] = clean_paths
    return h


def _stop(h):
    h.stop()
    server._lock_state.update({"acquired_at": None, "thread": None, "operation": None, "tool": None,
                               "review_clean_paths": None})


def _asm_docs():
    return [FakeDoc("b84_asm.SLDASM", True, ASM.lower()), FakeDoc("b92_asm.SLDASM", True, SUB1),
            FakeDoc("b91_boss.SLDPRT", True, SUB2)]


def test_preempt_review_allows_assembly_and_subparts_clean_before_review(world):
    world.com_docs = _asm_docs()
    h = _review_holder([ASM, SUB1, SUB2])
    world.kill_hook.append(h)
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05, release_wait_seconds=5)
        assert payload["status"] == "ok" and payload["preempted"] is True
        assert [d["title"] for d in payload["review_dirty_documents"]] == ["b84_asm.SLDASM", "b92_asm.SLDASM",
                                                                           "b91_boss.SLDPRT"]
        assert "review 重建" in payload["review_dirty_note"]
    finally:
        _stop(h)


def test_preempt_review_refuses_subpart_dirty_before_review(world):
    world.com_docs = _asm_docs()
    h = _review_holder([ASM, SUB1])  # b91_boss 在 review 前就脏，不在干净快照里
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
        assert payload["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS" and world.killed == []
        assert [d["title"] for d in payload["dirty_documents"]] == ["b91_boss.SLDPRT"]
    finally:
        _stop(h)


def test_preempt_review_refuses_document_opened_during_review(world):
    world.com_docs = _asm_docs() + [FakeDoc("new.SLDPRT", True, r"C:\out\new.SLDPRT")]
    h = _review_holder([ASM, SUB1, SUB2])
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
        assert payload["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS" and world.killed == []
        assert [d["title"] for d in payload["dirty_documents"]] == ["new.SLDPRT"]
    finally:
        _stop(h)


def test_review_clean_paths_ignored_for_other_holder_tools(world):
    world.com_docs = _asm_docs()
    h = _review_holder([ASM, SUB1, SUB2], tool="solidworks_list_edges")
    try:
        payload = call(confirm=True, force=True, lock_timeout_seconds=0.05)
        assert payload["error_code"] == "SW_RESTART_DIRTY_DOCUMENTS" and world.killed == []
    finally:
        _stop(h)
