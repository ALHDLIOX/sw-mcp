"""
SolidWorks 连接工具
提供连接到 SolidWorks 实例的各种方法
"""
import glob
import os
import tempfile
import time
import threading
from pathlib import Path
try:
    from .sw_file_load import SolidWorksDocumentOpenError, classify_sw_file_load_errors, classify_sw_file_load_warnings
except ImportError:
    from sw_file_load import SolidWorksDocumentOpenError, classify_sw_file_load_errors, classify_sw_file_load_warnings

try:
    from .sw_preflight import ensure_solidworks_installed, import_com_dependencies
except ImportError:
    from sw_preflight import ensure_solidworks_installed, import_com_dependencies

pythoncom, win32com_client, VARIANT = import_com_dependencies()
try:
    from . import sw_documents
except ImportError:
    import sw_documents
try:
    from .sw_process import solidworks_processes
except ImportError:
    from sw_process import solidworks_processes
try:
    from .sw_probe import probe_instance, probe_timeout_seconds
except ImportError:
    from sw_probe import probe_instance, probe_timeout_seconds
try:
    from . import sw_restart
except ImportError:
    import sw_restart


DOC_TYPE_MAP = {
    "part": 1,
    "prt": 1,
    "sldprt": 1,
    "assembly": 2,
    "asm": 2,
    "sldasm": 2,
    "drawing": 3,
    "drw": 3,
    "slddrw": 3,
}

DOC_TYPE_LABELS = {
    "part": "零件",
    "assembly": "装配体",
    "drawing": "工程图",
}

DEFAULT_TEMPLATE_PREFS = {
    "part": 8,       # swUserPreferenceStringValue_e.swDefaultTemplatePart
    "assembly": 9,   # swUserPreferenceStringValue_e.swDefaultTemplateAssembly
    "drawing": 10,   # swUserPreferenceStringValue_e.swDefaultTemplateDrawing
}

SW_ALWAYS_USE_DEFAULT_TEMPLATES = 111

# Keep automation-started applications alive between MCP calls. COM proxies must
# stay in their owning apartment, so this cache is local to the calling thread.
_connection_state = threading.local()
# 服务最近一次连上的 SolidWorks 进程号（跨线程可读；_connection_state 是线程本地的）。
# solidworks_restart 抢占时只结束这个 PID，不误杀别的实例。
last_connected_pid = None


class SolidWorksConnectionError(RuntimeError):
    """带阶段和错误码的 SolidWorks 连接错误。"""

    def __init__(self, code, stage, message):
        self.code = code
        self.stage = stage
        super().__init__(f"[{code}] {stage}: {message}")


class _LaunchGuard:
    """跨进程启动互斥；Windows 使用命名 Mutex，其它平台使用独占锁文件。"""

    def __init__(self, name="CADStudio.SolidWorks.Launch"):
        self.name = name
        self.handle = None
        self.path = Path(tempfile.gettempdir()) / "cad-studio-solidworks-launch.lock"
        self._owns_file = False

    def __enter__(self):
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            from ctypes import wintypes
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.handle = kernel32.CreateMutexW(None, False, self.name)
            if not self.handle:
                raise SolidWorksConnectionError("SW_MUTEX", "locking", "无法创建 SolidWorks 启动互斥锁")
            wait_result = kernel32.WaitForSingleObject(self.handle, 15000)
            if wait_result not in (0, 0x80):
                kernel32.CloseHandle(self.handle)
                self.handle = None
                raise SolidWorksConnectionError("SW_MUTEX_TIMEOUT", "locking", "等待其它启动任务超时")
            return self

        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            self._owns_file = True
        except FileExistsError as exc:
            try:
                stale_pid = int(self.path.read_text(encoding="ascii").strip())
                os.kill(stale_pid, 0)
            except (ProcessLookupError, ValueError):
                self.path.unlink(missing_ok=True)
                return self.__enter__()
            raise SolidWorksConnectionError("SW_MUTEX_BUSY", "locking", "已有 SolidWorks 启动任务") from exc
        return self

    def __exit__(self, *_):
        if os.name == "nt" and self.handle:
            import ctypes

            ctypes.windll.kernel32.ReleaseMutex(self.handle)
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None
        elif self._owns_file:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            self._owns_file = False


_MEMBER_UNSET = object()


def get_com_member(obj, attr_name, *args, default=_MEMBER_UNSET):
    """
    兼容 pywin32 中“同一成员在不同环境下可能是属性也可能是方法”的情况。

    参数:
        obj: COM 对象
        attr_name: 成员名称
        *args: 当成员可调用时传入的参数
        default: 当成员不存在时返回的值；未提供则按旧行为抛出 AttributeError

    返回:
        成员值或调用结果；成员缺失且提供了 default 时返回 default
    """
    try:
        member = getattr(obj, attr_name)
    except AttributeError:
        if default is not _MEMBER_UNSET:
            return default
        raise
    if args:
        return member(*args)
    try:
        return member() if callable(member) else member
    except Exception as exc:
        message = str(exc)
        if "-2147352573" in message or "找不到成员" in message or "Member not found" in message:
            return member
        raise


def _signature_mismatch(exc):
    """只对参数类型、个数和必填参数错误尝试 makepy 签名。"""
    if isinstance(exc, TypeError):
        return True
    code = getattr(exc, "hresult", None)
    return isinstance(code, int) and (code & 0xFFFFFFFF) in {
        0x80020005,  # DISP_E_TYPEMISMATCH
        0x8002000E,  # DISP_E_BADPARAMCOUNT
        0x8002000F,  # DISP_E_PARAMNOTOPTIONAL
    }


def read_com_outputs(obj, method, inputs, *outputs, default=_MEMBER_UNSET):
    """读取只读 COM 方法的 BYREF 输出，兼容 makepy 的返回元组。"""
    ole = getattr(obj, "_oleobj_", None)
    try:
        proxy = win32com_client.dynamic.DumbDispatch(ole) if ole is not None else obj
        member = getattr(proxy, method, _MEMBER_UNSET)
        if member is _MEMBER_UNSET:
            if default is _MEMBER_UNSET:
                raise AttributeError(method)
            return default
        result = member(*inputs, *outputs)
    except Exception as exc:
        if not _signature_mismatch(exc):
            raise
        result = getattr(obj, method)(*inputs)
        if not isinstance(result, tuple):
            raise
    if isinstance(result, tuple):
        if len(result) != len(outputs) + 1:
            raise ValueError(f"{method} 返回值数量异常")
        return result
    return (result, *(output.value for output in outputs))


def read_property_outputs(manager, name, variant=VARIANT):
    """读取 Get6 的状态、原值、解析值及两个标志。"""
    return read_com_outputs(
        manager, "Get6", (name, False),
        variant(pythoncom.VT_BYREF | pythoncom.VT_BSTR, ""),
        variant(pythoncom.VT_BYREF | pythoncom.VT_BSTR, ""),
        variant(pythoncom.VT_BYREF | pythoncom.VT_BOOL, False),
        variant(pythoncom.VT_BYREF | pythoncom.VT_BOOL, False),
    )


def safe_get_com_member(obj, attr_name, *args):
    """
    读取 COM 成员，兼容 pywin32 中伪可调用属性。

    保留该别名便于其它模块表达“安全读取”的意图；核心逻辑统一在 get_com_member。
    """
    return get_com_member(obj, attr_name, *args)


def create_empty_dispatch_variant():
    """创建可传给 COM 接口的空 Dispatch 参数。"""
    return VARIANT(pythoncom.VT_DISPATCH, None)


def normalize_doc_type(doc_type):
    """
    规范化文档类型名称。

    参数:
        doc_type: "part"、"assembly"、"drawing" 或常见缩写/扩展名

    返回:
        (name, enum_value) 元组
    """
    key = str(doc_type).strip().lower().lstrip(".")
    enum_value = DOC_TYPE_MAP.get(key)
    if enum_value is None:
        raise ValueError(f"未知文档类型: {doc_type}")

    name_map = {1: "part", 2: "assembly", 3: "drawing"}
    return name_map[enum_value], enum_value


def _expand_path(file_path):
    """展开用户目录和环境变量，并返回绝对路径。"""
    return os.path.abspath(os.path.expandvars(os.path.expanduser(file_path)))


def _ensure_parent_dir(file_path):
    """确保输出文件的父目录存在。"""
    parent = os.path.dirname(_expand_path(file_path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _prog_id_for_version(version):
    """返回 SolidWorks 年份对应的 ProgID。"""
    if version is None:
        return "SldWorks.Application"
    try:
        year = int(version)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"SolidWorks 版本必须是年份，例如 2024: {version}") from exc
    if year < 2010 or year > 2035:
        raise ValueError(f"不支持的 SolidWorks 版本年份: {year}")
    return f"SldWorks.Application.{(year - 2000) + 8}"


def _read_active_document(sw):
    """读取活动文档，兼容 COM 属性/方法差异。"""
    try:
        return get_com_member(sw, "ActiveDoc", default=None)
    except Exception:
        return None


def _wait_until_ready(sw, timeout_seconds):
    """等待 COM 服务器可读，避免固定 sleep 导致 UI 假死。"""
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    last_error = None
    while time.monotonic() < deadline:
        try:
            get_com_member(sw, "RevisionNumber")
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.1)
    raise SolidWorksConnectionError(
        "SW_START_TIMEOUT", "ready", f"SolidWorks 启动超时（{timeout_seconds:.1f}s）: {last_error or 'COM 未就绪'}"
    )


def close_owned_solidworks(sw, started_by_cad_studio, expected_pid=None):
    """只退出由当前 CAD Studio 会话启动的 SolidWorks 实例。"""
    if not started_by_cad_studio:
        return False
    if expected_pid is not None:
        try:
            if int(get_com_member(sw, "GetProcessID")) != int(expected_pid):
                return False
        except Exception:
            return False
    for member_name in ("ExitApp", "Quit"):
        try:
            member = getattr(sw, member_name)
            member() if callable(member) else None
            return True
        except Exception:
            continue
    return False


def _attach_existing_with_pid_check(before, requested_version):
    """仅用于明确启用的构造器附着回退，不取得未知进程的退出所有权。"""
    if not before or any(year is None for year in before.values()):
        raise SolidWorksConnectionError("SW_FALLBACK_IDENTITY_UNKNOWN", "attach", "既有实例版本不明，拒绝附着回退")
    candidates = {pid: year for pid, year in before.items()
                  if requested_version is None or year == int(requested_version)}
    if len(candidates) != 1:
        raise SolidWorksConnectionError("SW_FALLBACK_AMBIGUOUS", "attach", "目标版本实例不唯一，拒绝附着回退")
    expected_pid, expected_year = next(iter(candidates.items()))
    candidate = win32com_client.Dispatch(_prog_id_for_version(expected_year))
    actual_pid = int(get_com_member(candidate, "GetProcessID"))
    if actual_pid != expected_pid:
        raise SolidWorksConnectionError("SW_FALLBACK_PID_MISMATCH", "attach", "构造器未返回目标既有实例；停止操作且不退出身份不符的进程，请检查实例清单")
    if get_sw_version(candidate)["year"] != expected_year:
        raise SolidWorksConnectionError("SW_FALLBACK_VERSION_MISMATCH", "attach", "附着实例版本不符，停止操作")
    after = solidworks_processes()
    if after != before:
        raise SolidWorksConnectionError("SW_FALLBACK_PROCESS_CHANGED", "attach", "附着前后CAD实例清单变化，停止操作")
    return candidate


def ensure_instance_responsive(prog_id):
    """
    连接前探活：已注册的实例对 COM 调用没有响应时快速失败，而不是无限阻塞（issue #56）。

    探活在后台线程里取实例并读 RevisionNumber，超时（SW_MCP_PROBE_TIMEOUT，默认 12 秒）就抛
    SW_INSTANCE_NOT_RESPONDING。没取到实例或调用本身报错不算卡死，照原有流程继续（启动、
    SW_INSTANCE_NOT_READY 等）。每次连接检查都探，缓存的连接也不例外。
    """
    result = probe_instance(prog_id, get_active_object=lambda name: win32com_client.GetActiveObject(name))
    if result.status != "timeout":
        return
    raise SolidWorksConnectionError(
        "SW_INSTANCE_NOT_RESPONDING", "probe",
        f"SolidWorks 已注册但 {probe_timeout_seconds():.0f} 秒内没有响应（探活已卡住 {result.stuck_seconds:.0f} 秒）。"
        "可能在忙（重建、打开大文件、有弹框）或已卡死；请稍后重试，仍无响应时确认没有未存盘文档后调用 solidworks_restart。",
    )


def _exe_file_year(path):
    """读 SLDWORKS.exe 文件版本主号换算年份（32→2024）；读不到返回 None。真机待验证：318 上的文件版本号。"""
    try:
        import win32api

        major = win32api.GetFileVersionInfo(str(path), "\\")["FileVersionMS"] >> 16
    except Exception:
        return None
    if 2000 <= major <= 2035:
        return major
    return major + 1992 if 18 <= major <= 43 else None


def _executable_for_year(year, read_year=_exe_file_year):
    """
    指定年份的 SLDWORKS.exe 路径；没有返回 None。

    先按安装发现里的年份匹配；发现不出年份的（默认安装路径里没有年份，来源是 common-path / 注册表）
    再读 exe 的文件版本主号换算。
    """
    try:
        from .cad_installation import discover_installations
    except ImportError:
        from cad_installation import discover_installations
    year = int(year)
    unknown = []
    for item in discover_installations("solidworks"):
        path = item.get("executable")
        if not path:
            continue
        if str(item.get("version")) == str(year):
            return str(path)
        if not item.get("version"):
            unknown.append(str(path))
    for path in unknown:
        if read_year(path) == year:
            return path
    return None


def _launch_platform(version):
    """按可执行文件拉起实例用的系统调用集合（启动方式、超时与 sw_restart 一致）；测试整体替换。"""
    executable = sw_restart._default_executable if version is None else (lambda: _executable_for_year(version))
    return sw_restart.Platform(executable=executable,
                               get_active_object=lambda name: win32com_client.GetActiveObject(name))


# 服务端用它把“正在启动 SolidWorks，最长约 N 秒”写进锁状态，别的诊断工具据此不建议杀进程。
launch_notifier = None


def _notify_launch(message):
    if launch_notifier is not None:
        try:
            launch_notifier(message)
        except Exception:
            pass


class _LaunchAnnouncement:
    """冷启动期间的通知：send 发出提示，退出时（成功或失败）发 None 让服务端恢复原来的 operation。"""

    def __init__(self):
        self.sent = False

    def __enter__(self):
        return self

    def send(self, message):
        self.sent = True
        _notify_launch(message)

    def __exit__(self, *exc_info):
        if self.sent:
            _notify_launch(None)
        return False


# 这些失败发生在任何进程启动之前，退回 Dispatch 不会重复拉起。
_NOTHING_STARTED_CODES = {"SW_LAUNCH_EXE_NOT_FOUND", "SW_RESTART_EXE_INVALID", "SW_RESTART_BREAKAWAY_DENIED"}


def _dispatch_fallback_warning(cause):
    return (
        f"{cause}，还没有启动任何进程，已改用 COM 激活（Dispatch）拉起 SolidWorks：该实例带 -Embedding 启动，不在 ROT 里，"
        "其它进程、服务重启后的首次连接和 solidworks_restart 读文档清单都连不上它（issue #61）；"
        "只有当前服务进程缓存的连接可用。请解决上述原因后，用 solidworks_restart(confirm=true) 重新拉起。"
    )


def _start_solidworks(prog_id, version, warnings, platform):
    """
    没有可连接的实例时拉起 SolidWorks，返回 (sw, 启动方式)。

    默认按可执行文件启动并等它注册进 ROT 后 GetActiveObject 附着（与 sw_restart 一致），
    这样的实例其它进程也连得上。启动前就失败的三种情况（找不到对应年份的 SLDWORKS.exe、路径含引号、
    服务所在 Job 不允许 breakaway）还没有任何进程，退回 Dispatch 兜底不会重复拉起，服务仍可用，
    并把原因和“不在 ROT 里”的后果写进 warnings；进程已经起来（等 ROT 超时）或启动任务失败则一律报错，
    不再用 Dispatch 兜底（进程可能仍在加载，再 Dispatch 会重复拉起）。
    """
    try:
        return sw_restart.launch_solidworks(prog_id, platform=platform), "executable"
    except sw_restart.RestartError as exc:
        if exc.code not in _NOTHING_STARTED_CODES:
            raise SolidWorksConnectionError(exc.code, "launch", exc.message) from exc
        if exc.code == "SW_LAUNCH_EXE_NOT_FOUND":
            cause = "未找到 SLDWORKS.exe" if version is None else f"未找到 SolidWorks {int(version)} 的 SLDWORKS.exe"
        else:
            cause = exc.message.rstrip("。")
    warnings.append(_dispatch_fallback_warning(cause))
    return win32com_client.Dispatch(prog_id), "dispatch"


def connect_solidworks(version=None, wait_seconds=5, visible=True, return_metadata=False):
    """
    连接到 SolidWorks 实例。

    参数:
        version: SolidWorks 版本年份（如 2024），None 则自动检测
        wait_seconds: 启动新实例后等待秒数
        visible: 启动新实例后是否显示窗口

    返回:
        (sw, model) 元组，model 可能为 None（无打开的文档时）

    SW_ATTACH_EXISTING_DISPATCH=1 允许 ROT 不可用时尝试经 PID/版本核对的附着；
    默认禁用，因为构造器在部分环境可能启动新实例。
    """
    ensure_solidworks_installed()
    prog_id = _prog_id_for_version(version)
    ensure_instance_responsive(prog_id)
    sw = None
    launched_here = False
    started = False
    ready_seconds = wait_seconds
    warnings = []
    launch_method = None

    cached = getattr(_connection_state, "application", None)
    if cached is not None:
        try:
            actual = get_sw_version(cached)
            pid = int(get_com_member(cached, "GetProcessID"))
            processes = solidworks_processes()
            if processes is not None and pid in processes and (version is None or actual["year"] == int(version)):
                model = _read_active_document(cached)
                _remember_pid(pid)
                metadata = {
                    "prog_id": prog_id, "requested_version": int(version) if version is not None else None,
                    "started_by_cad_studio": False, "actual_version": actual["year"],
                    "actual_revision": actual["revision"], "process_id": pid,
                }
                return (cached, model, metadata) if return_metadata else (cached, model)
        except Exception:
            pass
        _connection_state.application = None

    # 启动和附着共享同一把互斥锁，避免多个 worker 同时拉起实例。
    with _LaunchGuard(), _LaunchAnnouncement() as announcement:
        before = solidworks_processes()
        try:
            sw = win32com_client.GetActiveObject(prog_id)
            print(f"已连接到运行中的 SolidWorks 实例（ProgID: {prog_id}）")
        except Exception as attach_error:
            try:
                if before is None:
                    raise SolidWorksConnectionError("SW_PROCESS_STATE_UNAVAILABLE", "attach", "无法读取 CAD 进程状态，已阻止不确定的启动")
                if before and (version is None or any(year is None or year == int(version) for year in before.values())):
                    # ROT 尚未注册时等待已有实例，禁止重复 Dispatch 启动同版本。
                    deadline = time.monotonic() + max(.1, float(wait_seconds))
                    while time.monotonic() < deadline:
                        try:
                            sw = win32com_client.GetActiveObject(prog_id)
                            break
                        except Exception:
                            time.sleep(.1)
                    if sw is None:
                        if os.environ.get("SW_ATTACH_EXISTING_DISPATCH") == "1":
                            sw = _attach_existing_with_pid_check(before, version)
                        else:
                            raise SolidWorksConnectionError("SW_INSTANCE_NOT_READY", "attach", "已有实例尚不可连接，已阻止重复启动")
                if sw is None:
                    platform = _launch_platform(version)
                    start_timeout = sw_restart.start_timeout_seconds()
                    announcement.send(f"正在启动 SolidWorks，最长约 {int(start_timeout + float(wait_seconds))} 秒（加载中，请勿结束进程）")
                    launch_began = platform.clock()
                    sw, launch_method = _start_solidworks(prog_id, version, warnings, platform)
                    started = True
                    if launch_method == "executable":
                        # 刚按可执行文件启动：ROT 里能取到不等于已加载完；就绪等待只用同一个启动期限剩下的时间，不重新计时。
                        remaining = start_timeout - (platform.clock() - launch_began)
                        ready_seconds = max(float(wait_seconds), remaining)
                    try:
                        pid = int(get_com_member(sw, "GetProcessID"))
                        launched_here = before is not None and pid > 0 and pid not in before
                    except Exception:
                        launched_here = False
                # visible 只适用于本轮新启动的实例，附着不得改变用户窗口。
                if launched_here:
                    try:
                        sw.Visible = visible
                    except Exception:
                        pass
                print(f"已连接 SolidWorks（ProgID: {prog_id}）")
                _wait_until_ready(sw, ready_seconds)
            except SolidWorksConnectionError as error:
                # 刚按可执行文件启动、只是还没加载完的实例不退出：稍后重试连接即可（与 SW_LAUNCH_TIMEOUT 一致）。
                if not (launch_method == "executable" and error.code == "SW_START_TIMEOUT"):
                    close_owned_solidworks(sw, launched_here)
                raise
            except Exception as launch_error:
                close_owned_solidworks(sw, launched_here)
                raise SolidWorksConnectionError(
                    "SW_LAUNCH_FAILED", "launch", f"无法启动 {prog_id}: {launch_error}; attach={attach_error}"
                ) from launch_error

        _wait_until_ready(sw, ready_seconds)
        if started and before is not None:
            pid = int(get_com_member(sw, "GetProcessID"))
            launched_here = pid > 0 and pid not in before
        actual = get_sw_version(sw)
        if version is not None and actual["year"] != int(version):
            close_owned_solidworks(sw, launched_here)
            raise SolidWorksConnectionError("SW_VERSION_MISMATCH", "verify", f"请求 {version}，实际连接 {actual['year']}")

    if sw is None:
        raise SolidWorksConnectionError("SW_NO_INSTANCE", "connect", "未获得 SolidWorks COM 实例")

    model = _read_active_document(sw)
    if model:
        doc_types = {1: "零件", 2: "装配体", 3: "工程图"}
        doc_type = get_com_member(model, "GetType")
        title = get_com_member(model, "GetTitle")
        print(f"当前文档: {title} (类型: {doc_types.get(doc_type, '未知')})")
    else:
        print("当前没有打开的文档")

    metadata = {
        "prog_id": prog_id,
        "requested_version": int(version) if version is not None else None,
        "started_by_cad_studio": launched_here,
        "actual_version": actual["year"],
        "actual_revision": actual["revision"],
        "process_id": get_com_member(sw, "GetProcessID", default=None),
    }
    if launch_method:
        metadata["launch_method"] = launch_method
    if warnings:
        metadata["warnings"] = warnings
    _connection_state.application = sw
    _remember_pid(metadata.get("process_id"))
    return (sw, model, metadata) if return_metadata else (sw, model)


def _remember_pid(pid) -> None:
    """记下最近连上的 SLDWORKS 进程号；读不到就清空（抢占时退回“唯一同会话实例”）。"""
    global last_connected_pid
    try:
        last_connected_pid = int(pid) if pid else None
    except (TypeError, ValueError):
        last_connected_pid = None  # 读不到就清掉，不让旧 PID 被当成目标


def get_sw_version(sw):
    """获取 SolidWorks 版本信息。"""
    rev = get_com_member(sw, "RevisionNumber")
    major = int(rev.split(".")[0])
    year = major - 8 + 2000
    return {"revision": rev, "year": year, "major": major}


def find_template(sw, doc_type="part"):
    """
    自动查找 SolidWorks 文档模板。

    参数:
        sw: SolidWorks 应用对象
        doc_type: "part" | "assembly" | "drawing"

    返回:
        模板文件路径字符串
    """
    doc_type, _ = normalize_doc_type(doc_type)

    type_map = {
        "part": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["part"]), "*.prtdot"),
        "assembly": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["assembly"]), "*.asmdot"),
        "drawing": (sw.GetUserPreferenceStringValue(DEFAULT_TEMPLATE_PREFS["drawing"]), "*.drwdot"),
    }

    default_path, pattern = type_map.get(doc_type, type_map["part"])
    if default_path:
        for candidate_root in str(default_path).split(";"):
            candidate_root = _expand_path(candidate_root.strip().strip('"'))
            if not candidate_root:
                continue

            if os.path.isfile(candidate_root):
                return candidate_root

            if os.path.isdir(candidate_root):
                matches = glob.glob(os.path.join(candidate_root, pattern))
                if matches:
                    return matches[0]

    search_dirs = [
        r"C:\ProgramData\SolidWorks\SOLIDWORKS *\templates",
        r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\chinese-simplified",
        r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\lang\english",
    ]
    for search_dir in search_dirs:
        matches = glob.glob(os.path.join(os.path.expandvars(search_dir), pattern))
        if matches:
            return matches[0]

    raise FileNotFoundError(f"无法找到 {doc_type} 模板文件，请手动指定路径")


def ensure_default_templates(sw):
    """
    @brief 配置默认模板并关闭新建文件模板选择提示。
    @param sw SolidWorks 应用对象。
    @return 字典，包含已确认的默认模板路径。
    """
    templates = {}
    for doc_type, preference in DEFAULT_TEMPLATE_PREFS.items():
        template_path = find_template(sw, doc_type)
        templates[doc_type] = template_path
        current_path = str(sw.GetUserPreferenceStringValue(preference) or "")
        if _expand_path(current_path) != _expand_path(template_path):
            sw.SetUserPreferenceStringValue(preference, template_path)
    try:
        sw.SetUserPreferenceToggle(SW_ALWAYS_USE_DEFAULT_TEMPLATES, True)
    except Exception as exc:
        print(f"提示: 无法设置始终使用默认模板: {exc}")
    return templates


def snapshot_open_documents(sw, *, strict=False):
    """
    快照当前已打开的文档标题集合。

    ISldWorks.GetDocuments 返回当前会话全部打开文档；部分版本在无文档时返回
    None 而非空数组。标题是判定"新建结果"的稳定标识，因为 NewDocument 成功后
    新文档尚未保存，GetPathName 为空字符串，无法用路径区分。
    """
    titles = set()
    try:
        documents = get_com_member(sw, "GetDocuments")
    except Exception as error:
        if strict:
            raise SolidWorksConnectionError("SW_DOCUMENT_STATE_UNAVAILABLE", "documents", "无法读取打开文档清单，已阻止新建") from error
        return titles
    for document in documents or ():
        try:
            titles.add(str(get_com_member(document, "GetTitle")))
        except Exception as error:
            if strict:
                raise SolidWorksConnectionError("SW_DOCUMENT_STATE_UNAVAILABLE", "documents", "无法确认已有文档身份，已阻止新建") from error
            continue
    return titles


def document_budget():
    """@brief 读取会话文档预算；默认 8 个顶层文档。"""
    try:
        return max(1, int(os.environ.get("SW_MAX_DOCUMENTS", "8")))
    except (TypeError, ValueError):
        return 8


def _normalized_path(value):
    try:
        text = str(value or "").strip()
    except Exception:
        return ""
    return os.path.normcase(os.path.abspath(text)) if text else ""


def _collect_component_paths(assembly, collected):
    """@brief 递归收集装配体引用的全部组件路径，用于区分顶层文档。"""
    try:
        components = get_com_member(assembly, "GetComponents", False) or ()
    except Exception:
        return
    for component in components:
        try:
            collected.add(_normalized_path(get_com_member(component, "GetPathName")))
            child = get_com_member(component, "GetModelDoc2")
            if child is not None and int(get_com_member(child, "GetType")) == 2:
                _collect_component_paths(child, collected)
        except Exception:
            continue


def top_level_documents(sw):
    """
    @brief 返回用户真正打开的顶层文档，排除装配体组件。

    组件随装配体加载，把它们计入预算会阻止正常的多零件工程；预算只应约束
    用户显式打开的顶层项目文档。
    """
    documents = list(get_com_member(sw, "GetDocuments") or ())
    component_paths = set()
    for document in documents:
        try:
            if int(get_com_member(document, "GetType")) == 2:
                _collect_component_paths(document, component_paths)
        except Exception:
            continue
    top_level = []
    for document in documents:
        path = _normalized_path(get_com_member(document, "GetPathName"))
        if path and path in component_paths:
            continue
        top_level.append(document)
    return top_level


def count_top_level_documents(sw):
    """@brief 顶层文档数量；读取失败时回退为全部文档数量。"""
    try:
        return len(top_level_documents(sw))
    except Exception:
        try:
            return len(get_com_member(sw, "GetDocuments") or ())
        except Exception:
            return 0


def _find_new_document(sw, preexisting_titles):
    """
    在新建文档后定位真正的新文档。

    只返回标题不在 preexisting_titles 中的文档。绝不回退到裸 ActiveDoc：
    当 NewDocument 失败或返回 None 时，ActiveDoc 可能是用户先前打开的另一个
    文档，把它当作新建结果会让后续所有特征静默画到错误的文档上。
    """
    try:
        documents = get_com_member(sw, "GetDocuments")
    except Exception:
        return None
    for document in documents or ():
        try:
            title = str(get_com_member(document, "GetTitle"))
        except Exception:
            continue
        if title and title not in preexisting_titles:
            return document
    return None


def new_document(sw, doc_type="part", template_path=None, *, max_documents=None):
    """
    创建新文档。

    参数:
        sw: SolidWorks 应用对象
        doc_type: "part" | "assembly" | "drawing"
        template_path: 模板路径，None 则自动查找

    返回:
        新建的 IModelDoc2 对象

    异常:
        RuntimeError: 无法创建文档。此前的实现会在 NewDocument 返回 None 时
            盲取 sw.ActiveDoc，可能把用户已打开的文档误判为新建结果；现在改为
            按文档标题差集定位，定位不到就显式报错。
    """
    doc_type, _ = normalize_doc_type(doc_type)
    if not template_path:
        template_path = find_template(sw, doc_type)
    else:
        template_path = _expand_path(template_path)

    preexisting_titles = snapshot_open_documents(sw, strict=True)
    budget = int(max_documents if max_documents is not None else document_budget())
    if budget < 1 or count_top_level_documents(sw) >= budget:
        raise SolidWorksConnectionError("SW_DOCUMENT_BUDGET", "new_document", f"顶层文档数已达预算 {budget}；请保存并关闭本轮文档（装配体组件不计入预算）")

    model = sw.NewDocument(template_path, 0, 0, 0)
    if model is not None:
        # 正常路径：NewDocument 直接返回文档。仍需确认它确实是新文档，
        # 避免个别版本返回陈旧引用。
        try:
            if str(get_com_member(model, "GetTitle")) in preexisting_titles:
                model = None
        except Exception:
            pass

    if model is None:
        # 退化路径：NewDocument 返回 None 时，按标题差集轮询新文档。
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            model = _find_new_document(sw, preexisting_titles)
            if model is not None:
                break
            time.sleep(0.25)

    if model is None:
        raise RuntimeError(
            f"创建{DOC_TYPE_LABELS.get(doc_type, doc_type)}文档失败：SolidWorks 未返回新文档。"
            f"请确认模板可用（{template_path}）且未弹出模态对话框阻塞自动化。"
        )

    print(f"已创建新{DOC_TYPE_LABELS.get(doc_type, doc_type)}文档")
    return model


def open_document(sw, file_path, read_only=False, silent=False, raise_on_error=False, configure_import=None,
                  state=None, allow_title_conflict=False):
    """
    打开已有文档。

    参数:
        sw: SolidWorks 应用对象
        file_path: 文件完整路径
        read_only: 是否以只读模式打开
        silent: 是否静默打开
        raise_on_error: 打开失败时是否抛出异常
        configure_import: 可选回调，仅外来 CAD 文件用：LoadFile4 前拿到导入数据对象，可改其属性
        allow_title_conflict: 仅外来 CAD 文件用。默认导入前检查标题重名并抛 DocumentTitleConflictError；
            只有读完立刻改名关掉临时文档的内部流程传 True
        state: 可选字典，成功时写入 reused（复用了已打开文档）和 active（回读确认是活动文档）、load_warnings 和 needs_rebuild

    返回:
        IModelDoc2 对象；返回的文档一定是活动文档，切不过去时抛 ActivationMismatchError（不受 raise_on_error 影响）
    """
    file_path = _expand_path(file_path)
    if not os.path.exists(file_path):
        message = f"文件不存在: {file_path}"
        if raise_on_error:
            raise FileNotFoundError(message)
        print(message)
        return None

    # 装配体会把组件文档加载到当前会话；再次 OpenDoc6 可能返回
    # swFileWithSameTitleAlreadyOpen。复用同一路径对象也能保留文档所有权。
    try:
        existing_model = sw.GetOpenDocumentByName(file_path)
    except Exception:
        existing_model = None
    if existing_model is not None:
        sw_documents.ensure_active(sw, existing_model)
        if state is not None:
            state.update(reused=True, active=True, load_warnings={"code": 0, "names": []},
                         needs_rebuild=sw_documents.read_needs_rebuild(existing_model))
        print(f"已复用打开文档: {file_path}")
        return existing_model

    ext = os.path.splitext(file_path)[1].lower()
    if ext in {".sldprt", ".sldasm", ".slddrw"}:
        budget = document_budget()
        if count_top_level_documents(sw) >= budget:
            raise SolidWorksConnectionError(
                "SW_DOCUMENT_BUDGET",
                "open_document",
                f"顶层文档数已达预算 {budget}；请先关闭不再使用的项目（装配体组件不计入预算）",
            )
    foreign_exts = {".step", ".stp", ".igs", ".iges"}
    type_map = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}

    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warnings = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    options = 2 if read_only else 0  # swOpenDocOptions_ReadOnly = 2
    if silent:
        options |= 1  # swOpenDocOptions_Silent = 1

    if ext in foreign_exts:
        if read_only:
            print("提示: LoadFile4 导入外来 CAD 文件时不支持 read_only，已忽略该参数")
        if silent:
            print("提示: LoadFile4 导入外来 CAD 文件时不支持 OpenDoc6 silent 选项，已忽略该参数")
        if not allow_title_conflict:
            try:
                sw_documents.assert_import_title_free(sw, file_path)
            except sw_documents.DocumentTitleConflictError as exc:
                if raise_on_error:
                    raise
                print(str(exc))
                return None
        ensure_default_templates(sw)
        import_data = sw.GetImportFileData(file_path)
        if import_data is None:
            message = f"获取导入数据失败: {file_path}"
            if raise_on_error:
                raise RuntimeError(message)
            print(message)
            return None
        if configure_import is not None:
            configure_import(import_data)  # 调用方改导入数据（如 STEP 的 MapConfigurationData）
        # 非 DXF/DWG、非 Pro/E 外来文件应传 "r"，表示导入为新的 SolidWorks 文档；
        # 空字符串会在部分 SW2024 环境中弹出模板选择对话框并阻塞自动化。
        try:
            model = sw.LoadFile4(file_path, "r", import_data, errors)
        except TypeError:
            # SW2026 的 makepy 强类型代理会对 LoadFile4 的 [out] long
            # 再执行 int(VARIANT)，与 OpenDoc6 的已知问题相同。动态代理
            # 可以正确保留 by-ref 错误码，同时继续复用已取得的导入选项。
            ole_object = getattr(sw, "_oleobj_", None)
            if ole_object is None:
                raise
            dynamic_sw = win32com_client.dynamic.DumbDispatch(ole_object, "SldWorks.Application")
            model = dynamic_sw.LoadFile4(file_path, "r", import_data, errors)
        warnings.value = 0
    else:
        doc_type = type_map.get(ext, 1)
        try:
            model = sw.OpenDoc6(file_path, doc_type, options, "", errors, warnings)
        except TypeError:
            # SW2024 的 makepy 强类型代理可能对 [out] long 再做 int(VARIANT)，
            # 动态代理会把显式 by-ref VARIANT 正确传给原生 OpenDoc6。
            ole_object = getattr(sw, "_oleobj_", None)
            if ole_object is None:
                raise
            dynamic_sw = win32com_client.dynamic.DumbDispatch(ole_object, "SldWorks.Application")
            model = dynamic_sw.OpenDoc6(file_path, doc_type, options, "", errors, warnings)
        if isinstance(model, (tuple, list)):
            values = list(model)
            model = values[0] if values else None
            if len(values) > 1 and values[1] is not None:
                errors.value = int(values[1])
            if len(values) > 2 and values[2] is not None:
                warnings.value = int(values[2])
    if model:
        sw_documents.ensure_active(sw, model)
        if state is not None:
            code = int(warnings.value or 0)
            names = classify_sw_file_load_warnings(code).split(" | ") if code else []
            state.update(reused=False, active=True, load_warnings={"code": code, "names": names},
                         needs_rebuild=sw_documents.read_needs_rebuild(model))
        print(f"已打开: {file_path}")
    else:
        message = f"打开失败, 错误码: {errors.value} ({classify_sw_file_load_errors(errors.value)}), 警告码: {warnings.value} ({classify_sw_file_load_warnings(warnings.value)})"
        if errors.value & 65536:  # swFileWithSameTitleAlreadyOpen
            try:
                blockers = sw_documents.describe_title_conflicts(
                    sw_documents.read_open_documents(sw), [os.path.basename(file_path)])
            except Exception:
                blockers = ""
            message += "。挡住它的同名文档: " + (blockers or "没能定位，用 solidworks_list_documents 查同名文档并关掉")
        if raise_on_error:
            raise SolidWorksDocumentOpenError(message, errors.value, warnings.value)
        print(message)
    return model


def save_document(model, file_path=None, save_referenced=False):
    """
    保存文档。

    参数:
        model: IModelDoc2 对象
        file_path: 另存为路径，None 则保存到当前位置
        save_referenced: 原位保存时一并保存它引用的、有未保存修改的文档
            （swSaveAsOptions_SaveReferenced=4；装配体关闭前保存组件用）

    返回:
        bool 成功/失败
    """
    errors = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warnings = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)

    if file_path:
        file_path = _expand_path(file_path)
        _ensure_parent_dir(file_path)
        success = model.Extension.SaveAs(
            file_path, 0, 1, create_empty_dispatch_variant(), errors, warnings
        )
    else:
        # swSaveAsOptions_Silent=1，SaveReferenced=4
        success = model.Save3(1 | (4 if save_referenced else 0), errors, warnings)

    if success:
        print(f"保存成功: {file_path or get_com_member(model, 'GetPathName')}")
    else:
        print(f"保存失败, 错误码: {errors.value}, 警告码: {warnings.value}")
    return bool(success)


def mm(value):
    """毫米转米（SolidWorks API 单位）。"""
    return value / 1000.0


def deg(value):
    """角度转弧度。"""
    import math
    return value * math.pi / 180.0
