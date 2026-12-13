"""原地替换导入实体（issue #32、#60）：保留零件文件和内部 ID，装配体里的组件不丢。

保留的只是零件文件和零件内部 ID（组件不会变成“ID 不匹配”）；引用导入实体面/边的配合和尺寸
**会断**（真机实验：删除重建、SetImportedFileName、Update3DInterconnectModel 都保不住，配合一律变
错误码 51），替换后需要重新配合。给了父装配体时，替换前后各读一遍所有配合的错误码，报告新断掉的配合。

流程：解析目标 → 检查特征树（只许一个导入特征）→ 读父装配体配合基线 → 备份 → LoadFile4 读 STEP 取实体 →
删导入特征 → ``CreateFeatureFromBody3`` 放入新实体 → 回读体积、面数、包围盒并与 STEP 实体对比 →
可选重建父装配体、对比配合、跑干涉检查 → 保存。

中途失败：说明停在哪一步、备份在哪、零件是否已被改；改过的用 ``ReloadOrReplace`` 丢弃内存修改、
从磁盘重新载入来恢复（真机上 ``EditUndo2`` 撤不干净），再回读特征树和实体数核对后如实报告，
不保存；恢复不了就提示关闭不保存并从备份恢复。不会留下半改的零件还报成功。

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

    def __init__(self, stage: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.stage = stage
        self.details = details or {}  # 并入失败结果的附加字段（如配合清单）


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


def _stem(name: str) -> str:
    """标题或文件名去掉 SolidWorks 文档扩展名、转小写（标题可能带也可能不带扩展名）。"""
    base = os.path.basename(str(name or "")).strip()
    root, ext = os.path.splitext(base)
    return (root if ext.lower() in {".sldprt", ".sldasm", ".slddrw"} else base).lower()


def _title_close_is_safe(sw: Any, title: str, part_file: str) -> bool:
    """按标题关 STEP 临时文档是否安全：标题（去扩展名）在已打开文档里唯一，且与目标零件不同名。"""
    stem = _stem(title)
    if not stem or stem == _stem(part_file):
        return False
    same = 0
    for m in docs.read_open_documents(sw):
        if _stem(str(_g(m, "GetTitle") or "")) == stem or _stem(_path_of(m)) == stem:
            same += 1
    return same == 1


def _close_doc(sw: Any, model: Any, step_path: str, part_file: str) -> None:
    """关闭自己读进来的 STEP 文档（不保存），绝不关到目标零件。

    318 实测（SW 2024 SP5）：``LoadFile4`` 读进来的 STEP 文档 ``GetPathName`` 为空，标题是
    “<STEP 文件名>.SLDPRT”；``CloseDoc(STEP 完整路径)`` 关不掉它，``CloseDoc(标题)`` 能关掉。
    同名时（P117.step / P117.SLDPRT）按标题关会关掉零件。所以：文档有路径就按路径关；没有路径时，
    只有标题在已打开文档里唯一、且与目标零件不同名才按标题关，否则只试 STEP 完整路径（多半关不掉），
    由调用方（``_close_step``）回读发现、如实报“没关掉”，让人手动关。
    """
    path = _path_of(model)
    if path:
        docs.close_by_name(sw, path)
        return
    title = str(_g(model, "GetTitle") or "")
    if _title_close_is_safe(sw, title, part_file):
        docs.close_by_name(sw, title)
    else:
        docs.close_by_name(sw, step_path)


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


def _reload(sw: Any, model: Any, part_file: str) -> Any:
    """丢弃内存修改、从磁盘重新载入零件（失败恢复用，不依赖撤销栈）。

    318 实测 ``EditUndo2`` 不可靠（特征树回到原样但实体多出一个）。``IModelDoc2.ReloadOrReplace(
    ReadOnly, NewName, DiscardChanges)``：同名重载、丢弃修改。真机待验证：返回值含义（swFileLoadError_e，
    0 成功）、重载后原 model 对象是否仍有效——所以返回值不当依据，调用方重新按路径取文档并回读核对。
    """
    return model.ReloadOrReplace(False, part_file, True)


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
    close_doc: Callable[[Any, Any, str, str], None] = _close_doc
    activate: Callable[[Any, str], None] = _activate
    delete_feature: Callable[[Any, Any, str], None] = _delete_feature
    create_feature: Callable[[Any, Any], Any] = _create_feature
    rebuild: Callable[[Any], bool] = _rebuild
    reload: Callable[[Any, Any, str], Any] = _reload
    set_writable: Callable[[Any], bool] = _set_writable
    save: Callable[[Any], bool] = _save
    interference: Callable[[Any], Dict[str, Any]] = _interference
    read_mates: Callable[[Any], Dict[str, Any]] = lambda asm: read_mates(asm)


# ---- 配合错误码前后对比（issue #60）------------------------------------------

# 不是真正配合的特征：配合组文件夹、配合参考
NON_MATE_TYPES = frozenset({"MateGroup", "MateReference"})


def _default_health(feature: Any) -> Dict[str, Any]:
    """GetErrorCode2 回读（复用 sw_review._feature_health；它依赖 pywin32，所以延迟导入）。"""
    from scripts.sw_review import _feature_health
    return _feature_health(feature)


def _iter_with_subfeatures(model: Any):
    for feature in iter_features(model):
        stack = [feature]
        while stack:
            current = stack.pop()
            yield current
            children = []
            sub = _g(current, "GetFirstSubFeature")
            while sub is not None:
                children.append(sub)
                sub = _g(sub, "GetNextSubFeature")
            stack.extend(reversed(children))


def read_mates(asm: Any, health: Optional[Callable[[Any], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """读装配体及其子装配体里每个配合的 GetErrorCode2。

    返回 ``{"mates": [{scope, name, type, error_code, is_warning}], "unreadable": [说明]}``。
    ``scope`` 是配合所在装配体的路径（顶层就是父装配体自己）；读不到错误码的配合、没加载的子装配体
    记进 ``unreadable``，不猜。真机待验证：子装配体的配合在子装配体文档的特征树里
    （``IComponent2.GetModelDoc2`` 取文档）；``GetErrorCode2`` 的 by-ref 参数处理在 ``_feature_health`` 里。
    """
    health = health or _default_health
    mates: List[Dict[str, Any]] = []
    unreadable: List[str] = []
    scanned = set()

    def scan(doc: Any, scope: str) -> None:
        key = docs.normalize_path(scope) or scope
        if key in scanned:
            return
        scanned.add(key)
        for feature in _iter_with_subfeatures(doc):
            kind = str(_g(feature, "GetTypeName2") or "")
            if not kind.startswith("Mate") or kind in NON_MATE_TYPES:
                continue
            name = str(_g(feature, "Name") or "")
            try:
                info = health(feature)
            except Exception as exc:
                info = {"health_error": str(exc)}
            code = info.get("error_code")
            if code is None:
                unreadable.append(f"{scope} 的配合 {name}: " + str(info.get("health_error") or "读不到错误码"))
                continue
            warning = info.get("is_warning")
            mates.append({"scope": scope, "name": name, "type": kind, "error_code": int(code),
                          "is_warning": None if warning is None else bool(warning)})

    scan(asm, _path_of(asm))
    try:
        components = list(_g(asm, "GetComponents", False) or ())
    except Exception as exc:
        components = []
        unreadable.append(f"读不到子装配体列表，子装配体里的配合没有检查: {exc}")
    for component in components:
        try:
            path = str(_g(component, "GetPathName") or "")
            if not path.lower().endswith(".sldasm"):
                continue
            sub = _g(component, "GetModelDoc2")
            if sub is None:
                if (docs.normalize_path(path) or path) not in scanned:
                    unreadable.append(f"子装配体 {path} 没有加载（压缩或轻化），里面的配合没有检查")
                continue
            scan(sub, path)
        except Exception as exc:
            unreadable.append(f"子装配体读取失败: {exc}")
    return {"mates": mates, "unreadable": unreadable}


def compare_mates(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """对比替换前后：新断掉（新出错）的配合、本来就有问题的、消失的、读不到的。

    “新断掉”：替换后错误码非 0 且不是警告，而替换前不存在、错误码为 0 或码不同；只是警告的
    单列 ``newly_warning``（不触发 revert_if_mates_break）。
    """
    index = {(m["scope"], m["name"]): m for m in before["mates"]}
    seen = set()
    newly_broken: List[Dict[str, Any]] = []
    newly_warning: List[Dict[str, Any]] = []
    already = 0
    for mate in after["mates"]:
        key = (mate["scope"], mate["name"])
        seen.add(key)
        old = index.get(key)
        code = mate["error_code"]
        if code == 0:
            continue
        if old is not None and old["error_code"] == code:
            already += 1
            continue
        row = {"scope": mate["scope"], "name": mate["name"], "type": mate["type"], "error_code": code,
               "is_warning": mate["is_warning"], "error_code_before": None if old is None else old["error_code"]}
        (newly_warning if mate["is_warning"] is True else newly_broken).append(row)
    missing = [f"{m['scope']} 的配合 {m['name']}" for k, m in index.items() if k not in seen]
    return {
        "before_count": len(before["mates"]), "after_count": len(after["mates"]),
        "newly_broken_count": len(newly_broken), "newly_broken": newly_broken[:LISTING_LIMIT * 5],
        "newly_warning_count": len(newly_warning), "newly_warning": newly_warning[:LISTING_LIMIT],
        "already_abnormal_count": already, "missing_after": missing[:LISTING_LIMIT],
        "unreadable": list(dict.fromkeys(before["unreadable"] + after["unreadable"]))[:LISTING_LIMIT * 2],
        "unreadable_before_count": len(before["unreadable"]), "unreadable_after_count": len(after["unreadable"]),
        "missing_after_count": len(missing),
    }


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
            _close_step(sw, model, part_file, step_path, ops)
        raise
    return model, copy, metrics, opened_here


def _doc_counts(sw: Any) -> Dict[Tuple[str, str], int]:
    counts: Dict[Tuple[str, str], int] = {}
    for m in docs.read_open_documents(sw):
        key = (str(_g(m, "GetTitle") or ""), docs.normalize_path(_path_of(m)))
        counts[key] = counts.get(key, 0) + 1
    return counts


def _close_step(sw: Any, model: Any, part_file: str, step_path: str,
                ops: ReplaceOps) -> Tuple[bool, Optional[str]]:
    """关掉 STEP 临时文档并回读核对：STEP 文档确实少了一个、目标零件还开着才算关对。

    只按文档自己的完整路径（没有就用 STEP 文件完整路径）关，不按标题，所以同名也不会关到零件；
    仍然回读核对，关不掉就如实说。返回 (是否关对, 说明)。
    """
    try:
        key = (str(_g(model, "GetTitle") or ""), docs.normalize_path(_path_of(model)))
        before = _doc_counts(sw)
        ops.close_doc(sw, model, step_path, part_file)
        after = _doc_counts(sw)
    except Exception as exc:
        return False, f"关闭 STEP 临时文档出错: {exc}"
    part_key_open = any(path == docs.normalize_path(part_file) for _, path in after)
    if not part_key_open:
        return False, "关闭 STEP 临时文档时目标零件也被关掉了，请检查（零件文件已按流程处理，必要时从备份恢复）"
    if after.get(key, 0) >= before.get(key, 0):
        return False, "STEP 临时文档没有关掉（它没有路径，且标题与目标零件同名或不唯一，为防关错零件不按标题关），请手动关闭（不保存）"
    return True, None


def _revert(sw: Any, model: Any, ops: ReplaceOps, part_file: str, old_name: str,
            before: Dict[str, Any]) -> Tuple[Optional[bool], Any]:
    """丢弃内存修改、从磁盘重载零件，并回读核对；返回 (是否恢复到替换前, 重载后的文档对象)。

    核对：特征树恰好一个导入特征且名字没变、没有别的建模特征、恰好一个实体、体积面数包围盒与替换前一致。
    任何一项对不上或重载出错都返回 False，不假装恢复成功。
    """
    fresh = model
    try:
        ops.reload(sw, model, part_file)
        fresh = _resolve_open(sw, part_file)  # 重载后原对象可能失效，重新按路径取
        tree = inspect_feature_tree(fresh)
        bodies = solid_bodies(fresh)
        if tree["others"] or len(tree["imported"]) != 1 or tree["imported"][0][0] != old_name or len(bodies) != 1:
            return False, fresh
        now = read_body_metrics(bodies[0])
        return not compare_metrics(before, now)["problems"], fresh
    except Exception:
        return False, fresh


def _unconfirmed_mates(report: Dict[str, Any]) -> str:
    """配合状态里替换后“无法确认”的部分：配合消失，或读不到的比替换前多。没有则返回空串。"""
    parts = []
    if report.get("missing_after_count"):
        parts.append("替换后消失的配合: " + _short(report.get("missing_after") or []))
    extra = int(report.get("unreadable_after_count") or 0) - int(report.get("unreadable_before_count") or 0)
    if extra > 0:
        parts.append(f"替换后多出 {extra} 处读不到的配合/子装配体")
    return "；".join(parts)


def _mates_report(parent: Any, mates_before: Optional[Dict[str, Any]], note: Optional[str],
                  ops: ReplaceOps) -> Dict[str, Any]:
    """替换后读配合并与替换前对比；读不到时 status 标明原因，不猜。"""
    if mates_before is None:
        return {"status": "unavailable", "message": note or "没有替换前的配合基线"}
    try:
        after = ops.read_mates(parent)
    except Exception as exc:
        return {"status": "unavailable", "message": f"替换后读取配合失败: {exc}"}
    return {"status": "ok", **compare_mates(mates_before, after)}


def replace_imported_body(sw: Any, step_path: str, *, part_path: Optional[str] = None,
                          backup_dir: Optional[str] = None, parent_path: Optional[str] = None,
                          revert_if_mates_break: bool = False,
                          ops: Optional[ReplaceOps] = None,
                          now: Callable[[], datetime] = datetime.now) -> Dict[str, Any]:
    """原地替换零件里唯一的导入实体并保存；失败时返回 status=error 的结构化结果（不抛）。

    给了 ``parent_path`` 时替换前后各读一遍配合错误码，新断掉的配合写进 ``parent.mates``；
    配合断了不算失败、照常保存，除非 ``revert_if_mates_break`` 为真才恢复零件、不保存。
    """
    ops = ops or ReplaceOps()
    state: Dict[str, Any] = {"stage": "resolve", "backup": None, "modified": False}
    model: Any = None
    step_model: Any = None
    step_opened = False
    part_file = ""
    before: Optional[Dict[str, Any]] = None
    old_name = ""
    parent: Any = None
    try:
        text = os.path.expanduser(os.path.expandvars(str(step_path or ""))).strip()
        if revert_if_mates_break and not parent_path:
            raise ReplaceBodyError("resolve", "revert_if_mates_break 需要同时给 parent_assembly_path")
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

        mates_before: Optional[Dict[str, Any]] = None
        mates_note: Optional[str] = None
        baseline_warning: Optional[str] = None
        baseline_rebuild_ok = True
        if parent is not None:
            state["stage"] = "mates"
            try:
                # 先重建一次父装配体（不保存），免得装配体本来就待重建的改动被算成“新断”
                if not ops.rebuild(parent):
                    baseline_rebuild_ok = False
                    baseline_warning = "替换前重建父装配体返回失败，配合基线里可能已含错误，新断配合的判断仅供参考"
            except Exception as exc:
                baseline_rebuild_ok = False
                baseline_warning = f"替换前重建父装配体出错: {exc}；配合基线可能不是最新"
            try:
                mates_before = ops.read_mates(parent)
            except Exception as exc:
                mates_note = f"替换前读取配合失败: {exc}"
                if revert_if_mates_break:
                    raise ReplaceBodyError("mates", mates_note + "；无法判断配合是否断开，未改动任何东西")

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
            # 抛错前可能已经删掉：先按“已改”算（读特征树也失败时宁可重载再回读核对），
            # 能确认导入特征还在才算没改
            state["modified"] = True
            try:
                state["modified"] = not inspect_feature_tree(model)["imported"]
            except Exception:
                pass
            raise
        state["modified"] = True
        if inspect_feature_tree(model)["imported"]:
            # 没删掉就没有要恢复的改动
            state["modified"] = False
            raise ReplaceBodyError("replace", f"删除导入特征 {old_name} 没有生效，未改动任何东西")
        new_feature = ops.create_feature(model, body_copy)
        if new_feature is None:
            raise ReplaceBodyError("replace", "CreateFeatureFromBody3 没有返回特征")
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

        warnings: List[str] = []
        parent_info = None
        mates_newly_broken: Optional[int] = None
        if parent is None:
            warnings.append("没有给 parent_assembly_path：引用旧实体面/边的配合和尺寸会断，未检查父装配体，"
                            "替换后请检查装配体并重新配合")
        else:
            state["stage"] = "parent"
            ops.activate(sw, _path_of(parent))
            rebuilt = bool(ops.rebuild(parent))
            mates_report = _mates_report(parent, mates_before, mates_note, ops)
            broken = int(mates_report.get("newly_broken_count") or 0)
            mates_newly_broken = broken if mates_report["status"] == "ok" else None
            if revert_if_mates_break and mates_report["status"] != "ok":
                raise ReplaceBodyError("mates", "替换后无法读取配合状态，无法确认配合没断: "
                                       + str(mates_report.get("message")), {"mates": mates_report})
            if revert_if_mates_break and broken:
                raise ReplaceBodyError(
                    "mates", f"替换后有 {broken} 个配合断开（revert_if_mates_break=true，已恢复零件、未保存）",
                    {"mates": mates_report})
            if revert_if_mates_break:
                unconfirmed = _unconfirmed_mates(mates_report)
                if unconfirmed:
                    raise ReplaceBodyError(
                        "mates", "替换后无法确认配合没断（revert_if_mates_break=true，已恢复零件、未保存）: " + unconfirmed,
                        {"mates": mates_report})
            if baseline_warning:
                warnings.append(baseline_warning)
            already = int(mates_report.get("already_abnormal_count") or 0)
            if not rebuilt:
                # 318 实测：配合本来就断着（51）时装配体重建本来就返回 False，再替换一次不能因此算失败
                if not (broken or already or not baseline_rebuild_ok):
                    raise ReplaceBodyError("parent", "父装配体重建失败，且没有断开的配合能解释",
                                           {"mates": mates_report})
                warnings.append(f"父装配体重建返回失败，原因多半是断开的配合（新断 {broken} 个、替换前就有问题 "
                                f"{already} 个）" + ("；替换前重建就已失败" if not baseline_rebuild_ok else ""))
            if broken:
                warnings.append(f"{broken} 个配合断开（引用了旧实体的面/边），保存后需要重新配合，清单见 parent.mates")
            elif mates_report["status"] != "ok":
                warnings.append("没能比较配合前后状态: " + str(mates_report.get("message")))
            else:
                unconfirmed = _unconfirmed_mates(mates_report)
                if unconfirmed:
                    warnings.append("有配合没能确认前后状态: " + unconfirmed)
            report = ops.interference(parent)
            parent_info = {
                "path": _path_of(parent), "rebuild_ok": rebuilt, "mates": mates_report,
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

        state["saved"] = True  # 从这里起零件已存盘：之后任何异常都不能再触发恢复或“从备份恢复”的建议
        try:
            part_title = str(_g(model, "GetTitle") or "")  # 关 STEP 之前读好：零件万一被关掉再读会抛
        except Exception:
            part_title = ""
        result: Dict[str, Any] = {
            "status": "ok",
            "part": {"path": part_file, "title": part_title},
            "backup": {"path": state["backup"]},
            "replaced_feature": old_name,
            "step": {"path": step_path, **step_metrics},
            "before": before,
            "after": after,
            "readback": {k: diff[k] for k in ("volume_diff_mm3", "bbox_max_diff_mm", "face_count_match")},
            "parent": parent_info,
            "save": {"ok": True, "read_only_before": read_only, "set_writable_called": read_only},
            "step_document_closed": None,
            "warnings": warnings,
        }
        if parent is not None:
            result["mates_newly_broken"] = mates_newly_broken  # 顶层计数；None 表示没能比较
        state["ok_result"] = result
        if step_opened:
            step_opened = False
            try:
                closed, note = _close_step(sw, step_model, part_file, step_path, ops)
            except Exception as exc:
                closed, note = False, f"关闭 STEP 临时文档出错: {exc}"
            result["step_document_closed"] = closed
            if note:
                warnings.append(note)
        return result
    except Exception as exc:
        return _failure(sw, exc, state, model, ops, step_model if step_opened else None,
                        part_file, step_path, before=before, old_name=old_name, parent=parent)


def _failure(sw: Any, exc: Exception, state: Dict[str, Any], model: Any, ops: ReplaceOps,
             step_model: Any, part_file: str, step_path: str, *, before: Optional[Dict[str, Any]],
             old_name: str, parent: Any) -> Dict[str, Any]:
    """失败收尾：重载零件恢复（不保存）并回读核对、关掉自己开的 STEP 文档，说明停在哪、备份在哪、零件改没改。"""
    stage = getattr(exc, "stage", state["stage"])
    if state.get("saved") and state.get("ok_result"):
        # 保存已经成功，之后的异常只是收尾出错：不重载（重载会丢掉刚存盘的结果），照实返回成功
        result = dict(state["ok_result"])
        result["warnings"] = ["零件已存盘，替换成功，不要从备份恢复；保存之后收尾出现异常: "
                              f"{type(exc).__name__}: {exc}"] + list(result.get("warnings") or [])
        if step_model is not None:
            try:
                closed, note = _close_step(sw, step_model, part_file, step_path, ops)
                result["step_document_closed"] = closed
                if note:
                    result["warnings"].append(note)
            except Exception:
                result["step_document_closed"] = False
        return result
    reverted: Optional[bool] = None
    parent_rebuilt_after_revert = False
    if state["modified"] and model is not None and before is not None:
        try:
            ops.activate(sw, part_file)  # 先切回零件（parent 阶段活动的是装配体）
        except Exception:
            pass  # 切不回也继续恢复，恢复不了回读会发现
        reverted, _fresh = _revert(sw, model, ops, part_file, old_name, before)
        if parent is not None and stage in {"parent", "mates", "save"}:
            try:
                ops.rebuild(parent)  # 零件恢复后让装配体跟着重建
                parent_rebuilt_after_revert = True
            except Exception:
                pass
    step_note = None
    if step_model is not None:
        closed, step_note = _close_step(sw, step_model, part_file, step_path, ops)
    modified_now = bool(state["modified"]) and reverted is not True
    if not state["modified"]:
        advice = "零件没有被改动。"
    elif reverted:
        advice = "零件已从磁盘重新载入，内存里的改动已丢弃（未保存），特征树和实体数已回读核对。"
    else:
        advice = "零件在内存里已被改动且没恢复：请关闭它且不保存，再从备份恢复。"
    if reverted and parent_rebuilt_after_revert:
        # 318 实测：装配体 ForceRebuild3 会把零件和装配体都标成“有未保存修改”，内容其实与磁盘一致
        advice += ("父装配体随后重建过，零件会显示有未保存修改（内容与磁盘一致）；再次替换前先保存该零件"
                   "或关闭不保存，否则会因“有未保存的修改”被拒绝。")
    if state["backup"]:
        advice += f" 备份: {state['backup']}"
    result = {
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
    if step_note:
        result["warnings"] = [step_note]
    result.update(getattr(exc, "details", None) or {})
    return result
