"""读 STEP 取实体、回读比对、建 / 删导入特征的共用部分（``sw_replace_body`` 与 ``sw_import_step`` 共用）。

放在这里的是两个工具必须一致的东西，改一处两边同时生效：

- 实体指标（体积 mm³、面数、包围盒 mm）和比较、容差；
- 读 STEP 时的系统导入选项：关 3D Interconnect、按零件导入、中性装配结构映射取 2，改之前把原值写进状态文件，
  结束时恢复并回读，进程被杀时下次调用据此恢复；两个工具读同一份 STEP 因此得到同样的结果；
- ``LoadFile4`` 读 STEP（``MapConfigurationData=False``）；
- 关 STEP 临时文档并回读核对（见 ``close_temp_document`` 的真机结论）；
- ``CreateFeatureFromBody3`` 建特征、选中并删除导入特征。

本模块不依赖 pywin32；会改 SolidWorks 状态的调用是模块级小函数，调用方可以把它们注入替身。
标注“真机待验证”的调用没在 SW2024 上跑过。**不要调 ``IFeature.GetImportedFeatureParameters``**：
从 Python 调它会让 SolidWorks 进程崩溃（318 实测，issue #32 的评论）。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from scripts import sw_documents as docs
except ImportError:  # 以 scripts 目录为根导入时
    import sw_documents as docs

STEP_EXTENSIONS = (".step", ".stp")

# 回读容差：同一个 B-Rep 复制进零件，几何应当逐位一致，容差只吸收数值噪声
VOLUME_REL_TOL = 1e-6
VOLUME_ABS_TOL_MM3 = 1e-3
BBOX_TOL_MM = 1e-4
# 错误信息里最多列出的条目数
LISTING_LIMIT = 10
# 状态文件超过这个年龄就不自动恢复（用户可能后来有意把选项设成了同一个值），只在 warnings 里提醒
STATE_MAX_AGE_SECONDS = 24 * 3600
# 等其它进程里的导入结束的最长时间
LOCK_WAIT_SECONDS = 20.0

# swCreateFeatureBodyOpts_e.swCreateFeatureBodyCheck
SW_CREATE_FEATURE_BODY_CHECK = 1

# 导入实体特征的 GetTypeName2。318 实测（SW 2024 SP5）：打开 STEP 再另存的零件，导入特征叫
# “<文件名>.step<1>”、类型 MBimport；其余几个是旧版本或 CreateFeatureFromBody3 可能给的类型名。
IMPORTED_FEATURE_TYPES = frozenset({"MBimport", "BaseBody", "ImportedBody", "Imported", "ImportedSolid"})

# 导入时会弹框或改变结果的系统选项：(显示名, 枚举名, 已知编号, 类型, 导入时的值)。
# 编号：691 在 318 真机确认；220 / 579 来自 tests/manual_native_wire_2026.py（2026 PIA 枚举实读并验收过恢复），
# 2024 上待核。先按枚举名向类型库解析，解析不到才用这里的编号；仍无编号的项跳过并写进 options.unresolved。
# 做法与 sw_native_wire.cs 的 STEP 导入一致：关 3D Interconnect、按零件导入、中性装配结构映射取 2。
# FeatureWorks 询问框对应的选项名真机待确认；LoadFile4 走的是编程导入，预计不弹，若弹了在这里追加一行。
IMPORT_OPTIONS: Tuple[Tuple[str, str, Optional[int], str, Any], ...] = (
    ("3D Interconnect", "swMultiCAD_Enable3DInterconnect", 691, "toggle", "use_3d_interconnect"),
    ("按零件导入多实体", "swImportMultBodyAsPartData", 220, "toggle", True),
    ("中性装配结构映射", "swImportNeutralAssemblyStructureMapping", 579, "int", 2),
)


class StepBodiesError(RuntimeError):
    """共用部分的失败；``stage`` 是停下的步骤，信息保持简短。两个工具的错误类都继承它。"""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


# ---- COM 读取小工具 ---------------------------------------------------------

def com_member(obj: Any, name: str, *args: Any) -> Any:
    """读 COM 成员：无参走 get_com_member（属性/方法都兼容），有参直接调用方法。"""
    if args:
        return getattr(obj, name)(*args)
    return docs.get_com_member(obj, name)


def path_of(model: Any) -> str:
    return str(com_member(model, "GetPathName") or "")


def short_list(items: Sequence[str]) -> str:
    shown = "、".join(list(items)[:LISTING_LIMIT])
    return shown + (f" 等共 {len(items)} 个" if len(items) > LISTING_LIMIT else "")


def empty_dispatch() -> Any:
    """空的 IDispatch 参数（SelectData 传 None 会 Type mismatch）；延迟导入，离线测试不需要 pywin32。"""
    from scripts.sw_component_state import _empty_dispatch as make
    return make()


# ---- 实体读取与对比 ---------------------------------------------------------

def solid_bodies(model: Any) -> List[Any]:
    """零件里的实体（swSolidBody=0，含隐藏）。"""
    return list(com_member(model, "GetBodies2", 0, False) or ())


def read_body_metrics(body: Any) -> Dict[str, Any]:
    """体积（mm³）、面数、包围盒（mm），各项保留 6 位小数。

    真机待验证：IBody2.GetMassProperties 数组下标 3 是体积（m³）、GetBodyBox 的 6 个数（m）顺序。
    """
    props = com_member(body, "GetMassProperties", 1000.0)
    box = com_member(body, "GetBodyBox")
    faces = com_member(body, "GetFaceCount")
    if not props or len(props) < 4 or not box or len(box) < 6 or faces is None:
        raise StepBodiesError("readback", "无法读取实体的体积、面数或包围盒")
    volume = float(props[3]) * 1e9
    values = [float(v) * 1000.0 for v in list(box)[:6]]
    if not all(math.isfinite(v) for v in values + [volume]):
        raise StepBodiesError("readback", "实体体积或包围盒不是有限数")
    return {"volume_mm3": round(volume, 6), "face_count": int(faces),
            "bbox_min_mm": [round(v, 6) for v in values[:3]], "bbox_max_mm": [round(v, 6) for v in values[3:]]}


def aggregate_metrics(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """多个实体合计：实体数、总体积、总面数、合并包围盒（mm）。"""
    result: Dict[str, Any] = {"body_count": len(items),
                              "volume_mm3": round(sum(i["volume_mm3"] for i in items), 6),
                              "face_count": sum(i["face_count"] for i in items),
                              "bbox_min_mm": None, "bbox_max_mm": None}
    if items:
        result["bbox_min_mm"] = [round(min(i["bbox_min_mm"][k] for i in items), 6) for k in range(3)]
        result["bbox_max_mm"] = [round(max(i["bbox_max_mm"][k] for i in items), 6) for k in range(3)]
    return result


def body_signature(metrics: Dict[str, Any]) -> Tuple[Any, ...]:
    """用体积、面数、包围盒识别实体（COM 包装对象每次读取都不同，不能比对象）。"""
    return (round(metrics["volume_mm3"], 3), metrics["face_count"],
            tuple(round(v, 3) for v in metrics["bbox_min_mm"] + metrics["bbox_max_mm"]))


def compare_metrics(expected: Dict[str, Any], actual: Dict[str, Any]) -> Dict[str, Any]:
    """对比期望和回读的合计指标（``aggregate_metrics`` 的结果），返回差值和超容差的项。"""
    problems: List[str] = []
    volume_diff = abs(actual["volume_mm3"] - expected["volume_mm3"])
    bbox_diff = 0.0
    if expected["bbox_min_mm"] is not None and actual["bbox_min_mm"] is not None:
        bbox_diff = max(abs(a - e) for a, e in zip(actual["bbox_min_mm"] + actual["bbox_max_mm"],
                                                   expected["bbox_min_mm"] + expected["bbox_max_mm"]))
    if actual["body_count"] != expected["body_count"]:
        problems.append(f"实体数 期望 {expected['body_count']}，实际 {actual['body_count']}")
    if volume_diff > max(VOLUME_ABS_TOL_MM3, VOLUME_REL_TOL * abs(expected["volume_mm3"])):
        problems.append(f"体积 期望 {expected['volume_mm3']} mm³，实际 {actual['volume_mm3']} mm³")
    if actual["face_count"] != expected["face_count"]:
        problems.append(f"面数 期望 {expected['face_count']}，实际 {actual['face_count']}")
    if bbox_diff > BBOX_TOL_MM:
        problems.append(f"包围盒最大偏差 {bbox_diff:.6f} mm")
    return {"volume_diff_mm3": round(volume_diff, 6), "bbox_max_diff_mm": round(bbox_diff, 6),
            "body_count_match": actual["body_count"] == expected["body_count"],
            "face_count_match": actual["face_count"] == expected["face_count"], "problems": problems}


def compare_single_bodies(expected: Dict[str, Any], actual: Dict[str, Any]) -> Dict[str, Any]:
    """两个单实体指标（``read_body_metrics`` 的结果）的对比。"""
    return compare_metrics(aggregate_metrics([expected]), aggregate_metrics([actual]))


# ---- 系统导入选项：改之前读原值写状态文件，结束时恢复并回读 ----------------------

def resolve_option_id(name: str, fallback: Optional[int]) -> Optional[int]:
    """枚举名 → 编号：先查 pywin32 的常量表（类型库已生成时有），再用已知编号。真机待验证。"""
    try:
        from win32com.client import constants  # noqa: PLC0415  仅真机路径需要
        value = getattr(constants, name)
        if isinstance(value, int):
            return int(value)
    except Exception:
        pass
    return fallback


def _get_toggle(sw: Any, option_id: int) -> bool:
    return bool(sw.GetUserPreferenceToggle(option_id))


def _set_toggle(sw: Any, option_id: int, value: bool) -> None:
    sw.SetUserPreferenceToggle(option_id, bool(value))


def _get_int(sw: Any, option_id: int) -> int:
    return int(sw.GetUserPreferenceIntegerValue(option_id))


def _set_int(sw: Any, option_id: int, value: int) -> None:
    sw.SetUserPreferenceIntegerValue(option_id, int(value))


def default_state_path() -> str:
    """导入选项的恢复状态文件：Windows 放 %LOCALAPPDATA%，其它平台放临时目录。"""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return os.path.join(base, "sw-mcp", "import_options_state.json")


class ImportLock:
    """跨进程互斥：同一台机器上同一时间只有一个进程在改导入选项。

    Windows 用命名 Mutex（做法同 sw_connect._LaunchGuard），其它平台用带进程号的独占锁文件（过期锁自动清理）。
    拿不到锁就抛 ``StepBodiesError``，不并发改选项。Mutex 绑定线程：加锁和解锁必须在同一个线程里（MCP 的
    操作锁保证了这点）。真机待验证：318 上两个 MCP 进程同时导入。
    """

    def __init__(self, name: str = "Local\\sw-mcp-import-options", path: Optional[str] = None,
                 timeout: float = LOCK_WAIT_SECONDS):
        self.name, self.timeout = name, timeout
        self.path = path or os.path.join(tempfile.gettempdir(), "sw-mcp-import-options.lock")
        self.handle = None
        self._owns_file = False

    def _busy(self) -> StepBodiesError:
        return StepBodiesError("load_step", "另一个导入正在进行（别的 MCP 进程在改导入选项），稍后再试；这次没有改任何选项")

    def wait_error(self, wait_result: int) -> Optional[StepBodiesError]:
        """WaitForSingleObject 的返回值 → 错误：0 拿到，0x80 前任异常退出（也算拿到），0x102 超时＝别人在导入，
        其余（如 0xFFFFFFFF WAIT_FAILED）是等待本身出错，不能报成“忙”。"""
        if wait_result in (0, 0x80):
            return None
        if wait_result == 0x102:
            return self._busy()
        return StepBodiesError("load_step", f"等待导入选项互斥锁出错（WaitForSingleObject 返回 {wait_result:#x}）；这次没有改任何选项")

    def __enter__(self) -> "ImportLock":
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self.handle = kernel32.CreateMutexW(None, False, self.name)
            if not self.handle:
                raise StepBodiesError("load_step", "无法创建导入选项互斥锁")
            error = self.wait_error(kernel32.WaitForSingleObject(self.handle, int(self.timeout * 1000)))
            if error is not None:
                kernel32.CloseHandle(self.handle)
                self.handle = None
                raise error
            return self
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                self._owns_file = True
                return self
            except FileExistsError:
                try:
                    os.kill(int(open(self.path, encoding="ascii").read().strip()), 0)
                except (ProcessLookupError, ValueError):
                    try:
                        os.remove(self.path)  # 持锁进程已经不在：清掉过期锁重试
                    except FileNotFoundError:
                        pass
                    continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise self._busy()
                time.sleep(0.05)

    def __exit__(self, *_: Any) -> None:
        if os.name == "nt" and self.handle:
            import ctypes
            ctypes.windll.kernel32.ReleaseMutex(self.handle)
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None
        elif self._owns_file:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
            self._owns_file = False


@dataclass
class OptionOps:
    """读写系统选项的调用；默认是真机路径，测试里整体替换。"""

    resolve_option: Callable[[str, Optional[int]], Optional[int]] = resolve_option_id
    get_toggle: Callable[[Any, int], bool] = _get_toggle
    set_toggle: Callable[[Any, int, bool], None] = _set_toggle
    get_int: Callable[[Any, int], int] = _get_int
    set_int: Callable[[Any, int, int], None] = _set_int
    state_path: Callable[[], str] = default_state_path
    lock: Callable[[], Any] = ImportLock  # 返回上下文管理器；包住“改选项 → LoadFile4 → 恢复选项”整段
    now: Callable[[], float] = time.time


def _write_state(ops: OptionOps, saved: List[Dict[str, Any]]) -> None:
    """把原值写进状态文件（在改选项之前）：进程被杀或 SW 崩溃时下次调用据此恢复。"""
    path = ops.state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"saved": saved, "written_at": ops.now()}, handle, ensure_ascii=False)


def _clear_state(ops: OptionOps) -> None:
    path = ops.state_path()
    if os.path.exists(path):
        os.remove(path)


def _option_io(ops: OptionOps, kind: str) -> Tuple[Callable, Callable]:
    return (ops.get_toggle, ops.set_toggle) if kind == "toggle" else (ops.get_int, ops.set_int)


def apply_import_options(sw: Any, ops: OptionOps, use_3d_interconnect: bool) -> Dict[str, Any]:
    """把导入选项设成不弹框的值，返回原值记录（交给 ``restore_import_options``）。

    每项先读原值、把已读到的原值全部写进状态文件，再改这一项。
    """
    saved: List[Dict[str, Any]] = []
    unresolved: List[str] = []
    try:
        for label, enum_name, fallback, kind, wanted in IMPORT_OPTIONS:
            option_id = ops.resolve_option(enum_name, fallback)
            if option_id is None:
                unresolved.append(enum_name)
                continue
            value = use_3d_interconnect if wanted == "use_3d_interconnect" else wanted
            getter, setter = _option_io(ops, kind)
            saved.append({"label": label, "id": option_id, "kind": kind, "original": getter(sw, option_id), "set": value})
            _write_state(ops, saved)
            setter(sw, option_id, value)
    except Exception:
        restore_import_options(sw, ops, {"saved": saved, "unresolved": unresolved})  # 改到一半失败也要还原
        raise
    return {"saved": saved, "unresolved": unresolved}


def restore_import_options(sw: Any, ops: OptionOps, record: Dict[str, Any]) -> Dict[str, Any]:
    """按原值逐项恢复并回读；某项恢复失败不影响其余项，失败的写成“名称（原值 …）”列在 ``failed``。
    全部恢复成功才删状态文件，否则留着，下次调用再试。
    """
    restored: Dict[str, Any] = {}
    failed: List[str] = []
    for item in reversed(record["saved"]):
        try:
            getter, setter = _option_io(ops, item["kind"])
            setter(sw, item["id"], item["original"])
            now = getter(sw, item["id"])
            restored[item["label"]] = {"original": item["original"], "during_import": item["set"], "now": now}
            if now != item["original"]:
                failed.append(f"{item['label']}（原值 {item['original']}，现在 {now}）")
        except Exception as exc:
            failed.append(f"{item['label']}（原值 {item['original']}，{exc}）")
    if not failed:
        try:
            _clear_state(ops)
        except OSError:
            pass
    return {"restored": restored, "unresolved": record["unresolved"], "failed": failed}


def _shelve_state(ops: OptionOps, path: str, lines: List[str]) -> Dict[str, Any]:
    """状态文件不能自动用（太旧或读不出来）：改名备份，让本次调用继续，由 ``option_warnings`` 把内容告诉用户。
    改名失败就留在原处（本次调用会覆盖它），备份路径记为原路径。"""
    backup = f"{path}.stale-{int(ops.now())}"
    try:
        os.replace(path, backup)
    except OSError:
        backup = path
    return {"restored": [], "failed": [], "stale": lines, "stale_backup": backup}


def recover_leftover_options(sw: Any, ops: OptionOps) -> Optional[Dict[str, Any]]:
    """上次调用没来得及恢复（进程被杀、SW 崩溃）时按状态文件恢复并回读。

    只改“现在仍是导入时的值”的项；已经是原值或被用户改成别的值的不动。没有状态文件返回 None。
    """
    path = ops.state_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        saved = list(data["saved"])
        age = ops.now() - float(data["written_at"]) if data.get("written_at") else 0.0
    except (OSError, ValueError, KeyError, TypeError):
        return _shelve_state(ops, path, ["状态文件读不出来，无法知道原值"])
    if age > STATE_MAX_AGE_SECONDS:
        # 太久了：用户可能后来有意设成同一个值，不自动改。也不能因此一直拒绝执行：没有哪一项还停在导入值就直接清掉；
        # 有的话把这些项（名称、原值、导入时的值）列出来，状态文件改名备份后继续。
        lines: List[str] = []
        for item in reversed(saved):
            try:
                getter, _ = _option_io(ops, item["kind"])
                now = getter(sw, item["id"])
                if now == item["set"] and now != item["original"]:
                    lines.append(f"{item['label']}：原值 {item['original']}，导入时设 {item['set']}，现在 {now}")
            except Exception as exc:
                lines.append(f"{item.get('label')}：原值 {item.get('original')}，现在读不到（{exc}）")
        if not lines:
            try:
                _clear_state(ops)
            except OSError:
                pass
            return {"restored": [], "failed": []}
        return _shelve_state(ops, path, lines)
    restored: List[str] = []
    failed: List[str] = []
    for item in reversed(saved):
        try:
            getter, setter = _option_io(ops, item["kind"])
            now = getter(sw, item["id"])
            if now == item["original"] or now != item["set"]:
                continue
            setter(sw, item["id"], item["original"])
            after = getter(sw, item["id"])
            (restored if after == item["original"] else failed).append(
                item["label"] if after == item["original"] else f"{item['label']}（原值 {item['original']}，现在 {after}）")
        except Exception as exc:
            failed.append(f"{item['label']}（原值 {item.get('original')}，{exc}）")
    if not failed:
        try:
            _clear_state(ops)
        except OSError:
            pass
    return {"restored": restored, "failed": failed}


def option_warnings(options: Dict[str, Any]) -> List[str]:
    """把选项恢复情况整理成给人看的提醒（成功和失败路径共用）。"""
    notes: List[str] = []
    leftover = options.get("leftover") or {}
    if leftover.get("restored"):
        notes.append("上次导入遗留的系统选项已按状态文件恢复: " + short_list(leftover["restored"]))
    if leftover.get("failed"):
        notes.append("上次导入遗留的系统选项没恢复成原值，请到选项里手动改回: " + short_list(leftover["failed"]))
    if leftover.get("stale"):
        notes.append(f"上次导入遗留的状态文件太旧或读不出来，没有自动恢复，已改名备份到 {leftover.get('stale_backup')}。"
                     "请核对 SolidWorks 导入选项，需要的话手动改回，确认后删除备份: " + short_list(leftover["stale"]))
    if options.get("failed"):
        notes.append("这些导入选项没恢复成原值，请手动改回（原值见括号）: " + short_list(options["failed"]))
    if options.get("unresolved"):
        notes.append("这些导入选项在本机解析不到编号，没有设置: " + short_list(options["unresolved"]))
    return notes


# ---- 读 STEP -----------------------------------------------------------------

def load_step_raw(sw: Any, path: str) -> Any:
    """LoadFile4 把 STEP 读成新文档：复用 sw_connect.open_document 的 STEP 分支，
    并把导入数据的 MapConfigurationData 设成 False（与 sw_native_wire.cs 一致）。真机待验证。"""
    from scripts.sw_connect import open_document  # noqa: PLC0415

    def configure(import_data: Any) -> None:
        try:
            import_data.MapConfigurationData = False
        except Exception:
            pass  # 属性不存在或不可写时按默认导入，不当作失败

    # 临时文档读完即改成唯一标题关掉（close_temp_document），允许和目标零件同名（#58）
    return open_document(sw, path, raise_on_error=True, configure_import=configure, allow_title_conflict=True)


def load_step_with_options(sw: Any, path: str, ops: OptionOps, use_3d_interconnect: bool,
                           report: Dict[str, Any], load: Optional[Callable[[Any, str], Any]] = None) -> Any:
    """在“不弹框”的导入选项下读 STEP；选项无论成败都恢复，结果写进 ``report``。返回读出的文档。

    整段在跨进程锁里做，另一个进程在导入时直接报忙；上次遗留的选项没能恢复时停止，不在错误的“原值”上再改一轮。
    """
    with ops.lock():
        leftover = recover_leftover_options(sw, ops)
        if leftover:
            report["leftover"] = leftover
            if leftover.get("failed"):
                raise StepBodiesError("load_step", "上次导入遗留的系统选项没能恢复，已停止（这次没有改任何选项）: "
                                      + short_list(leftover["failed"]))
        record = apply_import_options(sw, ops, use_3d_interconnect)
        try:
            return (load or load_step_raw)(sw, path)
        finally:
            report.update(restore_import_options(sw, ops, record))


def doc_counts(sw: Any) -> Dict[Tuple[str, str], int]:
    """已打开文档按 (标题, 规范化路径) 计数；用来判断“这次读 STEP 新开了几个文档”和关闭后的变化。"""
    counts: Dict[Tuple[str, str], int] = {}
    for m in docs.read_open_documents(sw):
        key = (str(com_member(m, "GetTitle") or ""), docs.normalize_path(path_of(m)))
        counts[key] = counts.get(key, 0) + 1
    return counts


def opened_new_document(before: Dict[Tuple[str, str], int], after: Dict[Tuple[str, str], int]) -> bool:
    """读 STEP 前后对比：是否新开了文档（STEP 本来就开着时不能关）。"""
    return any(after[k] > before.get(k, 0) for k in after)


# ---- 关 STEP 临时文档 --------------------------------------------------------

def doc_stem(name: str) -> str:
    """标题或文件名去掉 SolidWorks 文档扩展名、转小写，用来比较“是不是同名文档”。"""
    return _stem(name)


def _stem(name: str) -> str:
    """标题或文件名去掉 SolidWorks 文档扩展名、转小写（标题可能带也可能不带扩展名）。"""
    base = os.path.basename(str(name or "")).strip()
    root, ext = os.path.splitext(base)
    return (root if ext.lower() in {".sldprt", ".sldasm", ".slddrw"} else base).lower()


def title_close_is_safe(sw: Any, title: str, protect_name: str) -> bool:
    """按标题关文档是否安全：标题（去扩展名）在已打开文档里唯一，且与要保护的文档（路径或标题）不同名。"""
    stem = _stem(title)
    if not stem or stem == _stem(protect_name):
        return False
    same = 0
    for m in docs.read_open_documents(sw):
        if _stem(str(com_member(m, "GetTitle") or "")) == stem or _stem(path_of(m)) == stem:
            same += 1
    return same == 1


TEMP_TITLE_PREFIX = "swmcp_step_"


def retitle_unique(sw: Any, model: Any, protect_name: str) -> Optional[str]:
    """给没有路径的 STEP 临时文档换一个一次性的唯一标题，返回新标题；换不了返回 None。

    318 实测（SW 2024，#63）：``IModelDoc2.SetTitle2`` 对 ``LoadFile4`` 读进来、从没保存过的文档有效，
    返回 True，``GetTitle`` 回读即新标题，随后 ``CloseDoc(新标题)`` 能关掉它，已打开的同名真文档不受影响。
    没有该成员、返回 False、回读不是新标题、或新标题不唯一时都返回 None，由调用方退回旧规则。
    """
    wanted = f"{TEMP_TITLE_PREFIX}{uuid.uuid4().hex[:12]}"
    try:
        if not bool(model.SetTitle2(wanted)):
            return None
        now = str(com_member(model, "GetTitle") or "")
    except Exception:
        return None
    if _stem(now) != wanted.lower() or not title_close_is_safe(sw, now, protect_name):
        return None
    return now


def close_temp_document(sw: Any, model: Any, step_path: str, protect_name: str,
                        close_by_name: Callable[[Any, str], Any] = docs.close_by_name) -> None:
    """关闭自己读进来的 STEP 文档（不保存），绝不关到要保护的文档（目标零件，没保存时用它的标题）。

    318 实测（SW 2024 SP5）：``LoadFile4`` 读进来的 STEP 文档 ``GetPathName`` 为空，标题是
    “<STEP 文件名>.SLDPRT”；``CloseDoc(STEP 完整路径)`` 关不掉它，``CloseDoc(标题)`` 能关掉。
    标题可能和别的文档重名：STEP 与目标零件同名（P117.step / P117.SLDPRT，#58），装配体里已有上次导入的
    同名组件，或同一份 STEP 已经作为文档打开（LoadFile4 会再开一份同标题的，#63 实测）。按原标题关会关错。

    所以：文档有路径就按路径关；没有路径就先用 ``retitle_unique`` 换成一次性唯一标题再按它关（#63 实测可行）；
    换不了才退回旧规则：原标题唯一且与目标不同名才按标题关，否则只试 STEP 完整路径（多半关不掉），
    由 ``close_and_verify`` 回读发现、如实报“没关掉”，让人手动关。
    """
    path = path_of(model)
    if path:
        close_by_name(sw, path)
        return
    unique = retitle_unique(sw, model, protect_name)
    if unique:
        close_by_name(sw, unique)
        return
    title = str(com_member(model, "GetTitle") or "")
    if title_close_is_safe(sw, title, protect_name):
        close_by_name(sw, title)
    else:
        close_by_name(sw, step_path)


def close_and_verify(sw: Any, model: Any, close: Callable[[], None],
                     target_open: Callable[[], bool]) -> Tuple[bool, Optional[str]]:
    """执行 ``close()`` 并回读核对：目标还开着、被关的文档确实少了一个、别的文档一个没少才算关对。

    返回 (是否关对, 说明)。
    """
    try:
        key = (str(com_member(model, "GetTitle") or ""), docs.normalize_path(path_of(model)))
        before = doc_counts(sw)
        close()
        after = doc_counts(sw)
    except Exception as exc:
        return False, f"关闭 STEP 临时文档出错: {exc}"
    if not target_open():
        return False, "关闭 STEP 临时文档时目标零件也被关掉了，请检查（零件文件已按流程处理，必要时从备份恢复）"
    appeared = [k for k, v in after.items() if v > before.get(k, 0)]  # 换了标题却没关掉：新标题会多出来
    if after.get(key, 0) >= before.get(key, 0) or appeared:
        left = (appeared[0][0] if appeared else key[0]) or "STEP 临时文档"
        return False, (f"STEP 临时文档没有关掉（它没有路径，按标题关有关错文档的风险，或关闭没生效），"
                       f"请手动关闭标题为 {left} 的文档（不保存）")
    lost = [k for k, v in before.items() if k != key and after.get(k, 0) < v]
    if lost:
        return False, "关闭 STEP 临时文档时还多关了别的文档，请检查: " + short_list([k[0] for k in lost])
    return True, None


# ---- 建 / 删导入特征 ---------------------------------------------------------

def create_feature_from_body(model: Any, body: Any) -> Any:
    """真机待验证：IPartDoc.CreateFeatureFromBody3(body, SimplifyBody=False, Options=1)。"""
    return model.CreateFeatureFromBody3(body, False, SW_CREATE_FEATURE_BODY_CHECK)


def rebuild(model: Any) -> bool:
    return bool(com_member(model, "ForceRebuild3", False))


def delete_feature(model: Any, feature: Any, name: Optional[str] = None) -> None:
    """选中并删除特征。

    318 实测（SW 2024）：MBimport 特征 Select2 能选中；``EditDelete`` 是无返回值的方法（返回 None），
    删没删只能回读特征树判断，由调用方做。
    """
    name = name if name is not None else str(com_member(feature, "Name") or "")
    model.ClearSelection2(True)
    if not bool(feature.Select2(False, 0)):
        if not bool(model.Extension.SelectByID2(name, "BODYFEATURE", 0, 0, 0, False, 0, empty_dispatch(), 0)):
            raise RuntimeError(f"无法选中特征: {name}")
    model.EditDelete()
    model.ClearSelection2(True)
