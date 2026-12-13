"""原地替换导入实体（issue #32）：保留零件内部 ID，装配配合和工程图不断。

流程：解析目标 → 检查特征树（只许一个导入特征）→ 备份 → LoadFile4 读 STEP 取实体 →
删导入特征 → ``CreateFeatureFromBody3`` 放入新实体 → 回读体积、面数、包围盒并与 STEP 实体对比 →
可选重建父装配体并跑干涉检查 → 保存。

中途失败：说明停在哪一步、备份在哪、零件是否已被改；改过的先尝试 ``EditUndo2`` 撤回，
不保存，撤不回就提示关闭不保存并从备份恢复。不会留下半改的零件还报成功。

本模块不依赖 pywin32（COM 读取复用 ``sw_documents``，文档查找、激活也复用它）；会改 SolidWorks
状态的调用集中在 ``ReplaceOps`` 的默认实现里，测试时整体替换。标注“真机待验证”的调用没在 SW2024 上跑过。
"""
from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from scripts import sw_documents as docs
    from scripts import sw_ref_plane
except ImportError:  # 以 scripts 目录为根导入时
    import sw_documents as docs
    import sw_ref_plane

# 回读容差：同一个 B-Rep 复制进零件，几何应当逐位一致，容差只吸收数值噪声
VOLUME_REL_TOL = 1e-6
VOLUME_ABS_TOL_MM3 = 1e-3
BBOX_TOL_MM = 1e-4
# 错误信息里最多列出的特征数
LISTING_LIMIT = 10
STEP_EXTENSIONS = (".step", ".stp")
# swCreateFeatureBodyOpts_e.swCreateFeatureBodyCheck
SW_CREATE_FEATURE_BODY_CHECK = 1

# 导入实体特征的 GetTypeName2。318 实测（SW 2024 SP5）：打开 STEP 再另存的零件，导入特征叫
# “<文件名>.step<1>”、类型 MBimport；其余几个是旧版本或 CreateFeatureFromBody3 可能给的类型名。
# 对不上时工具会拒绝并在错误里列出实际类型，不会误删。
IMPORTED_FEATURE_TYPES = frozenset({"MBimport", "BaseBody", "ImportedBody", "Imported", "ImportedSolid"})
# 不算建模特征的系统节点（与 sw_edit._FOLDER_TYPES 同源；标准基准面另按名字放行）
BENIGN_FEATURE_TYPES = frozenset({
    "FavoriteFolder", "HistoryFolder", "SelectionSetFolder", "SensorFolder", "DocsFolder",
    "DetailCabinet", "InkMarkupFolder", "EnvFolder", "SolidBodyFolder", "SurfaceBodyFolder",
    "CommentsFolder", "EqnFolder", "MaterialFolder", "OriginProfileFeature", "ConfigTableFolder",
    "Tables", "AmbientLight", "DirectionLight", "PointLight", "SpotLight",
})


class ReplaceBodyError(RuntimeError):
    """替换失败；``stage`` 是停下的步骤，信息保持简短。"""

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


def _short(items: List[str]) -> str:
    shown = "、".join(items[:LISTING_LIMIT])
    return shown + (f" 等共 {len(items)} 个" if len(items) > LISTING_LIMIT else "")


# ---- 特征树与实体读取 -------------------------------------------------------

def iter_features(model: Any):
    feature = _g(model, "FirstFeature")
    while feature is not None:
        yield feature
        feature = _g(feature, "GetNextFeature")


def inspect_feature_tree(model: Any) -> Dict[str, Any]:
    """把特征树分成：导入特征、其他建模特征；系统文件夹和标准基准面不算。"""
    imported: List[Tuple[str, Any]] = []
    others: List[Tuple[str, str]] = []
    for feature in iter_features(model):
        name = str(_g(feature, "Name") or "")
        type_name = str(_g(feature, "GetTypeName2") or "")
        if type_name in IMPORTED_FEATURE_TYPES:
            imported.append((name, feature))
        elif type_name in BENIGN_FEATURE_TYPES:
            continue
        elif type_name == "RefPlane" and sw_ref_plane.is_standard_plane(name):
            continue
        else:
            others.append((name, type_name))
    return {"imported": imported, "others": others}


def solid_bodies(model: Any) -> List[Any]:
    """零件里的实体（swSolidBody=0，含隐藏）。"""
    return list(_g(model, "GetBodies2", 0, False) or ())


def read_body_metrics(body: Any) -> Dict[str, Any]:
    """体积（mm³）、面数、包围盒（mm）。真机待验证：IBody2.GetMassProperties 下标 3 为体积、GetBodyBox 的顺序。"""
    props = _g(body, "GetMassProperties", 1000.0)
    box = _g(body, "GetBodyBox")
    faces = _g(body, "GetFaceCount")
    if not props or len(props) < 4 or not box or len(box) < 6 or faces is None:
        raise ReplaceBodyError("readback", "无法读取实体的体积、面数或包围盒")
    volume = float(props[3]) * 1e9
    values = [float(v) * 1000.0 for v in list(box)[:6]]
    if not all(math.isfinite(v) for v in values + [volume]):
        raise ReplaceBodyError("readback", "实体体积或包围盒不是有限数")
    return {
        "volume_mm3": round(volume, 6),
        "face_count": int(faces),
        "bbox_min_mm": [round(v, 6) for v in values[:3]],
        "bbox_max_mm": [round(v, 6) for v in values[3:]],
    }


def compare_metrics(expected: Dict[str, Any], actual: Dict[str, Any]) -> Dict[str, Any]:
    """对比 STEP 实体和回读实体，返回各项差值和超容差的项。"""
    volume_diff = abs(actual["volume_mm3"] - expected["volume_mm3"])
    bbox_diff = max(abs(a - e) for a, e in zip(
        actual["bbox_min_mm"] + actual["bbox_max_mm"], expected["bbox_min_mm"] + expected["bbox_max_mm"]))
    problems = []
    if volume_diff > max(VOLUME_ABS_TOL_MM3, VOLUME_REL_TOL * abs(expected["volume_mm3"])):
        problems.append(f"体积 STEP {expected['volume_mm3']} mm³，零件 {actual['volume_mm3']} mm³")
    if actual["face_count"] != expected["face_count"]:
        problems.append(f"面数 STEP {expected['face_count']}，零件 {actual['face_count']}")
    if bbox_diff > BBOX_TOL_MM:
        problems.append(f"包围盒最大偏差 {bbox_diff:.6f} mm")
    return {"volume_diff_mm3": round(volume_diff, 6), "bbox_max_diff_mm": round(bbox_diff, 6),
            "face_count_match": actual["face_count"] == expected["face_count"], "problems": problems}


# ---- 会改 SolidWorks 状态的调用（真机待验证，测试里整体替换）-------------------

def _empty_dispatch() -> Any:
    from scripts.sw_component_state import _empty_dispatch as make  # 延迟导入，离线不需要 pywin32
    return make()


def _load_step(sw: Any, path: str) -> Any:
    """LoadFile4 把 STEP 读成新文档。真机待验证：复用 sw_connect.open_document 的 STEP 分支。"""
    from scripts.sw_connect import open_document
    return open_document(sw, path, raise_on_error=True)


def _close_doc(sw: Any, model: Any) -> None:
    """关闭自己读进来的 STEP 文档（不保存）：有路径传完整路径，导入文档没有路径才用标题
    （写法同 sw_documents.close_by_name）。真机待验证：CloseDoc 接受标题；标题与零件重名时可能关错，
    所以调用方（``_close_step``）会回读核对。
    """
    docs.close_by_name(sw, _path_of(model) or str(_g(model, "GetTitle") or ""))


def _activate(sw: Any, path: str) -> None:
    docs.activate_document(sw, path)


def _delete_feature(model: Any, feature: Any, name: str) -> None:
    """选中并删除特征。

    318 实测（SW 2024）：MBimport 特征 Select2 能选中；``EditDelete`` 是无返回值的方法（返回 None），
    删没删只能回读特征树判断，由调用方做。
    """
    model.ClearSelection2(True)
    if not bool(feature.Select2(False, 0)):
        if not bool(model.Extension.SelectByID2(name, "BODYFEATURE", 0, 0, 0, False, 0, _empty_dispatch(), 0)):
            raise RuntimeError(f"无法选中特征: {name}")
    model.EditDelete()
    model.ClearSelection2(True)


def _create_feature(model: Any, body: Any) -> Any:
    """真机待验证：IPartDoc.CreateFeatureFromBody3(body, SimplifyBody=False, Options=1)。"""
    return model.CreateFeatureFromBody3(body, False, SW_CREATE_FEATURE_BODY_CHECK)


def _rebuild(model: Any) -> bool:
    return bool(_g(model, "ForceRebuild3", False))


def _undo(model: Any, steps: int) -> None:
    """真机待验证：IModelDoc2.EditUndo2(steps)；删除和创建各算几步以回读为准。"""
    model.EditUndo2(steps)


def _set_writable(model: Any) -> bool:
    """解除文档的只读状态，返回 SolidWorks 的结果。

    真机待验证：API 文档里 ``SetReadOnlyState`` 在 ``IModelDoc2`` 上（返回 Boolean），所以先调它；
    该成员不存在（抛异常）时退到 ``Extension``。磁盘文件的只读属性不会被它清掉。
    """
    try:
        return bool(model.SetReadOnlyState(False))
    except Exception:
        return bool(model.Extension.SetReadOnlyState(False))


def _save(model: Any) -> bool:
    from scripts.sw_connect import save_document
    return bool(save_document(model))


def _interference(asm: Any) -> Dict[str, Any]:
    from scripts.sw_measure import inspect_interference
    return inspect_interference(asm)


@dataclass
class ReplaceOps:
    load_step: Callable[[Any, str], Any] = _load_step
    close_doc: Callable[[Any, Any], None] = _close_doc
    activate: Callable[[Any, str], None] = _activate
    delete_feature: Callable[[Any, Any, str], None] = _delete_feature
    create_feature: Callable[[Any, Any], Any] = _create_feature
    rebuild: Callable[[Any], bool] = _rebuild
    undo: Callable[[Any, int], None] = _undo
    set_writable: Callable[[Any], bool] = _set_writable
    save: Callable[[Any], bool] = _save
    interference: Callable[[Any], Dict[str, Any]] = _interference


# ---- 主流程 -----------------------------------------------------------------

def _resolve_open(sw: Any, path: str) -> Any:
    models = docs.read_open_documents(sw)
    found = docs.find_open_document(models, path)
    if found is None:
        raise ReplaceBodyError("resolve", str(docs.not_open_error(models, path)))
    return found


def _backup(part_path: str, backup_dir: Optional[str], stamp: str) -> str:
    folder = backup_dir or os.path.join(os.path.dirname(part_path), f"_backup_{stamp}")
    os.makedirs(folder, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(part_path))
    target = os.path.join(folder, f"{stem}_{stamp}{ext}")  # 带时间戳；同名已存在就加序号，绝不覆盖旧备份
    counter = 1
    while os.path.exists(target):
        counter += 1
        target = os.path.join(folder, f"{stem}_{stamp}_{counter}{ext}")
    shutil.copy2(part_path, target)
    if os.path.getsize(target) != os.path.getsize(part_path):
        raise ReplaceBodyError("backup", f"备份文件大小与原文件不一致: {target}")
    return target


def _tree_check(tree: Dict[str, Any]) -> None:
    if tree["others"]:
        names = [f"{n}({t})" for n, t in tree["others"]]
        raise ReplaceBodyError("inspect", f"特征树里除导入特征外还有别的特征，未改动任何东西: {_short(names)}")
    if len(tree["imported"]) != 1:
        raise ReplaceBodyError("inspect", f"需要恰好一个导入特征，实际 {len(tree['imported'])} 个，未改动任何东西")


def _load_step_body(sw: Any, step_path: str, part_file: str,
                    ops: ReplaceOps) -> Tuple[Any, Any, Dict[str, Any], bool]:
    """读 STEP，返回 (STEP 文档, 实体副本, STEP 实体指标, 是否本次打开)。"""
    before = _doc_counts(sw)
    model = ops.load_step(sw, step_path)
    if model is None:
        raise ReplaceBodyError("load_step", f"读取 STEP 失败: {step_path}")
    opened_here = False
    try:
        after = _doc_counts(sw)
        opened_here = any(after[k] > before.get(k, 0) for k in after)  # 只关自己开的
        bodies = solid_bodies(model)
        if len(bodies) != 1:
            raise ReplaceBodyError("load_step", f"STEP 里有 {len(bodies)} 个实体，只支持恰好 1 个")
        metrics = read_body_metrics(bodies[0])
        copy = bodies[0].Copy()
        if copy is None:
            raise ReplaceBodyError("load_step", "STEP 实体 Copy 失败")
    except BaseException:
        if opened_here:
            _close_step(sw, model, part_file, ops)
        raise
    return model, copy, metrics, opened_here


def _doc_counts(sw: Any) -> Dict[Tuple[str, str], int]:
    counts: Dict[Tuple[str, str], int] = {}
    for m in docs.read_open_documents(sw):
        key = (str(_g(m, "GetTitle") or ""), docs.normalize_path(_path_of(m)))
        counts[key] = counts.get(key, 0) + 1
    return counts


def _close_step(sw: Any, model: Any, part_file: str, ops: ReplaceOps) -> Tuple[bool, Optional[str]]:
    """关掉 STEP 临时文档并回读核对：STEP 文档确实少了一个、目标零件还开着才算关对。

    STEP 与零件同名（P117.step 换 P117.SLDPRT）时按标题关可能关到零件，所以必须回读。
    返回 (是否关对, 说明)。
    """
    key = (str(_g(model, "GetTitle") or ""), docs.normalize_path(_path_of(model)))
    try:
        before = _doc_counts(sw)
        ops.close_doc(sw, model)
        after = _doc_counts(sw)
    except Exception as exc:
        return False, f"关闭 STEP 临时文档出错: {exc}"
    part_key_open = any(path == docs.normalize_path(part_file) for _, path in after)
    if not part_key_open:
        return False, "关闭 STEP 临时文档时目标零件也被关掉了，请检查（零件文件已按流程处理，必要时从备份恢复）"
    if after.get(key, 0) >= before.get(key, 0):
        return False, "STEP 临时文档没有关掉，请手动关闭（不保存）"
    return True, None


def _revert(model: Any, ops: ReplaceOps, steps: int, before: Dict[str, Any]) -> Optional[bool]:
    """EditUndo2 撤回并回读：特征树恢复成一个导入特征、体积与替换前一致才算撤回。"""
    try:
        ops.undo(model, steps)
        tree = inspect_feature_tree(model)
        bodies = solid_bodies(model)
        if tree["others"] or len(tree["imported"]) != 1 or len(bodies) != 1:
            return False
        now = read_body_metrics(bodies[0])
        return not compare_metrics(before, now)["problems"]
    except Exception:
        return False


def replace_imported_body(sw: Any, step_path: str, *, part_path: Optional[str] = None,
                          backup_dir: Optional[str] = None, parent_path: Optional[str] = None,
                          ops: Optional[ReplaceOps] = None,
                          now: Callable[[], datetime] = datetime.now) -> Dict[str, Any]:
    """原地替换零件里唯一的导入实体并保存；失败时返回 status=error 的结构化结果（不抛）。"""
    ops = ops or ReplaceOps()
    state: Dict[str, Any] = {"stage": "resolve", "backup": None, "modified": False, "undo_steps": 0}
    model: Any = None
    step_model: Any = None
    step_opened = False
    part_file = ""
    before: Optional[Dict[str, Any]] = None
    parent: Any = None
    try:
        text = os.path.expanduser(os.path.expandvars(str(step_path or ""))).strip()
        if not text.lower().endswith(STEP_EXTENSIONS):
            raise ReplaceBodyError("resolve", "step_path 必须是 .step / .stp 文件")
        if not os.path.isfile(text):
            raise ReplaceBodyError("resolve", f"STEP 文件不存在: {text}")
        step_path = text
        model = (_resolve_open(sw, part_path) if part_path else docs.read_active_document(sw))
        if model is None:
            raise ReplaceBodyError("resolve", "没有活动文档；请给 part_path 或先打开零件")
        if int(_g(model, "GetType")) != 1:
            raise ReplaceBodyError("resolve", "目标必须是零件（.SLDPRT）")
        part_file = _path_of(model)
        if not part_file or not os.path.isfile(part_file):
            raise ReplaceBodyError("resolve", "零件还没有保存到磁盘，没有可备份的文件")
        if docs.read_save_flag(model):
            raise ReplaceBodyError("resolve", "零件有未保存的修改，备份会和内存不一致；请先保存或放弃修改")
        parent = None
        if parent_path:
            parent = _resolve_open(sw, parent_path)
            if int(_g(parent, "GetType")) != 2:
                raise ReplaceBodyError("resolve", "parent_assembly_path 必须是装配体（.SLDASM）")
            members = docs.read_component_paths(parent)
            if members is not None and docs.normalize_path(part_file) not in members:
                raise ReplaceBodyError("resolve", "父装配体里没有引用这个零件")
        if docs.normalize_path(_path_of(docs.read_active_document(sw) or model)) != docs.normalize_path(part_file):
            ops.activate(sw, part_file)

        state["stage"] = "inspect"
        tree = inspect_feature_tree(model)
        _tree_check(tree)
        old_name, old_feature = tree["imported"][0]
        old_bodies = solid_bodies(model)
        if len(old_bodies) != 1:
            raise ReplaceBodyError("inspect", f"零件里有 {len(old_bodies)} 个实体，只支持恰好 1 个，未改动任何东西")
        before = read_body_metrics(old_bodies[0])

        state["stage"] = "backup"
        stamp = now().strftime("%Y%m%d_%H%M%S")
        state["backup"] = _backup(part_file, backup_dir, stamp)

        state["stage"] = "load_step"
        step_model, body_copy, step_metrics, step_opened = _load_step_body(sw, step_path, part_file, ops)
        ops.activate(sw, part_file)  # LoadFile4 会把 STEP 文档切成活动文档

        state["stage"] = "replace"
        try:
            ops.delete_feature(model, old_feature, old_name)
        except Exception:
            # 抛错前可能已经删掉：先按“已改”算（读特征树也失败时宁可撤回再回读核对），
            # 能确认导入特征还在才算没改，否则撤回会误撤别的操作
            state["modified"] = True
            state["undo_steps"] = 1
            try:
                state["modified"] = not inspect_feature_tree(model)["imported"]
            except Exception:
                pass
            raise
        state["modified"] = True
        state["undo_steps"] = 1
        if inspect_feature_tree(model)["imported"]:
            # 没删掉就没有可撤的改动；这时再 EditUndo2 会撤掉用户之前的操作
            state["modified"] = False
            state["undo_steps"] = 0
            raise ReplaceBodyError("replace", f"删除导入特征 {old_name} 没有生效，未改动任何东西")
        new_feature = ops.create_feature(model, body_copy)
        if new_feature is None:
            raise ReplaceBodyError("replace", "CreateFeatureFromBody3 没有返回特征")
        state["undo_steps"] = 2
        if not ops.rebuild(model):
            raise ReplaceBodyError("replace", "替换后重建失败")

        state["stage"] = "verify"
        tree = inspect_feature_tree(model)
        if tree["others"] or len(tree["imported"]) != 1:
            raise ReplaceBodyError("verify", "替换后特征树不是恰好一个导入特征")
        new_bodies = solid_bodies(model)
        if len(new_bodies) != 1:
            raise ReplaceBodyError("verify", f"替换后零件里有 {len(new_bodies)} 个实体")
        after = read_body_metrics(new_bodies[0])
        diff = compare_metrics(step_metrics, after)
        if diff["problems"]:
            raise ReplaceBodyError("verify", "回读与 STEP 不一致: " + "；".join(diff["problems"]))

        parent_info = None
        if parent is not None:
            state["stage"] = "parent"
            ops.activate(sw, _path_of(parent))
            rebuilt = bool(ops.rebuild(parent))
            if not rebuilt:
                raise ReplaceBodyError("parent", "父装配体重建失败")
            report = ops.interference(parent)
            parent_info = {
                "path": _path_of(parent), "rebuild_ok": rebuilt,
                "interference": {k: report.get(k) for k in
                                 ("status", "interference_count", "severity", "max_volume_mm3", "errors")},
                "interference_items": list(report.get("items") or [])[:LISTING_LIMIT],
                "saved": False,
            }
            ops.activate(sw, part_file)

        state["stage"] = "save"
        read_only = bool(docs.read_read_only(model)) or not os.access(part_file, os.W_OK)
        if read_only:
            try:
                writable = bool(ops.set_writable(model))
            except Exception:
                writable = False
            if not writable:
                raise ReplaceBodyError("save", "只读解除失败（SetReadOnlyState）；磁盘文件的只读属性需要手动清除")
        if not ops.save(model):
            raise ReplaceBodyError("save", "保存失败，磁盘上的零件文件状态未知，请对照备份")

        warnings: List[str] = []
        closed = None
        if step_opened:
            closed, note = _close_step(sw, step_model, part_file, ops)
            step_opened = False
            if note:
                warnings.append(note)
        return {
            "status": "ok",
            "part": {"path": part_file, "title": str(_g(model, "GetTitle") or "")},
            "backup": {"path": state["backup"]},
            "replaced_feature": old_name,
            "step": {"path": step_path, **step_metrics},
            "before": before,
            "after": after,
            "readback": {k: diff[k] for k in ("volume_diff_mm3", "bbox_max_diff_mm", "face_count_match")},
            "parent": parent_info,
            "save": {"ok": True, "read_only_before": read_only, "set_writable_called": read_only},
            "step_document_closed": closed,
            "warnings": warnings,
        }
    except Exception as exc:
        return _failure(sw, exc, state, model, ops, step_model if step_opened else None,
                        part_file, before=before, parent=parent)


def _failure(sw: Any, exc: Exception, state: Dict[str, Any], model: Any, ops: ReplaceOps,
             step_model: Any, part_file: str, *, before: Optional[Dict[str, Any]], parent: Any) -> Dict[str, Any]:
    """失败收尾：撤回改动（不保存）、关掉自己开的 STEP 文档，说明停在哪、备份在哪、零件改没改。"""
    stage = getattr(exc, "stage", state["stage"])
    reverted: Optional[bool] = None
    if state["modified"] and model is not None and before is not None:
        try:
            ops.activate(sw, part_file)  # 撤回要在零件是活动文档时做（parent 阶段活动的是装配体）
        except Exception:
            pass  # 切不回也继续撤回，撤不回回读会发现
        reverted = _revert(model, ops, state["undo_steps"], before)
        if parent is not None and stage in {"parent", "save"}:
            try:
                ops.rebuild(parent)
            except Exception:
                pass
    if step_model is not None:
        _close_step(sw, step_model, part_file, ops)
    modified_now = bool(state["modified"]) and reverted is not True
    if not state["modified"]:
        advice = "零件没有被改动。"
    elif reverted:
        advice = "零件的改动已撤回（未保存）。"
    else:
        advice = "零件在内存里已被改动且没撤回：请关闭它且不保存，再从备份恢复。"
    if state["backup"]:
        advice += f" 备份: {state['backup']}"
    return {
        "status": "error",
        "error_type": type(exc).__name__,
        "stage": stage,
        "message": str(exc),
        "part_modified_in_memory": modified_now,
        "reverted": reverted,
        # 保存阶段失败时 Save3 可能写了一半，磁盘状态只能说未知；其他阶段保存没发生过
        "disk_file_modified": "unknown" if stage == "save" else False,
        "backup_path": state["backup"],
        "recovery": advice,
    }
