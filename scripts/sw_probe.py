"""@brief 已注册 SolidWorks 的带超时探活。

已注册进 ROT 的 SolidWorks 一旦卡死，对它发起的跨进程 COM 调用没有默认超时，会一直等下去，
连接检查就此无限阻塞（issue #56）。本模块把探活放进一个常驻的后台线程：线程自己 CoInitialize，
每次重新 ``GetActiveObject`` 再读一个轻量属性（``RevisionNumber``），调用方只等 ``timeout`` 秒。

约束：
- 同一进程同一时刻最多一个在服务的探活线程。线程卡在某次调用里时不再起新线程；后续探活如果发现那次
  调用已卡满 ``timeout`` 秒就立刻返回 ``timeout``（快速失败），卡住的调用返回后自动恢复正常。
  卡死的进程被杀后调用方应 ``abandon()``：旧线程调用一返回就退出，换新线程服务后续探活
  （泄漏的线程数不超过重启次数，而自动重启 10 分钟最多一次）。
- 探活只给结论，不杀进程；是否重启由 ``sw_restart`` 按卡死证据决定。
- 每次探活是一次线程切换加一次 GetActiveObject 和一次属性读取，目的是每次连接检查都能发现卡死，
  代价预计几毫秒（真机待验证）；所以选择“每次 connect_solidworks 都探”，而不是只在重连时探
  （缓存的连接恰恰是卡死后最先被复用、最先无限阻塞的路径）。
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

logger = logging.getLogger("sw_mcp.probe")

PROBE_TIMEOUT_ENV = "SW_MCP_PROBE_TIMEOUT"
# 正常响应是毫秒级；SolidWorks 重建、打开大文件时 STA 可能忙十几秒，所以不能设得太短，
# 否则“只是在忙”会被当成无响应；又要明显短于 MCP 客户端常见的 60 秒调用超时。
DEFAULT_PROBE_TIMEOUT_SECONDS = 12.0
# 自动重启复核时的短探活：只想知道卡住的那次调用有没有恢复。
REPROBE_TIMEOUT_SECONDS = 2.0
# 上一次探活已卡满超时时，快速失败前先给它这么久的宽限：它多半是被弹框挡住，用户或 solidworks_recover
# 刚关掉弹框，卡住的调用马上就会返回；返回了就重新真探一次，而不是继续沿用“无响应”。
STUCK_GRACE_SECONDS = 1.0


def probe_timeout_seconds(environ: Mapping[str, str] | None = None) -> float:
    """@brief 探活超时秒数；SW_MCP_PROBE_TIMEOUT 可改，设为 0（或负数）关闭探活，写错回到默认值。"""
    raw = str((environ if environ is not None else os.environ).get(PROBE_TIMEOUT_ENV, "")).strip()
    if not raw:
        return DEFAULT_PROBE_TIMEOUT_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_PROBE_TIMEOUT_SECONDS


@dataclass
class ProbeResult:
    """探活结果。``status``：``ok`` 已响应；``error`` 没取到实例或调用抛异常（不是卡死，交给原有流程）；
    ``timeout`` 超时无响应；``disabled`` 探活被关闭。"""

    status: str
    value: Any = None
    error: str | None = None
    # timeout 时：卡住的那次探活已经持续的秒数。
    stuck_seconds: float = 0.0


def _read_revision(sw: Any) -> Any:
    """@brief 轻量探针：读 RevisionNumber，兼容 pywin32 里属性/方法两种形态。"""
    value = sw.RevisionNumber
    return value() if callable(value) else value


def _default_get_active_object(prog_id: str) -> Any:
    import win32com.client  # type: ignore
    return win32com.client.GetActiveObject(prog_id)


def _default_co_initialize() -> None:
    try:
        import pythoncom  # type: ignore
    except ImportError:
        return
    pythoncom.CoInitialize()


class _Request:
    def __init__(self, prog_id: str, fn: Callable[[Any], Any], get_active_object: Callable[[str], Any],
                 started: float):
        self.prog_id, self.fn, self.get_active_object = prog_id, fn, get_active_object
        self.started = started
        self.done = threading.Event()
        self.status = "error"
        self.value: Any = None
        self.error: str | None = None


class ComProbe:
    """常驻单线程探活器；``run`` 线程安全，同一时刻最多一个请求在飞。"""

    def __init__(self, co_initialize: Callable[[], None] = _default_co_initialize,
                 clock: Callable[[], float] = time.monotonic, grace_seconds: float = STUCK_GRACE_SECONDS):
        self._co_initialize = co_initialize
        self._grace = grace_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._current: _Request | None = None
        self._queue: "queue.Queue[_Request]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._generation = 0
        # 累计的成功探活次数（工作线程里计，调用方没在等的迟到成功也算）：
        # 自动重启的“持续卡死”计时靠它发现中途恢复过，不依赖时钟。
        self.ok_count = 0

    # ------------------------------------------------------------ 工作线程

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._work, args=(self._queue, self._generation),
                                            name="sw-com-probe", daemon=True)
            self._thread.start()

    def abandon(self) -> bool:
        """@brief 丢弃卡在调用里的旧线程：对应的 SolidWorks 进程已被杀，那次调用不再有意义。

        没有请求在飞时什么都不做；返回是否真的丢弃了。旧线程的调用返回后自己退出，后续探活用新线程。
        """
        with self._lock:
            if self._current is None:
                return False
            self._generation += 1
            self._current = None
            self._queue = queue.Queue()
            self._thread = None
            return True

    def _work(self, requests: "queue.Queue[_Request]", generation: int) -> None:
        try:
            self._co_initialize()
        except Exception as exc:  # CoInitialize 失败时仍继续，让具体调用报错
            logger.warning("探活线程 CoInitialize 失败: %s", exc)
        while True:
            request = requests.get()
            try:
                sw = request.get_active_object(request.prog_id)
                request.value = request.fn(sw)
                request.status = "ok"
            except BaseException as exc:  # noqa: BLE001 线程里的任何失败都只记结果，不能让线程退出
                request.status, request.error = "error", f"{type(exc).__name__}: {exc}"
            finally:
                sw = None
                with self._lock:
                    if self._current is request:
                        self._current = None
                    # 在工作线程里计数：卡住的探活事后自己返回 ok（实例恢复过）时没有调用方在等，也要算；
                    # 已被 abandon 的旧线程对应的是被杀的旧实例，不算。
                    if request.status == "ok" and generation == self._generation:
                        self.ok_count += 1
                request.done.set()
            if generation != self._generation:
                return

    # ------------------------------------------------------------ 调用方

    def run(self, prog_id: str, fn: Callable[[Any], Any] | None, timeout: float,
            get_active_object: Callable[[str], Any] | None = None, *,
            wait_for: Callable[[threading.Event, float], None] | None = None) -> ProbeResult:
        """@brief 在探活线程里取实例并执行 ``fn(sw)``（默认读 RevisionNumber），最多等 ``timeout`` 秒。

        上一次探活仍卡在 COM 调用里时：它已持续满 ``timeout`` 秒就只再等一小段宽限（``STUCK_GRACE_SECONDS``），
        仍没返回就返回 timeout（快速失败）；不满则等到满为止。期间它返回了，就接着用同一个线程重新真探一次。
        """
        if timeout <= 0:
            return ProbeResult("disabled")
        # 调用方可分段等待同一个事件，发送心跳或取消，不重复提交 COM 调用。
        wait = wait_for or threading.Event.wait
        started = self._clock()
        deadline = started + timeout
        factory = get_active_object or _default_get_active_object
        while True:
            with self._lock:
                current = self._current
                if current is None:
                    request = _Request(prog_id, fn or _read_revision, factory, self._clock())
                    self._current = request
                    self._ensure_thread()
                    self._queue.put(request)
                    break
            stuck = self._clock() - current.started
            if stuck >= timeout:
                wait(current.done, min(self._grace, timeout))
            else:
                wait(current.done, min(deadline - self._clock(), timeout - stuck))
            if not current.done.is_set():
                return ProbeResult("timeout", stuck_seconds=self._clock() - current.started)
        wait(request.done, max(0.0, deadline - self._clock()))
        if not request.done.is_set():
            return ProbeResult("timeout", stuck_seconds=self._clock() - request.started)
        return ProbeResult(request.status, value=request.value, error=request.error)


_shared = ComProbe()


def shared_probe() -> ComProbe:
    """@brief 进程内共用的探活器：连接检查和自动重启必须看同一个“卡住的调用”，所以只有一个。"""
    return _shared


def probe_instance(prog_id: str, fn: Callable[[Any], Any] | None = None, timeout: float | None = None,
                   get_active_object: Callable[[str], Any] | None = None) -> ProbeResult:
    """@brief 用共享探活器探测一次；timeout 缺省读 SW_MCP_PROBE_TIMEOUT。"""
    return shared_probe().run(prog_id, fn, probe_timeout_seconds() if timeout is None else timeout,
                              get_active_object)
