"""@brief SolidWorks 重启：杀进程 → 普通方式启动 → 等 COM 注册进 ROT。

MCP 服务本身跑在 Windows 登录会话里，直接从服务进程用
``cmd /c start "" "<SLDWORKS.exe>"`` 普通启动，实例才会注册进 ROT
（COM 启动的 ``-Embedding`` 实例不在 ROT 里，GetActiveObject 拿不到）。

所有碰系统的动作（枚举进程、杀进程、启动、GetActiveObject、读内存/进程年龄）都收在
``Platform`` 里，可整体替换，离线测试不触碰真实进程。真机待验证的点在各函数 docstring 标注。
本模块不删除任何文件（包括 SolidWorks 的 ``~$`` 锁文件）。
"""
from __future__ import annotations

import gc
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

logger = logging.getLogger("sw_mcp.restart")

PROG_ID = "SldWorks.Application"
DEFAULT_START_TIMEOUT_SECONDS = 120.0
START_TIMEOUT_ENV = "SW_MCP_RESTART_TIMEOUT"
AUTO_RESTART_ENV = "SW_MCP_AUTO_RESTART"
AUTO_RESTART_WINDOW_SECONDS = 600.0
# 进程年龄小于这个值时，COM 不可达更可能是仍在加载，而不是卡死；自动路径不杀它。
AUTO_MIN_PROCESS_AGE_SECONDS = 120.0
KILL_WAIT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 2.0


class RestartError(RuntimeError):
    """带错误码的重启失败；``details`` 里放可序列化的现场信息。"""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None):
        self.code = code
        self.details = dict(details or {})
        super().__init__(f"[{code}] {message}")


# ---------------------------------------------------------------- 系统调用（可注入）

def _default_list_pids() -> list[int] | None:
    """@brief 枚举 SLDWORKS.exe 的 PID；非 Windows 或枚举失败返回 None。"""
    try:
        from .sw_process import solidworks_processes
    except ImportError:
        from sw_process import solidworks_processes
    found = solidworks_processes()
    return None if found is None else sorted(int(pid) for pid in found)


def _default_kill(pid: int) -> None:
    """@brief 强制结束进程。真机待验证：taskkill 对同会话 SLDWORKS.exe 的效果与返回码。"""
    result = subprocess.run(["taskkill", "/F", "/PID", str(int(pid))],
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        logger.warning("taskkill PID %s 返回 %s: %s", pid, result.returncode,
                       (result.stdout + result.stderr).strip())


def _default_launch(executable: str) -> None:
    """@brief 等价于 ``cmd /c start "" "<exe>"`` 的普通启动，路径全程加引号。

    真机待验证：从计划任务 sw-mcp-http 的会话 1 进程启动后，SLDWORKS.exe 能进 ROT；
    以及服务进程被重启时，子进程不被任务的 Job 对象一并带走。
    """
    if '"' in executable:
        raise RestartError("SW_RESTART_EXE_INVALID", f"SLDWORKS.exe 路径含引号，拒绝启动: {executable!r}")
    detached = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        f'cmd.exe /c start "" "{executable}"',
        cwd=os.path.dirname(executable) or None, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=detached if os.name == "nt" else 0,
    )


def _default_executable() -> str | None:
    """@brief 从安装发现（快捷方式、卸载注册表、常见路径）取最新 SLDWORKS.exe；找不到返回 None。"""
    try:
        from .cad_installation import discover_installation
    except ImportError:
        from cad_installation import discover_installation
    path = discover_installation("solidworks").get("executable")
    return str(path) if path and os.path.isfile(str(path)) else None


def _default_get_active_object(prog_id: str) -> Any:
    """@brief ROT 取运行中的 SolidWorks；取不到抛异常。"""
    import win32com.client  # type: ignore
    return win32com.client.GetActiveObject(prog_id)


def _default_process_age(pid: int) -> float | None:
    """@brief 进程已运行秒数（GetProcessTimes）；读不到返回 None。真机待验证。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                            ctypes.byref(kernel), ctypes.byref(user)):
                return None
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return max(0.0, time.time() - (ticks / 1e7 - 11644473600))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


@dataclass
class Platform:
    """重启要碰的全部外部世界；测试整体替换。"""

    list_pids: Callable[[], list[int] | None] = _default_list_pids
    kill: Callable[[int], None] = _default_kill
    launch: Callable[[str], None] = _default_launch
    executable: Callable[[], str | None] = _default_executable
    get_active_object: Callable[[str], Any] = _default_get_active_object
    memory_mb: Callable[[int], float | None] = field(default=lambda pid: None)
    process_age: Callable[[int], float | None] = _default_process_age
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


# ---------------------------------------------------------------- 读文档

def _member(obj: Any, name: str) -> Any:
    """@brief pywin32 里同一成员可能是属性也可能是方法，统一取值。"""
    value = getattr(obj, name)
    return value() if callable(value) else value


def read_documents(sw: Any) -> dict[str, Any]:
    """@brief 读已打开文档及未存盘状态。

    GetDocuments 枚举全部打开文档，IModelDoc2.GetSaveFlag 为 True 表示有未存盘修改。
    读不到的文档 ``dirty`` 记为 None（按“不确定”处理）。真机待验证：GetSaveFlag 的取值语义。
    """
    try:
        raw = _member(sw, "GetDocuments")
    except Exception as exc:
        return {"readable": False, "documents": [], "error": f"读不到：GetDocuments 失败: {exc}"}
    documents = []
    for doc in raw or ():
        entry: dict[str, Any] = {"title": None, "path": None, "dirty": None}
        for key, member in (("title", "GetTitle"), ("path", "GetPathName")):
            try:
                entry[key] = str(_member(doc, member))
            except Exception:
                pass
        try:
            entry["dirty"] = bool(_member(doc, "GetSaveFlag"))
        except Exception:
            pass
        documents.append(entry)
    return {"readable": True, "documents": documents}


def _snapshot_documents(plat: Platform, pids: list[int]) -> dict[str, Any]:
    """@brief 重启前尽量读文档清单；COM 不可达就写“读不到”。"""
    if not pids:
        return {"readable": False, "documents": [], "error": "没有运行中的 SolidWorks 进程"}
    sw = None
    try:
        sw = plat.get_active_object(PROG_ID)
        return read_documents(sw)
    except Exception as exc:
        return {"readable": False, "documents": [], "error": f"读不到：COM 不可达（{exc}）"}
    finally:
        del sw
        gc.collect()  # 杀进程前尽量释放 COM 代理


def _timeout_seconds(value: float | None, environ: Mapping[str, str] | None = None) -> float:
    if value is not None:
        return float(value)
    raw = (environ if environ is not None else os.environ).get(START_TIMEOUT_ENV)
    try:
        parsed = float(raw) if raw else DEFAULT_START_TIMEOUT_SECONDS
    except ValueError:
        parsed = DEFAULT_START_TIMEOUT_SECONDS
    return parsed if parsed > 0 else DEFAULT_START_TIMEOUT_SECONDS


# ---------------------------------------------------------------- 重启主流程

def restart_solidworks(*, confirm: bool = False, force: bool = False, reason: str = "手动调用",
                       auto: bool = False, timeout_seconds: float | None = None,
                       platform: Platform | None = None,
                       environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """@brief 重启 SolidWorks，返回结果字典（status 为 ok / blocked / error），预期内的失败不抛异常。

    流程：确认 → 读文档并拒绝未存盘 → 先确认 exe 可用 → 杀进程 → 启动 → 轮询 ROT。
    ``confirm`` 必须为 True；有未存盘（或读不出是否未存盘）的文档且没有 ``force`` 时拒绝。
    COM 根本不可达（卡死实例）时读不到文档，此时不拦，日志里写“读不到”。
    """
    plat = platform or Platform()
    log: list[str] = []

    def note(level: int, message: str) -> None:
        logger.log(level, message)
        log.append(message)

    def blocked(code: str, message: str, **extra: Any) -> dict[str, Any]:
        note(logging.WARNING, f"拒绝重启 [{code}] {message}")
        return {"status": "blocked", "error_code": code, "message": message, "restarted": False, "log": log, **extra}

    def failed(code: str, message: str, **extra: Any) -> dict[str, Any]:
        note(logging.ERROR, f"重启失败 [{code}] {message}")
        return {"status": "error", "error_code": code, "message": message, "restarted": False, "log": log, **extra}

    if not confirm:
        return blocked("SW_RESTART_CONFIRM_REQUIRED",
                       "重启会强制结束 SolidWorks 进程，未存盘的修改会丢失；确认后请传 confirm=true。")

    started = plat.clock()
    timeout = _timeout_seconds(timeout_seconds, environ)
    pids = plat.list_pids()
    if pids is None:
        return failed("SW_PROCESS_STATE_UNAVAILABLE", "无法枚举 SolidWorks 进程（非 Windows 或枚举失败），已放弃重启。")

    documents = _snapshot_documents(plat, pids)
    docs = documents["documents"]
    dirty = [d for d in docs if d["dirty"]]
    unknown = [d for d in docs if d["dirty"] is None]
    if documents["readable"]:
        note(logging.WARNING, f"重启前打开文档 {len(docs)} 个，未存盘 {len(dirty)} 个: "
             f"{[d['title'] or d['path'] for d in dirty]}，未存盘状态不明 {len(unknown)} 个: "
             f"{[d['title'] or d['path'] for d in unknown]}；全部文档: {[d['title'] or d['path'] for d in docs]}")
        if (dirty or unknown) and not force:
            return blocked("SW_RESTART_DIRTY_DOCUMENTS",
                           f"有 {len(dirty)} 个未存盘文档、{len(unknown)} 个未存盘状态读不出的文档；"
                           "先保存，或确认可丢弃后传 force=true。",
                           dirty_documents=dirty, unknown_documents=unknown, documents_before=documents)
    else:
        note(logging.WARNING, f"重启前已打开文档和未存盘列表读不到（{documents.get('error')}），照常重启")

    executable = plat.executable()  # 杀进程之前先确认能再起来
    if not executable:
        return failed("SW_RESTART_EXE_NOT_FOUND", "找不到 SLDWORKS.exe，未杀进程。", documents_before=documents)
    note(logging.WARNING, f"重启 SolidWorks（{'自动' if auto else '手动'}）：原因={reason}；"
         f"进程 PID={pids}；exe={executable}；force={force}")

    for pid in pids:
        plat.kill(pid)
    deadline = plat.clock() + KILL_WAIT_SECONDS
    remaining = list(pids)
    while remaining and plat.clock() < deadline:
        alive = set(plat.list_pids() or [])
        remaining = [pid for pid in pids if pid in alive]
        if remaining:
            plat.sleep(0.5)
    if remaining:
        return failed("SW_RESTART_KILL_FAILED", f"进程 {remaining} 在 {KILL_WAIT_SECONDS:.0f} 秒内没有退出，未启动新实例。",
                      killed_pids=[p for p in pids if p not in remaining], documents_before=documents)
    note(logging.INFO, f"已结束进程 {pids}，启动新实例")

    plat.launch(executable)
    launched_at = plat.clock()
    last_error = None
    sw = None
    while True:
        try:
            sw = plat.get_active_object(PROG_ID)
            break
        except Exception as exc:
            last_error = str(exc)
        if plat.clock() - launched_at >= timeout:
            return failed("SW_RESTART_TIMEOUT",
                          f"启动后 {timeout:.0f} 秒内 SolidWorks 仍未注册到 COM（最后一次错误: {last_error}）；"
                          "新进程可能仍在加载，未再次杀进程。",
                          killed_pids=pids, new_pids=plat.list_pids(), timeout_seconds=timeout,
                          elapsed_seconds=round(plat.clock() - started, 1), documents_before=documents)
        plat.sleep(POLL_INTERVAL_SECONDS)

    new_pid = None
    try:
        new_pid = int(_member(sw, "GetProcessID")) or None
    except Exception:
        found = [pid for pid in (plat.list_pids() or []) if pid not in pids]
        new_pid = found[0] if len(found) == 1 else None
    del sw
    memory = plat.memory_mb(new_pid) if new_pid else None
    elapsed = round(plat.clock() - started, 1)
    note(logging.WARNING, f"SolidWorks 已重启并注册到 COM：新 PID={new_pid}，内存={memory} MB，耗时 {elapsed} 秒")
    result: dict[str, Any] = {
        "status": "ok", "restarted": True, "auto_restarted": bool(auto), "reason": reason,
        "killed_pids": pids, "new_pid": new_pid, "memory_mb": memory, "elapsed_seconds": elapsed,
        "documents_before": documents, "executable": executable, "log": log,
    }
    if auto:
        result["message"] = f"已自动重启 SolidWorks，原因：{reason}"
    return result


# ---------------------------------------------------------------- 自动重启

def auto_restart_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """@brief SW_MCP_AUTO_RESTART 为 0/false/off/no 时关闭，默认开启。"""
    value = str((environ if environ is not None else os.environ).get(AUTO_RESTART_ENV, "1")).strip().lower()
    return value not in {"0", "false", "off", "no", "disable", "disabled"}


class AutoRestartLimiter:
    """同一服务进程内，窗口期内自动重启最多一次；尝试即计数，失败也算，防止循环。"""

    def __init__(self, window_seconds: float = AUTO_RESTART_WINDOW_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        self.window_seconds = window_seconds
        self._clock = clock
        self._last: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> float | None:
        """@brief 允许则登记并返回 None；否则返回还需等待的秒数。"""
        with self._lock:
            now = self._clock()
            if self._last is not None and now - self._last < self.window_seconds:
                return self.window_seconds - (now - self._last)
            self._last = now
            return None


_limiter = AutoRestartLimiter()


def auto_restart(original: BaseException, *, platform: Platform | None = None,
                 limiter: AutoRestartLimiter | None = None,
                 environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """@brief 进程在、COM 不可达（SW_INSTANCE_NOT_READY）时自动重启；不该重启或失败时抛 RestartError。

    此时 COM 不可达，读不到未存盘列表，照 12-08 的决定仍重启并在日志里写明。
    进程年龄不足 ``AUTO_MIN_PROCESS_AGE_SECONDS`` 视为仍在启动，不重启（也不占用频率额度）。
    """
    plat = platform or Platform()
    pids = plat.list_pids() or []
    ages = [plat.process_age(pid) for pid in pids]
    if pids and all(age is not None and age < AUTO_MIN_PROCESS_AGE_SECONDS for age in ages):
        raise RestartError("SW_INSTANCE_NOT_READY",
                           f"SolidWorks 进程启动仅 {min(ages):.0f} 秒，可能仍在加载，未自动重启；稍后重试。原错误: {original}",
                           {"process_ages_seconds": ages})
    wait = (limiter or _limiter).acquire()
    if wait is not None:
        raise RestartError("SW_RESTART_RATE_LIMITED",
                           f"{AUTO_RESTART_WINDOW_SECONDS:.0f} 秒内已自动重启过一次，{wait:.0f} 秒后才可再次自动重启；"
                           f"不再重复以防循环。原错误: {original}")
    result = restart_solidworks(confirm=True, force=True, auto=True, platform=plat, environ=environ,
                                reason=f"connect 遇到 SW_INSTANCE_NOT_READY（进程在但 COM 不可达）: {original}")
    if result["status"] != "ok":
        raise RestartError(result.get("error_code", "SW_RESTART_FAILED"), result.get("message", "自动重启失败"), result)
    return result


def connect_with_auto_restart(connect: Callable[[], Any], *, platform: Platform | None = None,
                              limiter: AutoRestartLimiter | None = None,
                              environ: Mapping[str, str] | None = None) -> tuple[Any, dict[str, Any] | None]:
    """@brief 调 connect；遇 SW_INSTANCE_NOT_READY 且未关闭自动重启时重启后再连一次。

    返回 (connect 的结果, 自动重启信息或 None)。进程不存在时 connect 自己会启动，不走这里。
    """
    try:
        return connect(), None
    except Exception as exc:
        if getattr(exc, "code", None) != "SW_INSTANCE_NOT_READY" or not auto_restart_enabled(environ):
            raise
        info = auto_restart(exc, platform=platform, limiter=limiter, environ=environ)
    try:
        return connect(), info
    except Exception as exc:
        raise RestartError("SW_RESTART_CONNECT_FAILED", f"已自动重启 SolidWorks，但随后连接仍失败: {exc}",
                           {"auto_restart": info}) from exc
