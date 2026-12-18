"""@brief SolidWorks 重启：杀进程 → 普通方式启动 → 等 COM 注册进 ROT。

MCP 服务本身跑在 Windows 登录会话里，直接从服务进程用
``cmd /c start "" "<SLDWORKS.exe>"`` 普通启动，实例才会注册进 ROT
（COM 启动的 ``-Embedding`` 实例不在 ROT 里，GetActiveObject 拿不到）。

所有碰系统的动作（枚举进程、杀进程、启动、GetActiveObject、读内存/进程年龄）都收在
``Platform`` 里，可整体替换，离线测试不触碰真实进程。真机待验证的点在各函数 docstring 标注。
本模块不删除任何文件（包括 SolidWorks 的 ``~$`` 锁文件）。
``launch_solidworks`` 是不杀进程的那一半：连接时没有进程就用它启动并等 ROT 注册（issue #61）。

自动重启（``auto_restart``）要拿到“确实卡死”的证据才杀：同会话、COM 持续不可达，且主窗口
持续无响应（IsHungAppWindow），或进程已过加载保护期仍没有主窗口。其余情况照旧报
SW_INSTANCE_NOT_READY 并写明为什么没重启。

已注册进 ROT 的实例卡死（GetActiveObject 能取到、调用却不返回）时，连接前的探活超时会报
SW_INSTANCE_NOT_RESPONDING（见 sw_probe）；自动重启对它走同一套卡死证据，只是“COM 是否可达”
改看探活是否恢复，读文档清单也放进探活线程带超时，不会在卡死的实例上再卡一次。
"""
from __future__ import annotations

import gc
import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

try:
    from .sw_probe import REPROBE_TIMEOUT_SECONDS, ProbeResult, probe_instance, probe_timeout_seconds, shared_probe
except ImportError:
    from sw_probe import REPROBE_TIMEOUT_SECONDS, ProbeResult, probe_instance, probe_timeout_seconds, shared_probe

logger = logging.getLogger("sw_mcp.restart")

PROG_ID = "SldWorks.Application"
DEFAULT_START_TIMEOUT_SECONDS = 120.0
START_TIMEOUT_ENV = "SW_MCP_RESTART_TIMEOUT"
AUTO_RESTART_ENV = "SW_MCP_AUTO_RESTART"
AUTO_RESTART_WINDOW_SECONDS = 600.0
# 进程年龄小于这个值时，COM 不可达更可能是仍在加载，而不是卡死；自动路径不杀它。
AUTO_MIN_PROCESS_AGE_SECONDS = 120.0
# 自动路径下结论前的探测窗口：不沿用调用方传的 wait_seconds（可能只有 0~1 秒）。
AUTO_PROBE_SECONDS = 15.0
AUTO_PROBE_INTERVAL_SECONDS = 1.0
# 探测期内 CPU 时间增长超过这个值就算“在干活”（重建、打开大文件），不是卡死。
AUTO_BUSY_CPU_SECONDS = 1.0
# 已注册但无响应（探活超时）和进程在但取不到实例，是两种不同的“连不上”，错误码分开。
NOT_READY_CODE = "SW_INSTANCE_NOT_READY"
NOT_RESPONDING_CODE = "SW_INSTANCE_NOT_RESPONDING"
AUTO_RECONNECT_CODES = (NOT_READY_CODE, NOT_RESPONDING_CODE)
# 无响应路径下：每秒复核一次卡住的探活有没有恢复（只想知道恢复没有，不再傻等一个完整超时）；
# 重启前读文档清单的最长等待（实例若真卡死，探活线程仍卡着，会立刻读不到）。
AUTO_REPROBE_SECONDS = REPROBE_TIMEOUT_SECONDS
AUTO_SNAPSHOT_SECONDS = 5.0
# 已注册（ROT 里能看到）的实例卡死：不立即杀，卡死证据要在多次检查里连续满足这么久才自动重启。
HUNG_RESTART_ENV = "SW_MCP_HUNG_RESTART_SECONDS"
DEFAULT_HUNG_RESTART_SECONDS = 300.0
LAUNCH_TASK_ENV = "SW_MCP_RESTART_TASK"
RESTART_LOG_ENV = "SW_MCP_RESTART_LOG"
KILL_WAIT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 2.0


class RestartError(RuntimeError):
    """带错误码的重启失败；``details`` 里放可序列化的现场信息。"""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None):
        self.code = code
        self.message = message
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


_BREAKAWAY_FLAGS = 0x01000000 | 0x00000008 | 0x00000200  # BREAKAWAY_FROM_JOB | DETACHED_PROCESS | NEW_PROCESS_GROUP


def _launch_breakaway(executable: str) -> None:
    """@brief ``cmd /c start "" "<exe>"`` 并脱离服务进程所在的 Job，路径全程加引号。

    新实例不能留在 sw-mcp-http 计划任务的 Job 里，否则任务被结束或重启时会被一并杀掉。
    Job 不允许 breakaway 时 Popen 会失败，此时抛 SW_RESTART_BREAKAWAY_DENIED，绝不静默留在 Job 里。
    真机待验证：318 上该计划任务的 Job 是否允许 breakaway；SLDWORKS.exe 启动后是否进 ROT 且不在该 Job 内。
    """
    if '"' in executable:
        raise RestartError("SW_RESTART_EXE_INVALID", f"SLDWORKS.exe 路径含引号，拒绝启动: {executable!r}")
    try:
        subprocess.Popen(
            f'cmd.exe /c start "" "{executable}"',
            cwd=os.path.dirname(executable) or None, close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_BREAKAWAY_FLAGS if os.name == "nt" else 0,
        )
    except PermissionError as exc:
        raise RestartError("SW_RESTART_BREAKAWAY_DENIED",
                           f"计划任务的 Job 不允许 breakaway，无法让新实例脱离服务进程: {exc}；"
                           f"请改用 {LAUNCH_TASK_ENV} 指定的专用启动任务。") from exc


def _launch_via_task(task_name: str) -> None:
    """@brief ``schtasks /Run /TN <task>``：由任务计划程序在交互会话里启动 SolidWorks，不是服务进程的子进程。

    任务需预先建好（/IT，运行用户为登录用户，动作是带引号的 SLDWORKS.exe），见 mcp-server/README.md。
    真机待验证：schtasks /Run 能在会话 1 拉起 SLDWORKS.exe；新实例进 ROT；结束 sw-mcp-http 任务时它不被带走。
    """
    result = subprocess.run(["schtasks", "/Run", "/TN", task_name], capture_output=True, text=True,
                            timeout=30, check=False)
    if result.returncode != 0:
        raise RestartError("SW_RESTART_TASK_FAILED",
                           f"schtasks /Run /TN {task_name!r} 返回 {result.returncode}: {(result.stdout + result.stderr).strip()}")


def _default_launch(executable: str, environ: Mapping[str, str] | None = None) -> None:
    """@brief 设了 SW_MCP_RESTART_TASK 就走专用启动任务，否则用 breakaway 启动；两者都可整体替换。"""
    task = str((environ if environ is not None else os.environ).get(LAUNCH_TASK_ENV, "")).strip()
    _launch_via_task(task) if task else _launch_breakaway(executable)


def _default_same_session(pid: int) -> bool | None:
    """@brief 进程是否和本服务进程在同一 Windows 会话；读不到返回 None。真机待验证。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        mine, theirs = wintypes.DWORD(), wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine)):
            return None
        if not kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(theirs)):
            return None
        return mine.value == theirs.value
    except Exception:
        return None


def _default_window_state(pid: int) -> str | None:
    """@brief 进程顶层主窗口状态：``"hung"`` / ``"responsive"`` / ``"none"``；读不到返回 None。

    主窗口 = 属于该进程、可见、无 owner、标题非空的顶层窗口；全部 IsHungAppWindow 才算 hung。
    真机待验证：能找到 SolidWorks 主窗口，启动画面/弹框不会被误判。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.IsHungAppWindow.argtypes = [wintypes.HWND]
        found: list[Any] = []

        def visit(hwnd, _param):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if (owner.value == int(pid) and user32.IsWindowVisible(hwnd)
                    and not user32.GetWindow(hwnd, 4) and user32.GetWindowTextLengthW(hwnd) > 0):  # GW_OWNER
                found.append(hwnd)
            return True

        user32.EnumWindows(enum_proc(visit), 0)
        if not found:
            return "none"
        return "hung" if all(user32.IsHungAppWindow(hwnd) for hwnd in found) else "responsive"
    except Exception:
        return None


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


def _process_times(pid: int) -> tuple[float, float] | None:
    """@brief (进程已运行秒数, 累计 CPU 秒数=内核+用户)，GetProcessTimes；读不到返回 None。真机待验证。"""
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

            def ticks(value):
                return (value.dwHighDateTime << 32) | value.dwLowDateTime

            age = max(0.0, time.time() - (ticks(created) / 1e7 - 11644473600))
            return age, (ticks(kernel) + ticks(user)) / 1e7
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _default_process_age(pid: int) -> float | None:
    """@brief 进程已运行秒数；读不到返回 None。"""
    times = _process_times(pid)
    return times[0] if times else None


def _default_cpu_seconds(pid: int) -> float | None:
    """@brief 进程累计 CPU 秒数（内核+用户）；读不到返回 None。用来区分“忙碌”和“卡死”。"""
    times = _process_times(pid)
    return times[1] if times else None


@dataclass
class Platform:
    """重启要碰的全部外部世界；测试整体替换。"""

    list_pids: Callable[[], list[int] | None] = _default_list_pids
    kill: Callable[[int], None] = _default_kill
    launch: Callable[[str], None] = _default_launch
    executable: Callable[[], str | None] = _default_executable
    get_active_object: Callable[[str], Any] = _default_get_active_object
    memory_mb: Callable[[int], float | None] = lambda pid: None
    process_age: Callable[[int], float | None] = _default_process_age
    cpu_seconds: Callable[[int], float | None] = _default_cpu_seconds
    same_session: Callable[[int], bool | None] = _default_same_session
    window_state: Callable[[int], str | None] = _default_window_state
    log_file: Callable[[], str | None] = lambda: _default_log_file()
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


def _default_log_file() -> str | None:
    """@brief 重启日志文件路径；SW_MCP_RESTART_LOG 可改，默认放在系统临时目录。"""
    return os.environ.get(RESTART_LOG_ENV) or str(Path(tempfile.gettempdir()) / "sw-mcp-restart.log")


def _append_log(path: str | None, message: str) -> None:
    """@brief 追加一行带时间的日志；写不进去不影响重启（logger 里仍有）。"""
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError as exc:
        logger.warning("重启日志写入 %s 失败: %s", path, exc)


def _read_instance(sw: Any) -> dict[str, Any]:
    """@brief 读已取到实例的进程号和文档清单。"""
    try:
        process_id = int(_member(sw, "GetProcessID")) or None
    except Exception:
        process_id = None
    return {**read_documents(sw), "com_reachable": True, "process_id": process_id}


def _probe(plat: Platform, fn: Callable[[Any], Any] | None, timeout: float) -> ProbeResult:
    """@brief 经共享探活线程（带超时）对实例执行 fn；取实例用 ``plat.get_active_object``，测试可替换。"""
    return probe_instance(PROG_ID, fn, timeout, get_active_object=plat.get_active_object)


def _snapshot_documents(plat: Platform, pids: list[int], timed: bool = False) -> dict[str, Any]:
    """@brief 重启前尽量读文档清单；COM 不可达就写“读不到”。``com_reachable`` 表示 GetActiveObject 是否成功。

    ``timed``：实例已注册但无响应时，读取放进带超时的探活线程，卡死的实例不会让这里再卡一次；
    读不到按“读不到”处理，能读到说明实例已恢复响应（com_reachable=True）。
    """
    if not pids:
        return {"readable": False, "com_reachable": False, "documents": [], "error": "没有运行中的 SolidWorks 进程"}
    if timed:
        result = _probe(plat, _read_instance, AUTO_SNAPSHOT_SECONDS)
        if result.status == "ok":
            return result.value
        why = "SolidWorks 无响应" if result.status == "timeout" else f"COM 不可达（{result.error}）"
        return {"readable": False, "com_reachable": False, "documents": [], "error": f"读不到：{why}"}
    sw = None
    try:
        sw = plat.get_active_object(PROG_ID)
    except Exception as exc:
        return {"readable": False, "com_reachable": False, "documents": [], "error": f"读不到：COM 不可达（{exc}）"}
    try:
        return _read_instance(sw)
    finally:
        del sw
        gc.collect()  # 杀进程前尽量释放 COM 代理


def _timeout_seconds(value: float | None = None, environ: Mapping[str, str] | None = None) -> float:
    if value is not None:
        return float(value)
    raw = (environ if environ is not None else os.environ).get(START_TIMEOUT_ENV)
    try:
        parsed = float(raw) if raw else DEFAULT_START_TIMEOUT_SECONDS
    except ValueError:
        parsed = DEFAULT_START_TIMEOUT_SECONDS
    return parsed if parsed > 0 else DEFAULT_START_TIMEOUT_SECONDS


start_timeout_seconds = _timeout_seconds  # 公开别名：连接时拉起实例沿用同一个启动超时（SW_MCP_RESTART_TIMEOUT，默认 120 秒）


def _wait_for_launch(plat: Platform, prog_id: str, timeout: float) -> tuple[Any, str | None]:
    """@brief 启动后轮询 ROT 直到 GetActiveObject 取到实例；超时返回 (None, 最后一次错误)。仅用于连接时拉起。"""
    launched_at = plat.clock()
    last_error = None
    while True:
        try:
            return plat.get_active_object(prog_id), None
        except Exception as exc:
            last_error = str(exc)
        if plat.clock() - launched_at >= timeout:
            return None, last_error
        plat.sleep(POLL_INTERVAL_SECONDS)


def launch_solidworks(prog_id: str = PROG_ID, *, timeout_seconds: float | None = None,
                      platform: Platform | None = None, environ: Mapping[str, str] | None = None) -> Any:
    """@brief 不杀进程，按可执行文件普通方式启动 SolidWorks 并等它注册进 ROT，返回 GetActiveObject 取到的实例。

    ``connect_solidworks`` 没有进程时用它代替 ``Dispatch``：COM 激活起的实例带 ``-Embedding``，不进 ROT（issue #61）。
    启动方式、breakaway、专用启动任务（SW_MCP_RESTART_TASK）、超时（SW_MCP_RESTART_TIMEOUT）都和重启一致。
    失败抛 ``RestartError``：SW_LAUNCH_EXE_NOT_FOUND（找不到 SLDWORKS.exe，什么都没启动）、
    SW_RESTART_EXE_INVALID / SW_RESTART_BREAKAWAY_DENIED / SW_RESTART_TASK_FAILED（启动动作失败）、
    SW_LAUNCH_TIMEOUT（已启动但超时仍不在 ROT 里，不杀进程）。真机待验证：318 上无进程时端到端拉起并取到实例。
    """
    plat = platform or Platform()
    executable = plat.executable()
    if not executable:
        raise RestartError("SW_LAUNCH_EXE_NOT_FOUND", "找不到 SLDWORKS.exe，无法按可执行文件启动。")
    if '"' in executable:
        raise RestartError("SW_RESTART_EXE_INVALID", f"SLDWORKS.exe 路径含引号，拒绝启动: {executable!r}")
    timeout = _timeout_seconds(timeout_seconds, environ)
    plat.launch(executable)
    sw, last_error = _wait_for_launch(plat, prog_id, timeout)
    if sw is None:
        raise RestartError("SW_LAUNCH_TIMEOUT",
                           f"已启动 {executable}，但 {timeout:.0f} 秒内仍未在 COM 注册表（ROT）里取到 {prog_id}"
                           f"（最后一次错误: {last_error}）；新进程可能仍在加载，未杀进程，稍后重试连接即可。",
                           {"executable": executable, "timeout_seconds": timeout})
    return sw


# ---------------------------------------------------------------- 重启主流程

Progress = Callable[[int, int, str], None]
Cancelled = Callable[[], bool]


def _ready_pid(sw: Any) -> int | None:
    # 在带超时的探活线程内完成所有 COM 调用，只把 PID 传回持锁线程。
    if not _member(sw, "RevisionNumber"):
        raise RuntimeError("RevisionNumber 尚不可用")
    try:
        return int(_member(sw, "GetProcessID")) or None
    except Exception:
        return None


def _wait_for_active_object(plat: Platform, timeout: float, old_pids: list[int], *,
                            on_progress: Progress | None = None,
                            is_cancelled: Cancelled | None = None) -> int | None:
    """重启后等待 ROT 和 COM 就绪。异步启动时，首次看到新进程前不能断言它已退出。"""
    deadline = plat.clock() + timeout
    confirmed_pids: set[int] = set()
    attempt = 0
    last_error = None
    new = None

    def candidates():
        listed = plat.list_pids()
        if listed is None:
            return None
        # 已确认同会话的进程仍在表中时，无需依赖后续会话查询成功。
        confirmed_pids.update(pid for pid in listed if pid not in old_pids
                              and pid not in confirmed_pids and plat.same_session(pid) is True)
        return [pid for pid in listed if pid in confirmed_pids]

    def check_cancelled():
        if is_cancelled and is_cancelled():
            raise RestartError("SW_RESTART_CANCELLED", "已取消等待，启动请求已发出，未再次杀进程。"
                               "请稍后调用 solidworks_health_check 确认，勿重复重启。")

    def heartbeat():
        nonlocal attempt, new
        check_cancelled()
        attempt += 1
        if on_progress:
            on_progress(3 + attempt, 4 + attempt, f"等待 SolidWorks 注册到 ROT 并就绪（第 {attempt} 次）")
        check_cancelled()
        new = candidates()
        if confirmed_pids and new == [] and deadline > plat.clock():
            # 进程交接时可能短暂为空，枚举失败也不能作为退出证据。
            plat.sleep(min(0.25, max(0, deadline - plat.clock())))
            check_cancelled()
            new = candidates()
            if new == []:
                raise RestartError("SW_RESTART_PROCESS_EXITED", "新启动的 SLDWORKS.exe 在 COM 就绪前已退出。",
                                   {"new_pids": []})

    def wait_for(done: threading.Event, seconds: float):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if done.wait(min(POLL_INTERVAL_SECONDS, left)):
                break
            heartbeat()
        check_cancelled()

    while True:
        heartbeat()
        remaining = deadline - plat.clock()
        if remaining > 0:
            result = shared_probe().run(PROG_ID, _ready_pid, remaining, plat.get_active_object, wait_for=wait_for)
            if result.status == "ok":
                return result.value or (new[0] if new and len(new) == 1 else None)
            last_error = result.error or result.status
        remaining = deadline - plat.clock()
        if remaining <= 0:
            message = f"启动后 {timeout:.0f} 秒内 SolidWorks COM 尚未就绪（最后一次错误: {last_error}）。"
            if new:
                message += f"进程 {new} 仍在运行，可能仍在启动中，请稍后调用 solidworks_health_check 确认，勿重复重启。"
            raise RestartError("SW_RESTART_TIMEOUT", message,
                               {"new_pids": new, "timeout_seconds": timeout, "still_starting": bool(new),
                                "next_action": "solidworks_health_check"})
        # 最后一轮留出时间给探查，避免一觉睡到截止时间。
        interval = POLL_INTERVAL_SECONDS
        if remaining > interval / 2:
            interval = min(interval, max(remaining / 2, remaining - interval / 2))
        plat.sleep(min(interval, remaining))


def restart_solidworks(*, confirm: bool = False, force: bool = False, reason: str = "手动调用",
                       auto: bool = False, timeout_seconds: float | None = None,
                       only_pids: list[int] | None = None, unresponsive: bool = False,
                       preempt: bool = False,
                       on_progress: Progress | None = None,
                       is_cancelled: Cancelled | None = None,
                       rebuild_dirty_paths: list[str] | None = None,
                       before_kill: Callable[[list[int]], Mapping[str, Any] | None] | None = None,
                       on_kill_requested: Callable[[int], None] | None = None,
                       after_kill: Callable[[list[int]], Mapping[str, Any] | None] | None = None,
                       platform: Platform | None = None,
                       environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """@brief 重启 SolidWorks，返回结果字典（status 为 ok / blocked / error），预期内的失败不抛异常。

    流程：确认 → 读文档并拒绝未存盘 → 先确认 exe 可用 → 杀进程 → 启动 → 轮询 ROT。
    ``confirm`` 必须为 True；有进程但读不到文档、或有未存盘（含读不出是否未存盘）的文档时，没有 ``force`` 一律拒绝。
    ``only_pids`` 只杀这些进程（自动路径用来限定同会话的卡死进程）。
    自动路径（``auto``）若这时 COM 其实可达则不杀，返回 blocked。
    ``unresponsive``：目标是“已注册但无响应”的实例。读文档清单在探活开着（SW_MCP_PROBE_TIMEOUT 大于 0）时
    一律走带超时的探活线程，手动重启也一样：实例卡死时读不到清单，按“读不到”处理，需要 ``force``
    才杀；不会在本线程上无限阻塞并一直占着全局锁。探活关闭时回到旧的直接读取。
    ``preempt``（issue #69）：调用方没拿到全局锁、持锁线程卡在 COM 里时的抢占重启，要求 ``force``。
    只结束一个目标：``only_pids`` 里仍存活的那个（服务连过的 PID），没有就取唯一的同会话实例，
    多个同会话实例分不清时拒绝（SW_RESTART_PREEMPT_AMBIGUOUS）。文档清单一律走带超时的探活线程；
    读得到未存盘（含状态读不出）时即使有 ``force`` 也拒绝；读不到（卡死）才凭 ``force`` 继续，
    返回里 ``unsaved_check`` 为 ``unreadable``、``message`` 写明“无法确认未存盘文档”。
    文档清单读到的实例 PID 必须等于目标 PID，对不上按读不到处理（``unsaved_check: "unreadable"``）。
    ``rebuild_dirty_paths``（只用于抢占）：持锁的 review 开始前干净的文档路径（含装配体子件）；它们现在变脏
    只可能是 review 重建造成的，不算用户修改、不拦，返回里 ``review_dirty_documents`` 列出它们。
    review 前就脏的、快照里没有的（review 期间新开的）照样拦。
    ``before_kill(pids)`` 在杀进程前一刻调用，返回字典则放弃并返回 blocked（抢占用它复核持锁者没换）。
    ``after_kill(killed_pids)`` 在进程确认退出后、启动前调用（没有进程可杀时 killed_pids 为空，也调用），
    返回字典表示中止并作为失败结果的附加字段（抢占用它等持锁线程释放锁、拿到锁才拉起）。启动前若已有别的调用拉起了新实例，则不再重复启动。
    """
    plat = platform or Platform()
    log: list[str] = []
    log_path = plat.log_file()

    def note(level: int, message: str) -> None:
        logger.log(level, message)
        log.append(message)
        _append_log(log_path, message)

    def blocked(code: str, message: str, **extra: Any) -> dict[str, Any]:
        note(logging.WARNING, f"拒绝重启 [{code}] {message}")
        return {"status": "blocked", "error_code": code, "message": message, "restarted": False, "log": log, **extra}

    preempt_info: dict[str, Any] = {}  # 抢占路径上，杀进程后的失败返回也要带上“凭 force 强杀、未确认未存盘”

    def failed(code: str, message: str, **extra: Any) -> dict[str, Any]:
        note(logging.ERROR, f"重启失败 [{code}] {message}")
        return {"status": "error", "error_code": code, "message": message, "restarted": False, "log": log,
                **preempt_info, **extra}

    if not confirm:
        return blocked("SW_RESTART_CONFIRM_REQUIRED",
                       "重启会强制结束 SolidWorks 进程，未存盘的修改会丢失；确认后请传 confirm=true。")

    started = plat.clock()
    timeout = _timeout_seconds(timeout_seconds, environ)
    if is_cancelled and is_cancelled():
        return blocked("SW_RESTART_CANCELLED", "重启已取消，未结束进程。")
    if on_progress:
        on_progress(1, 5, "探活 SolidWorks 并检查未存盘文档")
    all_pids = plat.list_pids()
    if all_pids is None:
        return failed("SW_PROCESS_STATE_UNAVAILABLE", "无法枚举 SolidWorks 进程（非 Windows 或枚举失败），已放弃重启。")
    if preempt:
        if not force:
            return blocked("SW_RESTART_PREEMPT_FORCE_REQUIRED", "抢占重启（不拿锁结束进程）需要 force=true。")
        target = [pid for pid in (only_pids or []) if pid in all_pids]
        target_source = "last_connected" if target else "only_same_session"
        if not target:
            same = [pid for pid in all_pids if plat.same_session(pid) is True]
            if len(same) > 1:
                return blocked("SW_RESTART_PREEMPT_AMBIGUOUS",
                               f"同会话有多个 SLDWORKS 进程 {same}，分不清服务用的是哪个；请手动结束要重启的那个进程。")
            target = same
        pids = target
        untouched = [pid for pid in all_pids if pid not in pids]
    else:
        pids = [pid for pid in all_pids if only_pids is None or pid in only_pids]
        # 只动和服务同会话的实例；别的会话或会话读不到的实例列出来但不碰。
        untouched = [pid for pid in pids if plat.same_session(pid) is not True] if only_pids is None else []
        pids = [pid for pid in pids if pid not in untouched]
    if untouched:
        note(logging.WARNING, f"另有 SLDWORKS 进程 {untouched} 不在本服务所在会话（或会话读不到），不会被重启")

    documents = _snapshot_documents(plat, pids, timed=preempt or unresponsive or probe_timeout_seconds(environ) > 0)
    if preempt and documents["readable"]:
        # 文档清单来自 ROT 里的那个实例，必须确认它就是要杀的目标，否则按读不到处理。
        doc_pid = documents.get("process_id")
        if not (doc_pid in pids or (doc_pid is None and len(all_pids) == 1 and len(pids) == 1)):
            documents = {"readable": False, "com_reachable": documents.get("com_reachable", True), "documents": [],
                         "error": f"读不到目标 PID {pids} 的文档：ROT 里的实例是 PID {doc_pid}，不是目标"}
    if preempt:
        preempt_info.update({"preempted": True, "target_source": target_source,
                             "unsaved_check": "readable" if documents["readable"] else "unreadable"})
    docs = documents["documents"]
    dirty = [d for d in docs if d["dirty"]]
    unknown = [d for d in docs if d["dirty"] is None]
    allowed = {p.lower() for p in (rebuild_dirty_paths or []) if p} if preempt else set()
    review_dirty = [d for d in dirty if (d["path"] or "").lower() in allowed]
    if review_dirty:
        dirty = [d for d in dirty if d not in review_dirty]
        preempt_info["review_dirty_documents"] = review_dirty
        preempt_info["review_dirty_note"] = "这些文档的 dirty 是持锁的 review 重建造成的，review 开始前是干净的，没有用户修改"
    if auto and documents.get("com_reachable"):
        return blocked(NOT_RESPONDING_CODE if unresponsive else NOT_READY_CODE,
                       "重启前复核时 COM 可达（已能取到 SolidWorks 实例），不是卡死，未重启；请直接重试连接。",
                       documents_before=documents)
    if documents["readable"]:
        note(logging.WARNING, f"重启前打开文档 {len(docs)} 个，未存盘 {len(dirty)} 个: "
             f"{[d['title'] or d['path'] for d in dirty]}，未存盘状态不明 {len(unknown)} 个: "
             f"{[d['title'] or d['path'] for d in unknown]}；全部文档: {[d['title'] or d['path'] for d in docs]}")
        # 文档清单只覆盖 ROT 里的那一个实例；其余要被杀的进程按“读不到”处理。
        doc_pid = documents.get("process_id")
        uncovered = [pid for pid in pids if pid != doc_pid and not (doc_pid is None and len(pids) == 1)]
        if uncovered and not force:
            return blocked("SW_RESTART_DIRTY_UNKNOWN",
                           f"文档清单只覆盖 PID {doc_pid} 的实例，进程 {uncovered} 的未存盘状态读不到；"
                           "确认可丢弃后传 force=true。", uncovered_pids=uncovered, untouched_pids=untouched,
                           documents_before=documents)
        if (dirty or unknown) and (preempt or not force):
            return blocked("SW_RESTART_DIRTY_DOCUMENTS",
                           f"有 {len(dirty)} 个未存盘文档、{len(unknown)} 个未存盘状态读不出的文档；"
                           "先保存，或确认可丢弃后传 force=true。" if not preempt else
                           "抢占重启不会丢弃未存盘修改：先保存，或等持锁操作结束后用普通重启。",
                           dirty_documents=dirty, unknown_documents=unknown, untouched_pids=untouched,
                           documents_before=documents)
    else:
        note(logging.WARNING, f"重启前已打开文档和未存盘列表读不到（{documents.get('error')}）")
        if pids and not force:
            return blocked("SW_RESTART_DIRTY_UNKNOWN",
                           "读不到已打开文档，无法确认有没有未存盘修改；确认可丢弃后传 force=true。",
                           documents_before=documents)

    executable = plat.executable()  # 杀进程之前先确认能再起来
    if not executable:
        return failed("SW_RESTART_EXE_NOT_FOUND", "找不到 SLDWORKS.exe，未杀进程。", documents_before=documents)
    if '"' in executable:
        return failed("SW_RESTART_EXE_INVALID", f"SLDWORKS.exe 路径含引号，拒绝启动，未杀进程: {executable!r}",
                      documents_before=documents)
    note(logging.WARNING, f"重启 SolidWorks（{'自动' if auto else '手动'}）：原因={reason}；"
         f"进程 PID={pids}；exe={executable}；force={force}")

    def cancelled_before_launch():
        return failed("SW_RESTART_CANCELLED", "重启已取消，未启动新实例。", documents_before=documents)

    for index, pid in enumerate(pids):
        if on_progress:
            on_progress(2, 5, f"正在停止 SolidWorks 进程 {pid}")
        if is_cancelled and is_cancelled():
            return cancelled_before_launch()
        # 通知期间持锁者可能换人，最后核对通过后直接登记保护并终止进程。
        if index == 0 and before_kill is not None:
            stop = before_kill(list(pids))
            if stop:
                extra = dict(stop)
                return blocked(str(extra.pop("error_code", "SW_RESTART_BEFORE_KILL_REFUSED")),
                               str(extra.pop("message", "杀进程前的核对未通过，未结束进程")),
                               documents_before=documents, **extra)
        # 在 taskkill 前登记保护，覆盖系统调用尚未返回时其他请求接手的窗口。
        if on_kill_requested:
            on_kill_requested(pid)
        plat.kill(pid)
    deadline = plat.clock() + KILL_WAIT_SECONDS
    remaining = list(pids)
    while remaining and plat.clock() < deadline:
        if is_cancelled and is_cancelled():
            return cancelled_before_launch()
        if on_progress:
            on_progress(2, 5, f"等待旧进程 {remaining} 退出")
        listed = plat.list_pids()
        if listed is not None:  # 枚举失败不能当成“都退出了”
            remaining = [pid for pid in pids if pid in set(listed)]
        if remaining:
            plat.sleep(0.5)
    if remaining:
        return failed("SW_RESTART_KILL_FAILED", f"进程 {remaining} 在 {KILL_WAIT_SECONDS:.0f} 秒内没有退出，未启动新实例。",
                      killed_pids=[p for p in pids if p not in remaining], documents_before=documents)
    note(logging.INFO, f"已结束进程 {pids}，启动新实例")
    if shared_probe().abandon():  # 卡在旧实例上的探活线程不再有意义，换新线程服务新实例
        note(logging.INFO, "已丢弃卡在旧实例上的探活线程")
    if is_cancelled and is_cancelled():
        return cancelled_before_launch()
    if after_kill is not None:  # 没有进程可杀时也调：抢占方要先拿到锁才能拉起，避免和排队的请求各起一个实例
        stop = after_kill(list(pids))
        if stop:
            extra = dict(stop)
            return failed(str(extra.pop("error_code", "SW_RESTART_AFTER_KILL_FAILED")),
                          str(extra.pop("message", "结束进程后的收尾步骤失败")),
                          killed_pids=pids, documents_before=documents, **extra)

    if on_progress:
        on_progress(3, 5, "正在启动 SolidWorks")
    if is_cancelled and is_cancelled():
        return cancelled_before_launch()
    already = [pid for pid in (plat.list_pids() or []) if pid not in all_pids] if preempt else []
    try:
        if already:
            note(logging.INFO, f"已有别的调用拉起了新实例 {already}，不再重复启动")
        else:
            plat.launch(executable)
    except Exception as exc:
        code = exc.code if isinstance(exc, RestartError) else "SW_RESTART_LAUNCH_FAILED"
        return failed(code, f"旧进程 {pids} 已结束，但启动新实例失败: {exc}；需要手动启动 SolidWorks。",
                      killed_pids=pids, documents_before=documents)
    try:
        new_pid = _wait_for_active_object(plat, timeout, all_pids, on_progress=on_progress,
                                          is_cancelled=is_cancelled)
    except RestartError as exc:
        return failed(exc.code, exc.message, killed_pids=pids, documents_before=documents,
                      elapsed_seconds=round(plat.clock() - started, 1), **exc.details)
    memory = plat.memory_mb(new_pid) if new_pid else None
    elapsed = round(plat.clock() - started, 1)
    note(logging.WARNING, f"SolidWorks 已重启并注册到 COM：新 PID={new_pid}，内存={memory} MB，耗时 {elapsed} 秒")
    result: dict[str, Any] = {
        "status": "ok", "restarted": True, "auto_restarted": bool(auto), "reason": reason,
        "killed_pids": pids, "new_pid": new_pid, "memory_mb": memory, "elapsed_seconds": elapsed,
        "documents_before": documents, "executable": executable, "log": log, "log_file": log_path,
        "untouched_pids": untouched,
    }
    if auto:
        result["message"] = f"已自动重启 SolidWorks，原因：{reason}"
    if preempt:
        result["preempted"] = True
        result["unsaved_check"] = "readable" if documents["readable"] else "unreadable"
        if not documents["readable"]:
            result["message"] = "已抢占重启：无法确认未存盘文档（SolidWorks 无响应或读到的不是目标实例），按 force=true 强杀。"
        result["target_source"] = target_source
        result.update({k: v for k, v in preempt_info.items() if k.startswith("review_dirty")})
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
        self._previous: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> float | None:
        """@brief 允许则登记并返回 None；否则返回还需等待的秒数。"""
        with self._lock:
            now = self._clock()
            if self._last is not None and now - self._last < self.window_seconds:
                return self.window_seconds - (now - self._last)
            self._previous, self._last = self._last, now
            return None

    def refund(self) -> None:
        """@brief 退还最近一次登记（这次其实没有杀进程）。"""
        with self._lock:
            self._last = self._previous


_limiter = AutoRestartLimiter()


def hung_restart_seconds(environ: Mapping[str, str] | None = None) -> float:
    """@brief 已注册实例卡死多久才自动重启；SW_MCP_HUNG_RESTART_SECONDS 可改，默认 300 秒，0 表示首次判定就重启。"""
    raw = str((environ if environ is not None else os.environ).get(HUNG_RESTART_ENV, "")).strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_HUNG_RESTART_SECONDS
    except ValueError:
        return DEFAULT_HUNG_RESTART_SECONDS


class HangTracker:
    """已注册实例“持续卡死”的计时器，只在有工具调用进来、跑到 ``auto_restart`` 时才推进，没有后台定时器。

    第一次判定卡死时记下时刻；之后每次检查若仍满足卡死证据就继续计时，``reset`` 清零。进程集合变了
    （换了实例）或期间有过成功探活（``ok_count`` 变了）也清零：说明中途恢复过。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since: float | None = None
        self._pids: tuple[int, ...] = ()
        self._ok_count: int | None = None

    def reset(self) -> None:
        with self._lock:
            self._since, self._pids, self._ok_count = None, (), None

    def mark(self, pids: tuple[int, ...], ok_count: int, now: float) -> float:
        """@brief 登记一次“仍满足卡死证据”的检查，返回从第一次判定起已持续的秒数。"""
        with self._lock:
            if self._since is None or self._pids != pids or self._ok_count != ok_count:
                self._since, self._pids, self._ok_count = now, pids, ok_count
            return now - self._since


_hang_tracker = HangTracker()


def _stuck_evidence(states: list[str | None], age: float | None,
                    cpu: list[float | None] | None = None) -> tuple[str | None, str]:
    """@brief 由探测期间的主窗口状态和 CPU 时间判断单个进程：返回 (卡死证据或 None, 不满足时的说明)。

    CPU 时间在探测期内明显增长说明在干活（重建、打开大文件），不算卡死；CPU 读不到按“排除不了忙碌”处理。
    窗口持续 hung 也要过了加载保护期，避免杀掉正在加载插件的新实例。
    """
    known = [value for value in (cpu or []) if value is not None]
    if len(known) < 2:
        return None, "CPU 时间读不到，排除不了正在忙碌"
    if known[-1] - known[0] > AUTO_BUSY_CPU_SECONDS:
        return None, f"探测期内 CPU 时间增长 {known[-1] - known[0]:.1f} 秒，仍在干活（重建/打开文件等），不是卡死"
    loaded = age is not None and age >= AUTO_MIN_PROCESS_AGE_SECONDS
    age_text = "读不到" if age is None else f"仅 {age:.0f} 秒"
    if states and all(state == "hung" for state in states):
        if loaded:
            return "主窗口持续无响应（IsHungAppWindow）且 CPU 几乎不动", ""
        return None, f"主窗口无响应，但进程年龄{age_text}，可能仍在加载"
    if states and all(state == "none" for state in states):
        if loaded:
            return f"进程已运行 {age:.0f} 秒（超过 {AUTO_MIN_PROCESS_AGE_SECONDS:.0f} 秒加载保护期）仍没有主窗口，CPU 几乎不动", ""
        return None, f"没有主窗口，但进程年龄{age_text}，可能仍在加载"
    if any(state == "responsive" for state in states):
        return None, "主窗口能响应（不是卡死）"
    return None, "主窗口状态读不到或时好时坏，没有持续卡死的证据"


def auto_restart(original: BaseException, *, platform: Platform | None = None,
                 limiter: AutoRestartLimiter | None = None,
                 environ: Mapping[str, str] | None = None,
                 hang_tracker: HangTracker | None = None) -> dict[str, Any]:
    """@brief 进程在、COM 不可达（SW_INSTANCE_NOT_READY）或已注册但无响应（SW_INSTANCE_NOT_RESPONDING）时，
    仅在有卡死证据时自动重启。

    条件（全部满足才杀）：
    1. 只考虑和本服务进程同会话的 SLDWORKS.exe，其它会话的一律不碰；
    2. 探测 ``AUTO_PROBE_SECONDS`` 秒内 COM 始终不可用：NOT_READY 看 GetActiveObject 始终取不到，
       NOT_RESPONDING 看探活线程始终没恢复（取到或恢复就说明没卡死，报错不杀）；
    3. 每个同会话进程都有卡死证据：过了加载保护期，且主窗口持续 IsHungAppWindow 或始终没有主窗口，
       并且探测期内 CPU 时间几乎不增长（增长说明在重建/打开文件，不是卡死）。
    不满足时抛与触发错误同码的 RestartError，信息里写明为什么没重启，不占频率额度。
    无响应路径（实例在 ROT 里、用户可能正在用）要更谨慎：证据满足也先只报错，从第一次判定起要在后续检查里
    连续满足 ``SW_MCP_HUNG_RESTART_SECONDS``（默认 300 秒）才重启；期间任何一次探活成功、窗口有响应、
    CPU 在涨、没取到进程都清零。计时只在工具调用进来时推进，不会有后台定时器去杀进程。
    无响应路径读不到未存盘列表（实例卡着读不了）时同样照旧重启；读得到说明实例已恢复，不杀。
    读不到未存盘列表照 12-08 的决定仍重启，日志里写明。真机待验证：同会话/窗口判定在 318 上的表现。
    """
    plat = platform or Platform()
    log_path = plat.log_file()
    unresponsive = getattr(original, "code", None) == NOT_RESPONDING_CODE
    code = NOT_RESPONDING_CODE if unresponsive else NOT_READY_CODE
    tracker = hang_tracker or _hang_tracker

    def refuse(reasons: list[str]) -> RestartError:
        if unresponsive:
            tracker.reset()  # 没有（持续的）卡死证据：计时清零
        text = "；".join(reasons)
        if unresponsive:
            hint = ("SolidWorks 可能只是在忙（重建、打开大文件）或有弹框；请稍后重试或先调用 solidworks_recover，"
                    "确认已卡死且没有未存盘文档后可手动调用 solidworks_restart")
        else:
            hint = ("可能原因：服务与 SolidWorks 权限级别或会话不同导致 ROT 看不见、SolidWorks 仍在加载、有弹框；"
                    "可稍后重试或先调用 solidworks_recover")
        message = f"未自动重启（没有卡死证据）：{text}。{hint}。原错误: {original}"
        logger.warning(message)
        _append_log(log_path, message)
        return RestartError(code, message, {"reasons": reasons})

    def com_reachable() -> bool:
        if unresponsive:  # 不在本线程碰卡死的实例：只问探活线程那次卡住的调用恢复了没有
            return _probe(plat, None, AUTO_REPROBE_SECONDS).status == "ok"
        try:
            plat.get_active_object(PROG_ID)
        except Exception:
            return False
        return True

    pids = plat.list_pids()
    if pids is None:
        raise refuse(["无法枚举 SolidWorks 进程"])
    same = [pid for pid in pids if plat.same_session(pid) is True]
    other = [pid for pid in pids if pid not in same]
    if not same:
        raise refuse([f"SLDWORKS 进程 {other} 不在本服务所在会话（或会话读不到），不处理"])

    states: dict[int, list[str | None]] = {pid: [] for pid in same}
    cpu: dict[int, list[float | None]] = {pid: [] for pid in same}
    end = plat.clock() + AUTO_PROBE_SECONDS
    while True:
        if com_reachable():
            raise refuse(["探测期间 COM 已可达（能取到 SolidWorks 实例），不是卡死，请直接重试连接"])
        for pid in same:
            states[pid].append(plat.window_state(pid))
            cpu[pid].append(plat.cpu_seconds(pid))
        if plat.clock() >= end:
            break
        plat.sleep(AUTO_PROBE_INTERVAL_SECONDS)

    evidence: dict[int, str] = {}
    reasons = []
    for pid in same:
        found, why = _stuck_evidence(states[pid], plat.process_age(pid), cpu[pid])
        if found:
            evidence[pid] = found
        else:
            reasons.append(f"PID {pid}: {why}")
    if reasons:
        raise refuse(reasons)

    if unresponsive:
        required = hung_restart_seconds(environ)
        hung_for = tracker.mark(tuple(sorted(same)), shared_probe().ok_count, plat.clock())
        if hung_for < required:
            message = (f"SolidWorks 已注册但无响应，卡死证据已持续 {hung_for:.0f} 秒，需连续 {required:.0f} 秒才自动重启"
                       f"（只在工具调用时检查，没有后台定时器；期间探活成功、窗口有响应或 CPU 在涨都会清零）。"
                       f"可稍后重试、先调用 solidworks_recover，或确认没有未存盘文档后手动调用 solidworks_restart。原错误: {original}")
            logger.warning(message)
            _append_log(log_path, message)
            raise RestartError(code, message, {"reasons": [], "hung_seconds": round(hung_for, 1),
                                               "required_seconds": required})

    wait = (limiter or _limiter).acquire()
    if wait is not None:
        raise RestartError("SW_RESTART_RATE_LIMITED",
                           f"{AUTO_RESTART_WINDOW_SECONDS:.0f} 秒内已自动重启过一次，{wait:.0f} 秒后才可再次自动重启；"
                           f"不再重复以防循环。原错误: {original}")
    result = restart_solidworks(confirm=True, force=True, auto=True, only_pids=same, platform=plat, environ=environ,
                                unresponsive=unresponsive,
                                reason=f"connect 遇到 {code}，卡死证据 {evidence}: {original}")
    if unresponsive:
        tracker.reset()  # 已经处理过这次卡死，下一次从头计时
    if result["status"] == "blocked":
        (limiter or _limiter).refund()  # 复核时没有杀进程，不占额度
    if result["status"] != "ok":
        raise RestartError(result.get("error_code", "SW_RESTART_FAILED"), result.get("message", "自动重启失败"), result)
    return result


def connect_with_auto_restart(connect: Callable[[], Any], *, platform: Platform | None = None,
                              limiter: AutoRestartLimiter | None = None,
                              environ: Mapping[str, str] | None = None,
                              hang_tracker: HangTracker | None = None) -> tuple[Any, dict[str, Any] | None]:
    """@brief 调 connect；遇 SW_INSTANCE_NOT_READY / SW_INSTANCE_NOT_RESPONDING 且未关闭自动重启时重启后再连一次。

    返回 (connect 的结果, 自动重启信息或 None)。进程不存在时 connect 自己会启动，不走这里。
    """
    try:
        return connect(), None
    except Exception as exc:
        if getattr(exc, "code", None) not in AUTO_RECONNECT_CODES or not auto_restart_enabled(environ):
            raise
        info = auto_restart(exc, platform=platform, limiter=limiter, environ=environ, hang_tracker=hang_tracker)
    try:
        return connect(), info
    except Exception as exc:
        raise RestartError("SW_RESTART_CONNECT_FAILED", f"已自动重启 SolidWorks，但随后连接仍失败: {exc}",
                           {"auto_restart": info}) from exc
