"""把 STEP 导入当前文档（issue #44）：当前是零件就放进零件，是装配体就存成新零件再插入为组件。

流程：关掉会弹框的导入选项（读原值，结束时恢复）→ ``LoadFile4`` 把 STEP 读成一个临时文档 →
取实体副本（可选先合并）→ ``CreateFeatureFromBody3`` 放进目标零件 → 回读实体数、体积、包围盒（mm）
并与 STEP 本身对比 → 只按完整路径关临时文档（绝不按标题：STEP 与零件同名时按标题会关错，#58 真机踩过）。

- 零件分支：不保存、不要求当前文档已保存；对比不符或建特征失败时删掉本次建的特征。
- 装配体分支：新建零件 → 先存到 ``output_dir`` 下（拿到完整路径）→ 同样放进实体 → 保存 → 插入为组件。
  选这条而不是“只支持零件”：装配体里直接要这个件是常见需求，且新零件有完整路径，关闭和回读都不靠标题。

本模块不依赖 pywin32；会改 SolidWorks 状态的调用集中在 ``ImportOps`` 的默认实现里，测试时整体替换。
标注“真机待验证”的调用没在 SW2024 上跑过。
"""
from __future__ import annotations

import math
import os
import shutil
import tempfile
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
LISTING_LIMIT = 10

# swCreateFeatureBodyOpts_e.swCreateFeatureBodyCheck（#58 同一调用）
SW_CREATE_FEATURE_BODY_CHECK = 1
# swBodyOperationType_e.swBodyAdd；真机待验证
SW_BODY_ADD = 15903

# 导入时会弹框或改变结果的系统选项：(显示名, 枚举名, 已知编号, 类型, 导入时的值)。
# 编号只在 318 真机确认过 3D Interconnect（GetUserPreferenceToggle(691)）；其余按枚举名向类型库解析，
# 解析不到就跳过并写进 options.unresolved，不猜编号。
# 做法与 sw_native_wire.cs 的 STEP 导入一致：关 3D Interconnect、按零件导入、中性装配结构映射取 2。
# FeatureWorks 询问框对应的选项名真机待确认；LoadFile4 走的是编程导入，预计不弹，若弹了在这里追加一行。
IMPORT_OPTIONS: Tuple[Tuple[str, str, Optional[int], str, Any], ...] = (
    ("3D Interconnect", "swMultiCAD_Enable3DInterconnect", 691, "toggle", "use_3d_interconnect"),
    ("按零件导入多实体", "swImportMultBodyAsPartData", None, "toggle", True),
    ("中性装配结构映射", "swImportNeutralAssemblyStructureMapping", None, "int", 2),
)


class ImportStepError(RuntimeError):
    """导入失败；``stage`` 是停下的步骤，信息保持简短。"""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


def _g(obj: Any, name: str, *args: Any) -> Any:
    """读 COM 成员：无参走 get_com_member（属性/方法都兼容），有参直接调用方法。"""
    if args:
        return getattr(obj, name)(*args)
    return docs.get_com_member(obj, name)


def _path_of(model: Any) -> str:
    return str(_g(model, "GetPathName") or "")


def _short(items: Sequence[str]) -> str:
    shown = "、".join(list(items)[:LISTING_LIMIT])
    return shown + (f" 等共 {len(items)} 个" if len(items) > LISTING_LIMIT else "")


# ---- 实体读取与对比 ---------------------------------------------------------

def solid_bodies(model: Any) -> List[Any]:
    """零件里的实体（swSolidBody=0，含隐藏）。"""
    return list(_g(model, "GetBodies2", 0, False) or ())


def read_body_metrics(body: Any) -> Dict[str, Any]:
    """体积（mm³）、面数、包围盒（mm）。

    真机待验证：IBody2.GetMassProperties 数组下标 3 是体积（m³）、GetBodyBox 的 6 个数（m）顺序。
    """
    props = _g(body, "GetMassProperties", 1000.0)
    box = _g(body, "GetBodyBox")
    faces = _g(body, "GetFaceCount")
    if not props or len(props) < 4 or not box or len(box) < 6 or faces is None:
        raise ImportStepError("readback", "无法读取实体的体积、面数或包围盒")
    volume = float(props[3]) * 1e9
    values = [float(v) * 1000.0 for v in list(box)[:6]]
    if not all(math.isfinite(v) for v in values + [volume]):
        raise ImportStepError("readback", "实体体积或包围盒不是有限数")
    return {"volume_mm3": volume, "face_count": int(faces),
            "bbox_min_mm": values[:3], "bbox_max_mm": values[3:]}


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
    """对比期望和回读的合计指标，返回差值和超容差的项。"""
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


def merge_pieces(pieces: List[Any], fuse: Callable[[Any, Any], List[Any]]) -> List[Any]:
    """把实体副本依次并入第一个：并成一个就取它；不相连的（结果多于 1 个）和融合失败的保持独立。"""
    if len(pieces) < 2:
        return list(pieces)
    main, rest, kept = pieces[0], pieces[1:], []
    for tool in rest:
        result = list(fuse(main, tool) or ())
        if not result:
            kept.append(tool)
            continue
        main = result[0]
        kept.extend(result[1:])
    return [main] + kept


# ---- 会改 SolidWorks 状态的调用（真机待验证，测试里整体替换）-------------------

def _resolve_option_id(name: str, fallback: Optional[int]) -> Optional[int]:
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


def _load_step(sw: Any, path: str) -> Any:
    """LoadFile4 把 STEP 读成新文档：复用 sw_connect.open_document 的 STEP 分支。真机待验证。"""
    from scripts.sw_connect import open_document  # noqa: PLC0415
    return open_document(sw, path, raise_on_error=True)


def _new_part(sw: Any) -> Any:
    from scripts.sw_connect import new_document  # noqa: PLC0415
    return new_document(sw, "part")


def _save_as(model: Any, path: str) -> bool:
    from scripts.sw_connect import save_document  # noqa: PLC0415
    return bool(save_document(model, path))


def _save(model: Any) -> bool:
    from scripts.sw_connect import save_document  # noqa: PLC0415
    return bool(save_document(model))


def _close_by_path(sw: Any, path: str) -> None:
    """按完整路径关文档（不保存）。真机待验证：CloseDoc 接受完整路径（sw_documents.close_by_name 同）。"""
    docs.close_by_name(sw, path)


def _activate(sw: Any, model: Any) -> None:
    """把目标切到前台：有路径按路径，没路径（未保存的零件）按标题且标题必须唯一，否则不切。"""
    path = _path_of(model)
    if path:
        docs.activate_by_name(sw, path)
        return
    title = str(_g(model, "GetTitle") or "")
    same = [m for m in docs.read_open_documents(sw) if str(_g(m, "GetTitle") or "") == title]
    if len(same) == 1:
        docs.activate_by_name(sw, title)


def _copy_body(body: Any) -> Any:
    return body.Copy()


def _fuse(main: Any, tool: Any) -> List[Any]:
    """IBody2.Operations2(swBodyAdd, tool, errorCode) 把 tool 并入 main，返回结果实体列表。真机待验证。"""
    import pythoncom  # noqa: PLC0415
    from win32com.client import VARIANT  # noqa: PLC0415
    error = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    return list(main.Operations2(SW_BODY_ADD, tool, error) or ())


def _create_feature(model: Any, body: Any) -> Any:
    """真机待验证：IPartDoc.CreateFeatureFromBody3(body, SimplifyBody=False, Options=1)（#58 同一调用）。"""
    return model.CreateFeatureFromBody3(body, False, SW_CREATE_FEATURE_BODY_CHECK)


def _rebuild(model: Any) -> bool:
    return bool(_g(model, "ForceRebuild3", False))


def _empty_dispatch() -> Any:
    from scripts.sw_component_state import _empty_dispatch as make  # 延迟导入，离线不需要 pywin32
    return make()


def _delete_feature(model: Any, feature: Any) -> None:
    """选中并删除特征；EditDelete 无可靠返回值，删没删由调用方回读特征树判断。真机待验证。"""
    name = str(_g(feature, "Name") or "")
    model.ClearSelection2(True)
    if not bool(feature.Select2(False, 0)):
        if not bool(model.Extension.SelectByID2(name, "BODYFEATURE", 0, 0, 0, False, 0, _empty_dispatch(), 0)):
            raise RuntimeError(f"无法选中特征: {name}")
    model.EditDelete()
    model.ClearSelection2(True)


def _feature_names(model: Any) -> List[str]:
    names: List[str] = []
    feature = _g(model, "FirstFeature")
    while feature is not None:
        names.append(str(_g(feature, "Name") or ""))
        feature = _g(feature, "GetNextFeature")
    return names


@dataclass
class ImportOps:
    """可整体替换的 COM 调用集合；默认实现是真机路径。"""

    resolve_option: Callable[[str, Optional[int]], Optional[int]] = _resolve_option_id
    get_toggle: Callable[[Any, int], bool] = _get_toggle
    set_toggle: Callable[[Any, int, bool], None] = _set_toggle
    get_int: Callable[[Any, int], int] = _get_int
    set_int: Callable[[Any, int, int], None] = _set_int
    load_step: Callable[[Any, str], Any] = _load_step
    new_part: Callable[[Any], Any] = _new_part
    save_as: Callable[[Any, str], bool] = _save_as
    save: Callable[[Any], bool] = _save
    close_by_path: Callable[[Any, str], None] = _close_by_path
    activate: Callable[[Any, Any], None] = _activate
    copy_body: Callable[[Any], Any] = _copy_body
    fuse: Callable[[Any, Any], List[Any]] = _fuse
    create_feature: Callable[[Any, Any], Any] = _create_feature
    rebuild: Callable[[Any], bool] = _rebuild
    delete_feature: Callable[[Any, Any], None] = _delete_feature
    feature_names: Callable[[Any], List[str]] = _feature_names
    make_scratch_dir: Callable[[], str] = lambda: tempfile.mkdtemp(prefix="sw_mcp_step_")
    remove_dir: Callable[[str], None] = lambda path: shutil.rmtree(path, ignore_errors=True)
    remove_file: Callable[[str], None] = lambda path: os.path.exists(path) and os.remove(path)


# ---- 导入选项：改之前读原值，结束时恢复并回读 ---------------------------------

def apply_import_options(sw: Any, ops: ImportOps, use_3d_interconnect: bool) -> Dict[str, Any]:
    """把导入选项设成不弹框的值，返回原值记录（交给 ``restore_import_options``）。"""
    saved: List[Dict[str, Any]] = []
    unresolved: List[str] = []
    try:
        for label, enum_name, fallback, kind, wanted in IMPORT_OPTIONS:
            option_id = ops.resolve_option(enum_name, fallback)
            if option_id is None:
                unresolved.append(enum_name)
                continue
            value = use_3d_interconnect if wanted == "use_3d_interconnect" else wanted
            original = ops.get_toggle(sw, option_id) if kind == "toggle" else ops.get_int(sw, option_id)
            saved.append({"label": label, "id": option_id, "kind": kind, "original": original, "set": value})
            (ops.set_toggle if kind == "toggle" else ops.set_int)(sw, option_id, value)
    except Exception:
        restore_import_options(sw, ops, {"saved": saved, "unresolved": unresolved})  # 改到一半失败也要还原
        raise
    return {"saved": saved, "unresolved": unresolved}


def restore_import_options(sw: Any, ops: ImportOps, record: Dict[str, Any]) -> Dict[str, Any]:
    """按原值逐项恢复并回读；某项恢复失败不影响其余项，失败的列在 ``failed``。"""
    restored: Dict[str, Any] = {}
    failed: List[str] = []
    for item in reversed(record["saved"]):
        try:
            setter = ops.set_toggle if item["kind"] == "toggle" else ops.set_int
            getter = ops.get_toggle if item["kind"] == "toggle" else ops.get_int
            setter(sw, item["id"], item["original"])
            now = getter(sw, item["id"])
            restored[item["label"]] = {"original": item["original"], "during_import": item["set"], "now": now}
            if now != item["original"]:
                failed.append(item["label"])
        except Exception as exc:
            failed.append(f"{item['label']}（{exc}）")
    return {"restored": restored, "unresolved": record["unresolved"], "failed": failed}


# ---- 临时文档 ---------------------------------------------------------------

def _doc_counts(sw: Any) -> Dict[Tuple[str, str], int]:
    counts: Dict[Tuple[str, str], int] = {}
    for m in docs.read_open_documents(sw):
        key = (str(_g(m, "GetTitle") or ""), docs.normalize_path(_path_of(m)))
        counts[key] = counts.get(key, 0) + 1
    return counts


def close_by_full_path(sw: Any, ops: ImportOps, path: str, target: Any) -> Tuple[bool, Optional[str]]:
    """按完整路径关文档并回读：该路径的文档没了，且其余文档一个没少（目标仍开着）才算关对。"""
    key_path = docs.normalize_path(path)
    try:
        before = _doc_counts(sw)
        ops.close_by_path(sw, path)
        after = _doc_counts(sw)
    except Exception as exc:
        return False, f"关闭临时文档出错: {exc}"
    gone = {k: v for k, v in before.items() if k[1] == key_path}
    if not gone:
        return False, "临时文档没有按路径找到，请手动检查并关闭（不保存）"
    if any(k[1] == key_path for k in after):
        return False, "临时文档没有关掉，请手动关闭（不保存）"
    lost = [k for k, v in before.items() if k[1] != key_path and after.get(k, 0) < v]
    if lost:
        return False, "关闭临时文档时还多关了别的文档，请检查: " + _short([k[0] for k in lost])
    if target is not None and not _still_open(sw, target):
        return False, "关闭临时文档时目标文档也被关掉了，请检查"
    return True, None


def _still_open(sw: Any, target: Any) -> bool:
    path = docs.normalize_path(_path_of(target))
    title = str(_g(target, "GetTitle") or "")
    for m in docs.read_open_documents(sw):
        if path:
            if docs.normalize_path(_path_of(m)) == path:
                return True
        elif not _path_of(m) and str(_g(m, "GetTitle") or "") == title:
            return True
    return False


def _load_temp_document(sw: Any, step_path: str, ops: ImportOps, use_3d: bool,
                        report: Dict[str, Any]) -> Tuple[Any, bool]:
    """在“不弹框”的导入选项下读 STEP；选项无论成败都恢复（结果写进 ``report``）。返回 (文档, 是否本次新开)。"""
    record = apply_import_options(sw, ops, use_3d)
    try:
        before = _doc_counts(sw)
        model = ops.load_step(sw, step_path)
        if model is None:
            raise ImportStepError("load_step", "读取 STEP 失败")
        after = _doc_counts(sw)
        opened_here = any(after[k] > before.get(k, 0) for k in after)  # 只关自己开的
    finally:
        report.update(restore_import_options(sw, ops, record))
    return model, opened_here


def _ensure_identity(model: Any, ops: ImportOps, scratch: List[str]) -> str:
    """临时文档要有完整路径才能不靠标题关闭：没有就存到一次性目录（标题随之变成唯一的文件名）。"""
    path = _path_of(model)
    if path:
        return path
    folder = ops.make_scratch_dir()
    scratch.append(folder)
    ext = ".sldasm" if int(_g(model, "GetType")) == 2 else ".sldprt"
    target = os.path.join(folder, f"step_{uuid.uuid4().hex[:12]}{ext}")
    if not ops.save_as(model, target) or not _path_of(model):
        raise ImportStepError("load_step", "临时文档没有路径，另存到临时目录也失败，无法安全关闭")
    return _path_of(model)


# ---- 放进零件 ---------------------------------------------------------------

def _import_into_part(part: Any, pieces: List[Any], ops: ImportOps, created: List[Any]) -> Dict[str, Any]:
    """把实体副本逐个建成特征，重建后回读新增实体；已建特征随时追加进 ``created``，出错由调用方回滚。"""
    before = [body_signature(read_body_metrics(b)) for b in solid_bodies(part)]
    for index, piece in enumerate(pieces, 1):
        feature = ops.create_feature(part, piece)
        if feature is None:
            raise ImportStepError("create_feature", f"CreateFeatureFromBody3 没有返回特征（第 {index} 个实体）")
        created.append(feature)
    if not ops.rebuild(part):
        raise ImportStepError("create_feature", "导入后重建失败")
    remaining = list(before)
    new_metrics: List[Dict[str, Any]] = []
    all_bodies = solid_bodies(part)
    for body in all_bodies:
        metrics = read_body_metrics(body)
        signature = body_signature(metrics)
        if signature in remaining:
            remaining.remove(signature)
        else:
            new_metrics.append(metrics)
    return {"feature_names": [str(_g(f, "Name") or "") for f in created], "new": aggregate_metrics(new_metrics),
            "before_count": len(before), "after_count": len(all_bodies)}


def _rollback(part: Any, created: List[Any], ops: ImportOps, names_before: List[str]) -> Optional[bool]:
    """删掉本次建的特征并回读特征树；回读与导入前一致才算撤回干净，读不出来返回 None。"""
    for feature in reversed(created):
        try:
            ops.delete_feature(part, feature)
        except Exception:
            pass
    try:
        return ops.feature_names(part) == names_before
    except Exception:
        return None


def _prepare_pieces(bodies: List[Any], merge: bool, ops: ImportOps) -> Tuple[List[Any], Dict[str, Any]]:
    """取实体副本；合并时先在内存里并成尽量少的实体，并回读合并后的指标。"""
    pieces = []
    for body in bodies:
        copy = ops.copy_body(body)
        if copy is None:
            raise ImportStepError("load_step", "STEP 实体 Copy 失败")
        pieces.append(copy)
    if merge:
        pieces = merge_pieces(pieces, ops.fuse)
    merged_metrics = aggregate_metrics([read_body_metrics(p) for p in pieces])
    return pieces, merged_metrics


# ---- 主流程 -----------------------------------------------------------------

def import_step_into_active(
    sw: Any, active: Any, step_path: str, *, merge: bool = False, use_3d_interconnect: bool = False,
    output_dir: Optional[str] = None, part_name: Optional[str] = None,
    insert: Optional[Callable[[str], Dict[str, Any]]] = None, ops: Optional[ImportOps] = None,
) -> Dict[str, Any]:
    """把 STEP 导入活动文档；失败时返回 status=error 的结构化结果（不抛），并尽量还原。

    ``insert(path)`` 只在装配体分支用：把存好的零件插入装配体，返回组件信息（位置、旋转由调用方定）。
    """
    ops = ops or ImportOps()
    state: Dict[str, Any] = {"stage": "resolve", "created": [], "names_before": None, "new_file_created": False}
    scratch: List[str] = []
    ctx: Dict[str, Any] = {"temp": None, "temp_path": "", "target": None, "new_file": "", "options": {}}
    try:
        return _run(sw, active, step_path, merge, use_3d_interconnect, output_dir, part_name, insert, ops, state, ctx, scratch)
    except Exception as exc:
        return _failure(sw, exc, state, ctx, ops)
    finally:
        for folder in scratch:
            ops.remove_dir(folder)


def _run(sw, active, step_path, merge, use_3d, output_dir, part_name, insert, ops, state, ctx, scratch):
    text = os.path.expanduser(os.path.expandvars(str(step_path or ""))).strip()
    if not text.lower().endswith(STEP_EXTENSIONS):
        raise ImportStepError("resolve", "step_path 必须是 .step / .stp 文件")
    if not os.path.isfile(text):
        raise ImportStepError("resolve", f"STEP 文件不存在: {text}")
    if active is None:
        raise ImportStepError("resolve", "没有活动文档；请先打开或新建零件或装配体")
    doc_type = int(_g(active, "GetType"))
    if doc_type not in (1, 2):
        raise ImportStepError("resolve", "活动文档必须是零件或装配体")
    assembly = doc_type == 2
    if assembly:
        ctx["new_file"] = _new_part_path(text, output_dir, part_name)
        if insert is None:
            raise ImportStepError("resolve", "装配体分支缺少插入组件的方法")
    new_file = ctx["new_file"]

    state["stage"] = "load_step"
    temp, opened_here = _load_temp_document(sw, text, ops, use_3d, ctx["options"])
    if opened_here:
        ctx["temp"] = temp  # 先登记再取路径：取路径失败时收尾仍知道要关它
        ctx["temp_path"] = _ensure_identity(temp, ops, scratch)
    if int(_g(temp, "GetType")) != 1:
        raise ImportStepError("load_step", "STEP 含装配结构，读出来不是零件；当前只支持单个零件型 STEP")
    bodies = solid_bodies(temp)
    if not bodies:
        raise ImportStepError("load_step", "STEP 里没有读到实体")
    step_metrics = aggregate_metrics([read_body_metrics(b) for b in bodies])
    pieces, expected = _prepare_pieces(bodies, merge, ops)

    if assembly:
        state["stage"] = "new_part"
        target = ctx["target"] = ops.new_part(sw)
        if target is None:
            raise ImportStepError("new_part", "新建零件失败")
        if not ops.save_as(target, new_file) or not _path_of(target):
            raise ImportStepError("new_part", f"新零件另存失败: {new_file}")
        state["new_file_created"] = True
    else:
        target = ctx["target"] = active
    state["names_before"] = ops.feature_names(target)

    state["stage"] = "create_feature"
    ops.activate(sw, target)
    imported = _import_into_part(target, pieces, ops, state["created"])

    state["stage"] = "verify"
    # 不合并时对比 STEP 本身；合并后体积可能因重叠少一点，对比合并后的副本，STEP 的数字照样返回
    diff = compare_metrics(expected if merge else step_metrics, imported["new"])
    if diff["problems"]:
        raise ImportStepError("verify", "回读与 STEP 不一致: " + "；".join(diff["problems"]))

    result: Dict[str, Any] = {
        "status": "ok",
        "mode": "assembly" if assembly else "part",
        "step": {"path": text, **step_metrics},
        "imported": {**imported["new"], "feature_names": imported["feature_names"]},
        "readback": {k: diff[k] for k in ("volume_diff_mm3", "bbox_max_diff_mm", "body_count_match", "face_count_match")},
        "merge": {"requested": bool(merge), "pieces_before": len(bodies), "pieces_after": len(pieces),
                  "volume_lost_to_overlap_mm3": round(step_metrics["volume_mm3"] - expected["volume_mm3"], 6)},
        "part_body_count": {"before": imported["before_count"], "after": imported["after_count"]},
        "options": ctx["options"],
        "warnings": [],
    }
    if assembly:
        state["stage"] = "save"
        if not ops.save(target):
            raise ImportStepError("save", f"新零件保存失败: {new_file}")
        state["stage"] = "insert"
        result["part_path"] = new_file
        result["component"] = insert(new_file)
    else:
        result["document_note"] = "已加入当前零件，未保存"

    state["stage"] = "close_temp"
    if ctx["temp"] is not None:
        closed, note = close_by_full_path(sw, ops, ctx["temp_path"], target)
        result["temp_document_closed"] = closed
        if closed:
            ctx["temp"] = None
        if note:
            result["warnings"].append(note)
    options = ctx["options"]
    if options.get("failed"):
        result["warnings"].append("这些导入选项没恢复成原值: " + _short(options["failed"]))
    if options.get("unresolved"):
        result["warnings"].append("这些导入选项在本机解析不到编号，没有设置: " + _short(options["unresolved"]))
    return result


def _new_part_path(step_path: str, output_dir: Optional[str], part_name: Optional[str]) -> str:
    """装配体分支新零件的完整路径；目录必须已存在、文件不能已存在（不覆盖）。"""
    if not output_dir or not os.path.isdir(output_dir):
        raise ImportStepError("resolve", "装配体里导入需要已存在的 output_dir（新零件存放目录）")
    stem = (part_name or os.path.splitext(os.path.basename(step_path))[0]).strip()
    if not stem or any(ch in stem for ch in '/\\:*?"<>|'):
        raise ImportStepError("resolve", "part_name 不是合法的文件名")
    path = os.path.join(output_dir, stem + ".SLDPRT")
    if os.path.exists(path):
        raise ImportStepError("resolve", f"目标零件文件已存在，不覆盖: {path}")
    return path


def _failure(sw: Any, exc: Exception, state: Dict[str, Any], ctx: Dict[str, Any], ops: ImportOps) -> Dict[str, Any]:
    """失败收尾：删掉本次建的特征、按路径关掉自己开的临时文档，说明停在哪、目标改没改。

    装配体分支的新零件：在存盘前出错就关掉并删除（是本次创建的）；已存好后（保存、插入阶段出错）保留。
    """
    stage = getattr(exc, "stage", state["stage"])
    target, new_file, assembly = ctx["target"], ctx["new_file"], bool(ctx["new_file"])
    rolled_back: Optional[bool] = None
    if state["created"] and target is not None and state["names_before"] is not None:
        rolled_back = _rollback(target, state["created"], ops, state["names_before"])
    temp_closed: Optional[bool] = None
    if ctx["temp"] is not None and ctx["temp_path"]:
        temp_closed = close_by_full_path(sw, ops, ctx["temp_path"], None if assembly else target)[0]
    payload: Dict[str, Any] = {
        "status": "error", "error_type": type(exc).__name__, "stage": stage, "message": str(exc),
        "rolled_back": rolled_back, "temp_document_closed": temp_closed, "options": ctx["options"],
    }
    if assembly:
        keep = stage in {"save", "insert"}
        if state["new_file_created"] and not keep:
            closed = close_by_full_path(sw, ops, new_file, None)[0]
            if closed:
                ops.remove_file(new_file)  # 空的或半成品的新零件是本次创建的，关掉后删掉
            payload["new_part_removed"] = closed
        elif keep:
            payload["new_part_path"] = new_file
        payload["recovery"] = ("新零件已存好但没能放进装配体，请检查装配体里有没有多出的组件。" if keep
                               else "装配体没有被改动。")
    elif not state["created"]:
        payload["recovery"] = "当前零件没有被改动。"
    elif rolled_back:
        payload["recovery"] = "本次建的特征已删除（未保存）。"
    else:
        payload["recovery"] = "本次建的特征没能确认删干净：请在特征树里检查，必要时撤销或关闭不保存。"
    return payload
