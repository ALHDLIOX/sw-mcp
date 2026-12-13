"""把 STEP 导入当前文档（issue #44）：当前是零件就放进零件，是装配体就存成新零件再插入为组件。

流程：关掉会弹框的导入选项（读原值写状态文件，结束时恢复）→ ``LoadFile4`` 把 STEP 读成一个临时文档 →
取实体副本（可选先合并）→ ``CreateFeatureFromBody3`` 放进目标零件 → 回读实体数、体积、包围盒（mm）
并与 STEP 本身对比 → 关临时文档。读 STEP、指标比较、关临时文档的规则和 ``sw_replace_body`` 共用
（``sw_step_bodies``）：LoadFile4 出来的文档没有路径，先改成一次性唯一标题再按它关；改不了时只有标题唯一且与目标不同名才按标题关，
否则如实报“没关掉”，绝不关到目标（STEP 与零件同名时按标题会关错，#58 真机踩过）。

- 零件分支：不保存、不要求当前文档已保存；对比不符或建特征失败时删掉本次建的特征。
- 装配体分支：新建零件 → 先存到 ``output_dir`` 下（拿到完整路径）→ 同样放进实体 → 保存 → 插入为组件。
  选这条而不是“只支持零件”：装配体里直接要这个件是常见需求，新零件有完整路径，失败时能按路径关。

本模块不依赖 pywin32；会改 SolidWorks 状态的调用集中在 ``ImportOps`` 的默认实现里，测试时整体替换。
标注“真机待验证”的调用没在 SW2024 上跑过。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from scripts import sw_documents as docs
    from scripts import sw_step_bodies as sb
except ImportError:  # 以 scripts 目录为根导入时
    import sw_documents as docs
    import sw_step_bodies as sb

# 读 STEP（含导入选项设置与恢复、状态文件）、实体指标与比较、关临时文档、建/删导入特征都在
# sw_step_bodies，与 sw_replace_body 共用，两个工具读同一份 STEP 得到同样的结果。
STEP_EXTENSIONS = sb.STEP_EXTENSIONS
VOLUME_REL_TOL, VOLUME_ABS_TOL_MM3, BBOX_TOL_MM = sb.VOLUME_REL_TOL, sb.VOLUME_ABS_TOL_MM3, sb.BBOX_TOL_MM
LISTING_LIMIT = sb.LISTING_LIMIT
IMPORT_OPTIONS = sb.IMPORT_OPTIONS

# swBodyOperationType_e.swBodyAdd；318 实测（#63）
SW_BODY_ADD = 15903

_g = sb.com_member
_path_of = sb.path_of
_short = sb.short_list
solid_bodies = sb.solid_bodies
read_body_metrics = sb.read_body_metrics
aggregate_metrics = sb.aggregate_metrics
body_signature = sb.body_signature
compare_metrics = sb.compare_metrics
apply_import_options = sb.apply_import_options
restore_import_options = sb.restore_import_options
recover_leftover_options = sb.recover_leftover_options
option_warnings = sb.option_warnings


class ImportStepError(sb.StepBodiesError):
    """导入失败；``stage`` 是停下的步骤，信息保持简短。"""


# ---- 合并实体 ---------------------------------------------------------------

def merge_pieces(pieces: List[Any], fuse: Callable[[Any, Any], Tuple[List[Any], int]],
                 copy: Callable[[Any], Any], may_touch: Callable[[Any, Any], bool] = lambda a, b: True,
                 errors: Optional[List[str]] = None) -> List[Any]:
    """反复尝试把每个实体并入已有的各块，直到不能再并，与实体顺序无关。

    每次尝试都在副本上做：结果恰好 1 个实体且 errorCode 为 0 才算并成，原块原样保留；
    多于 1 个（不相连）、errorCode 非 0、异常都当作没并成。``may_touch`` 先排除包围盒不相交的组合。
    异常的信息追加进 ``errors``（给了的话），让调用方能报告“布尔出错”而不是悄悄不合并。
    """
    blocks: List[Any] = []
    for piece in pieces:
        current, merged = piece, True
        while merged:
            merged = False
            for index, block in enumerate(blocks):
                if not may_touch(block, current):
                    continue
                try:
                    left, right = copy(block), copy(current)
                    if left is None or right is None:
                        continue
                    result, code = fuse(left, right)
                except Exception as exc:
                    if errors is not None:
                        errors.append(f"{type(exc).__name__}: {exc}"[:200])
                    continue
                if code == 0 and len(result) == 1:
                    blocks.pop(index)
                    current, merged = result[0], True
                    break
        blocks.append(current)
    return blocks


def _boxes_touch(a: Any, b: Any, cache: Optional[Dict[int, Dict[str, Any]]] = None) -> bool:
    """两个实体的包围盒是否相交或贴合（容差 1e-3 mm）；每个实体的包围盒只读一次（``cache``）。
    读不出来就当“可能相交”，让真正的布尔去判断。"""
    cache = cache if cache is not None else {}
    try:
        for body in (a, b):
            if id(body) not in cache:
                cache[id(body)] = read_body_metrics(body)
    except Exception:
        return True
    first, second = cache[id(a)], cache[id(b)]
    return all(first["bbox_min_mm"][k] <= second["bbox_max_mm"][k] + 1e-3
               and second["bbox_min_mm"][k] <= first["bbox_max_mm"][k] + 1e-3 for k in range(3))


def check_merge(step_metrics: Dict[str, Any], step_bodies_volume: Sequence[float], merged: Dict[str, Any]) -> List[str]:
    """合并结果的便宜核对：总包围盒不变；总体积不大于 STEP 总体积、不小于最大的单块。"""
    problems: List[str] = []
    box_diff = max(abs(a - b) for a, b in zip(merged["bbox_min_mm"] + merged["bbox_max_mm"],
                                              step_metrics["bbox_min_mm"] + step_metrics["bbox_max_mm"]))
    if box_diff > BBOX_TOL_MM:
        problems.append(f"合并后总包围盒偏差 {box_diff:.6f} mm")
    tol = max(VOLUME_ABS_TOL_MM3, VOLUME_REL_TOL * step_metrics["volume_mm3"])
    if merged["volume_mm3"] > step_metrics["volume_mm3"] + tol:
        problems.append("合并后总体积比 STEP 总体积还大")
    if merged["volume_mm3"] < max(step_bodies_volume) - tol:
        problems.append("合并后总体积比 STEP 里最大的单个实体还小")
    return problems


# ---- 会改 SolidWorks 状态的调用（真机待验证，测试里整体替换）-------------------

def _new_part(sw: Any) -> Any:
    from scripts.sw_connect import new_document  # noqa: PLC0415
    return new_document(sw, "part")


def _save_as(model: Any, path: str) -> bool:
    from scripts.sw_connect import save_document  # noqa: PLC0415
    return bool(save_document(model, path))


def _save(model: Any) -> bool:
    from scripts.sw_connect import save_document  # noqa: PLC0415
    return bool(save_document(model))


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


def _active_doc(sw: Any) -> Any:
    return docs.read_active_document(sw)


def _copy_body(body: Any) -> Any:
    return body.Copy()


def _as_dispatch(obj: Any) -> Any:
    """动态绑定下 Operations2 结果里是裸 PyIDispatch，包一层 Dispatch 才能继续调用成员。"""
    if type(obj).__name__ == "PyIDispatch":
        import win32com.client  # noqa: PLC0415
        return win32com.client.Dispatch(obj)
    return obj


def _fuse(main: Any, tool: Any) -> Tuple[List[Any], int]:
    """IBody2.Operations2(swBodyAdd, tool, errorCode)：返回 (结果实体列表, errorCode)。

    318 实测（SW 2024，#63）：errorCode 是 [out] 参数，传 ``VARIANT(VT_BYREF | VT_I4)`` 会在 pywin32 的
    InvokeTypes 里抛 TypeError（前期、动态绑定都一样），合并因此从不生效；要传普通的 0，返回值是
    (实体元组, errorCode)。相连的两块返回 1 个实体，不相连的返回 2 个，errorCode 都是 0。
    """
    result = main.Operations2(SW_BODY_ADD, tool, 0)
    code: Any = 0
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
        result, code = result
    if result is None:
        items: List[Any] = []
    elif isinstance(result, (tuple, list)):
        items = list(result)
    else:
        items = [result]
    return [_as_dispatch(b) for b in items if b is not None], int(code or 0)


def _rollback_at_end(model: Any) -> Optional[bool]:
    """回退控制棒是否在特征树末端：任一特征 IsRolledBack 为真就不在。

    真机待验证：IFeature.IsRolledBack 这个成员名（没有该成员时返回 None＝无法确认）。
    """
    feature = _g(model, "FirstFeature")
    while feature is not None:
        try:
            if bool(_g(feature, "IsRolledBack")):
                return False
        except AttributeError:
            return None
        feature = _g(feature, "GetNextFeature")
    return True


def _feature_names(model: Any) -> List[str]:
    names: List[str] = []
    feature = _g(model, "FirstFeature")
    while feature is not None:
        names.append(str(_g(feature, "Name") or ""))
        feature = _g(feature, "GetNextFeature")
    return names


@dataclass
class ImportOps(sb.OptionOps):
    """可整体替换的 COM 调用集合；默认实现是真机路径。系统选项的读写（``resolve_option`` 等）继承自 ``OptionOps``。"""

    load_step: Callable[[Any, str], Any] = sb.load_step_raw
    new_part: Callable[[Any], Any] = _new_part
    save_as: Callable[[Any, str], bool] = _save_as
    save: Callable[[Any], bool] = _save
    close_by_name: Callable[[Any, str], Any] = docs.close_by_name
    activate: Callable[[Any, Any], None] = _activate
    active_doc: Callable[[Any], Any] = _active_doc
    rollback_at_end: Callable[[Any], Optional[bool]] = _rollback_at_end
    copy_body: Callable[[Any], Any] = _copy_body
    fuse: Callable[[Any, Any], Tuple[List[Any], int]] = _fuse
    create_feature: Callable[[Any, Any], Any] = sb.create_feature_from_body
    rebuild: Callable[[Any], bool] = sb.rebuild
    delete_feature: Callable[[Any, Any], None] = sb.delete_feature
    feature_names: Callable[[Any], List[str]] = _feature_names
    remove_file: Callable[[str], None] = lambda path: os.path.exists(path) and os.remove(path)


# ---- 临时文档 ---------------------------------------------------------------

def _still_open(sw: Any, target: Any) -> bool:
    """目标文档还在已打开文档里：有路径按路径找，没路径（未保存）按标题找。"""
    path = docs.normalize_path(_path_of(target))
    title = str(_g(target, "GetTitle") or "")
    for m in docs.read_open_documents(sw):
        if path:
            if docs.normalize_path(_path_of(m)) == path:
                return True
        elif not _path_of(m) and str(_g(m, "GetTitle") or "") == title:
            return True
    return False


def _protect_name(target: Any) -> str:
    """关 STEP 临时文档时要保护的目标：有路径用路径，没保存用标题。"""
    return _path_of(target) or str(_g(target, "GetTitle") or "")


def close_step_document(sw: Any, ops: ImportOps, model: Any, step_path: str, target: Any) -> Tuple[bool, Optional[str]]:
    """关掉自己读进来的 STEP 临时文档并回读核对（规则和 318 实测见 ``sw_step_bodies.close_temp_document``）。

    ``target`` 是要保护的文档（零件分支是当前零件；装配体分支是装配体，没有就传 None）。
    """
    protect = _protect_name(target) if target is not None else ""
    return sb.close_and_verify(
        sw, model, lambda: sb.close_temp_document(sw, model, step_path, protect, ops.close_by_name),
        (lambda: _still_open(sw, target)) if target is not None else (lambda: True))


def close_saved_document(sw: Any, ops: ImportOps, model: Any, protect: Any = None) -> Tuple[bool, Optional[str]]:
    """按完整路径关一个已有路径的文档（装配体分支存好的新零件）并回读核对。"""
    path = _path_of(model)
    return sb.close_and_verify(
        sw, model, lambda: ops.close_by_name(sw, path),
        (lambda: _still_open(sw, protect)) if protect is not None else (lambda: True))


def _load_temp_document(sw: Any, step_path: str, ops: ImportOps, use_3d: bool,
                        report: Dict[str, Any]) -> Tuple[Any, bool]:
    """在“不弹框”的导入选项下读 STEP；选项无论成败都恢复（结果写进 ``report``）。返回 (文档, 是否本次新开)。"""
    before = sb.doc_counts(sw)
    model = sb.load_step_with_options(sw, step_path, ops, use_3d, report, ops.load_step)
    if model is None:
        raise ImportStepError("load_step", "读取 STEP 失败")
    return model, sb.opened_new_document(before, sb.doc_counts(sw))  # 只关自己开的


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


def _prepare_pieces(bodies: List[Any], step_metrics: Dict[str, Any], merge: bool,
                    ops: ImportOps) -> Tuple[List[Any], Dict[str, Any], Dict[str, Any]]:
    """取实体副本；合并时先在内存里并成尽量少的实体。

    返回 (要建特征的实体, 它们的合计指标, 合并说明)。合并结果没通过核对时退回不合并的副本，说明里写原因。
    """
    copies = []
    for body in bodies:
        copy = ops.copy_body(body)
        if copy is None:
            raise ImportStepError("load_step", "STEP 实体 Copy 失败")
        copies.append(copy)
    info: Dict[str, Any] = {"effective": False, "fallback_reason": None, "fuse_errors": []}
    pieces = copies
    if merge:
        box_cache: Dict[int, Dict[str, Any]] = {}
        merged = merge_pieces(copies, ops.fuse, ops.copy_body, lambda a, b: _boxes_touch(a, b, box_cache),
                              errors=info["fuse_errors"])
        merged_metrics = aggregate_metrics([read_body_metrics(p) for p in merged])
        volumes = [read_body_metrics(b)["volume_mm3"] for b in bodies]
        problems = check_merge(step_metrics, volumes, merged_metrics)
        if problems:
            info["fallback_reason"] = "；".join(problems) + "，已改为不合并"
        else:
            pieces, info["effective"] = merged, True
    metrics = aggregate_metrics([read_body_metrics(p) for p in pieces])
    return pieces, metrics, info


# ---- 主流程 -----------------------------------------------------------------

def _same_document(a: Any, b: Any) -> bool:
    """两个文档是不是同一个：有路径比路径，都没路径比标题（COM 包装对象不能直接比）。"""
    path_a, path_b = docs.normalize_path(_path_of(a)), docs.normalize_path(_path_of(b))
    if path_a or path_b:
        return path_a == path_b
    return str(_g(a, "GetTitle") or "") == str(_g(b, "GetTitle") or "")


def _title_is_unique(sw: Any, model: Any) -> bool:
    title = str(_g(model, "GetTitle") or "")
    return sum(1 for m in docs.read_open_documents(sw) if str(_g(m, "GetTitle") or "") == title) == 1


def check_active(sw: Any, ops: ImportOps, expect: Any) -> Optional[bool]:
    """活动文档是不是 expect：是 True，不是 False；没路径且标题不唯一时说不准，返回 None。"""
    current = ops.active_doc(sw)
    if current is None:
        return False
    if not _path_of(expect) and not _title_is_unique(sw, expect):
        return None
    return _same_document(current, expect)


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
    ctx: Dict[str, Any] = {"temp": None, "step": "", "target": None, "new_file": "", "options": {}, "notes": []}
    try:
        return _run(sw, active, step_path, merge, use_3d_interconnect, output_dir, part_name, insert, ops, state, ctx)
    except Exception as exc:
        return _failure(sw, exc, state, ctx, ops, active)


def _run(sw, active, step_path, merge, use_3d, output_dir, part_name, insert, ops, state, ctx):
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
        ctx["new_file"] = _new_part_path(sw, text, output_dir, part_name)
        if insert is None:
            raise ImportStepError("resolve", "装配体分支缺少插入组件的方法")
    else:
        at_end = ops.rollback_at_end(active)
        if at_end is False:
            raise ImportStepError("resolve", "零件的回退控制棒不在特征树末端；请先把它移到末端再导入，避免新实体插在中间")
        if at_end is None:
            ctx["notes"].append("没能确认回退控制棒在末端；若不在末端，新实体会插在中间，请核对特征树")
    new_file = ctx["new_file"]

    state["stage"] = "load_step"
    temp, opened_here = _load_temp_document(sw, text, ops, use_3d, ctx["options"])
    if opened_here:
        ctx["temp"], ctx["step"] = temp, text  # 登记自己开的临时文档：之后任何失败收尾都要关它
    elif _same_document(temp, active):
        raise ImportStepError("load_step", "这份 STEP 已经作为文档打开，且就是当前活动文档；会把自己再复制一遍，已停止")
    if int(_g(temp, "GetType")) != 1:
        raise ImportStepError("load_step", "STEP 含装配结构，读出来不是零件；当前只支持单个零件型 STEP")
    bodies = solid_bodies(temp)
    if not bodies:
        raise ImportStepError("load_step", "STEP 里没有读到实体")
    step_metrics = aggregate_metrics([read_body_metrics(b) for b in bodies])
    pieces, expected, merge_info = _prepare_pieces(bodies, step_metrics, merge, ops)

    if assembly and ctx["temp"] is not None:
        # 实体副本已取完：趁还没有同名文档，先关掉临时文档。默认新零件名就是 STEP 文件名，而临时文档标题是
        # “<STEP 名>.SLDPRT”，等新零件另存之后再关就会因同名关不掉。318 实测（#63）：关掉后副本仍可用于建特征。
        state["stage"] = "close_temp"
        closed, note = close_step_document(sw, ops, ctx["temp"], text, active)
        ctx["temp_closed"] = closed
        if closed:
            ctx["temp"] = None
        else:
            ctx["notes"].append(note)
            ctx["early_note"] = note
            if sb.doc_stem(str(_g(temp, "GetTitle") or "")) == sb.doc_stem(new_file):
                raise ImportStepError("close_temp", "STEP 临时文档没关掉，且与要存的新零件同名（SolidWorks 不允许同名文档并存）；"
                                      "请换 part_name，或先手动关闭这个临时文档")

    if assembly:
        state["stage"] = "new_part"
        target = ctx["target"] = ops.new_part(sw)
        if target is None:
            raise ImportStepError("new_part", "新建零件失败")
        if os.path.exists(new_file):  # 离 resolve 检查隔了整段 LoadFile4，另存会静默覆盖，所以再查一次
            raise ImportStepError("new_part", f"目标零件文件已存在，不覆盖: {new_file}")
        saved_ok = ops.save_as(target, new_file)
        state["new_file_created"] = os.path.exists(new_file)  # 上面刚确认过不存在：现在有了就是本次写出的，失败也要能清理
        if not saved_ok or not _path_of(target):
            raise ImportStepError("new_part", f"新零件另存失败: {new_file}")
    else:
        target = ctx["target"] = active
    state["names_before"] = ops.feature_names(target)

    state["stage"] = "create_feature"
    ops.activate(sw, target)
    imported = _import_into_part(target, pieces, ops, state["created"])

    state["stage"] = "verify"
    # 没合并（或合并退回）时对比 STEP 本身；合并后体积可能因重叠少一点，对比合并后的副本，STEP 的数字照样返回
    diff = compare_metrics(expected if merge_info["effective"] else step_metrics, imported["new"])
    if diff["problems"]:
        raise ImportStepError("verify", "回读与 STEP 不一致: " + "；".join(diff["problems"]))

    result: Dict[str, Any] = {
        "status": "ok",
        "mode": "assembly" if assembly else "part",
        "step": {"path": text, **step_metrics},
        "imported": {**imported["new"], "feature_names": imported["feature_names"]},
        "readback": {k: diff[k] for k in ("volume_diff_mm3", "bbox_max_diff_mm", "body_count_match", "face_count_match")},
        "merge": {"requested": bool(merge), "pieces_before": len(bodies), "pieces_after": len(pieces),
                  "fallback_reason": merge_info["fallback_reason"], "fuse_errors": len(merge_info["fuse_errors"]),
                  "volume_lost_to_overlap_mm3": round(step_metrics["volume_mm3"] - expected["volume_mm3"], 6)},
        "part_body_count": {"before": imported["before_count"], "after": imported["after_count"]},
        "options": ctx["options"],
        "warnings": list(ctx["notes"]),
    }
    if merge_info["fuse_errors"]:
        result["warnings"].append(f"合并时有 {len(merge_info['fuse_errors'])} 次布尔运算出错，出错的组合按没并成处理"
                                  f"（第一个: {merge_info['fuse_errors'][0]}）")
    if assembly:
        state["stage"] = "save"
        if not ops.save(target):
            raise ImportStepError("save", f"新零件保存失败: {new_file}")
        state["stage"] = "insert"
        result["part_path"] = new_file
        ops.activate(sw, active)  # 插入前把装配体切回前台：AddComponent 作用于活动文档
        if check_active(sw, ops, active) is False:
            raise ImportStepError("insert", "装配体没能切回前台，已停止插入（避免插进新零件）")
        result["component"] = insert(new_file)

    state["stage"] = "close_temp"
    if "temp_closed" in ctx:
        result["temp_document_closed"] = ctx["temp_closed"]  # 装配体分支已经提前关过
    if ctx["temp"] is not None:
        closed, note = close_step_document(sw, ops, ctx["temp"], ctx["step"], active if assembly else target)
        result["temp_document_closed"] = closed
        if closed:
            ctx["temp"] = None
            if ctx.get("early_note") in result["warnings"]:  # 提前关失败、这次关成了：别留着矛盾的提醒
                result["warnings"].remove(ctx["early_note"])
                result["warnings"].append("STEP 临时文档提前关闭失败，结束时已关掉")
        if note and note not in result["warnings"]:
            result["warnings"].append(note)
    if not assembly:
        result["document_note"] = "已加入当前零件，未保存"
    verified: Optional[bool] = None
    try:  # 导入已经成功：这里的异常只算提醒，不能连累前面的结果
        ops.activate(sw, active)  # 结束前把活动文档切回目标，并回读核对
        verified = check_active(sw, ops, active)
    except Exception as exc:
        result["warnings"].append(f"结束时切回目标文档出错: {exc}")
    result["active_document"] = {"title": str(_g(active, "GetTitle") or ""), "is_target": verified}
    if verified is False:
        result["warnings"].append("结束时活动文档不是目标文档，下一步操作前请先激活目标")
    result["warnings"].extend(option_warnings(ctx["options"]))
    return result


def _new_part_path(sw: Any, step_path: str, output_dir: Optional[str], part_name: Optional[str]) -> str:
    """装配体分支新零件的完整路径；目录必须已存在、文件不能已存在、不能与已打开文档同文件名。"""
    if not output_dir or not os.path.isdir(output_dir):
        raise ImportStepError("resolve", "装配体里导入需要已存在的 output_dir（新零件存放目录）")
    stem = (part_name or os.path.splitext(os.path.basename(step_path))[0]).strip()
    if not stem or any(ch in stem for ch in '/\\:*?"<>|'):
        raise ImportStepError("resolve", "part_name 不是合法的文件名")
    path = os.path.join(output_dir, stem + ".SLDPRT")
    if os.path.exists(path):
        raise ImportStepError("resolve", f"目标零件文件已存在，不覆盖: {path}")
    wanted = (stem + ".sldprt").casefold()
    for model in docs.read_open_documents(sw):
        opened = _path_of(model)
        if opened and os.path.basename(opened.replace("\\", "/")).casefold() == wanted:
            raise ImportStepError("resolve", f"已打开的文档里有同名文件 {stem}.SLDPRT（SolidWorks 不允许同名文档并存），请换 part_name")
    return path


def close_unsaved_by_unique_title(sw: Any, ops: ImportOps, model: Any) -> Tuple[bool, Optional[str]]:
    """关掉还没有路径的新建零件（另存失败后）：只有标题唯一才按标题关，关后回读。"""
    title = str(_g(model, "GetTitle") or "")
    if _path_of(model):
        return False, "目标已有路径，不能按标题关"
    before = sb.doc_counts(sw)
    if sum(v for k, v in before.items() if k[0] == title) != 1:
        return False, f"新建的零件 {title} 没关掉（标题不唯一），请手动关闭（不保存）"
    try:
        ops.close_by_name(sw, title)
        after = sb.doc_counts(sw)
    except Exception as exc:
        return False, f"关闭新建的零件 {title} 出错: {exc}"
    if any(k[0] == title for k in after) or any(after.get(k, 0) < v for k, v in before.items() if k[0] != title):
        return False, f"关闭新建的零件 {title} 后回读不对，请检查已打开的文档"
    return True, None


def _discard_new_part(sw: Any, ops: ImportOps, state: Dict[str, Any], target: Any, new_file: str) -> Tuple[bool, Optional[str]]:
    """丢弃装配体分支里还没成品的新零件：关掉；是本次存出来的空壳 / 半成品文件就删掉。"""
    if _path_of(target):
        closed, note = close_saved_document(sw, ops, target)
    else:
        closed, note = close_unsaved_by_unique_title(sw, ops, target)
    if closed and state["new_file_created"]:
        ops.remove_file(new_file)  # 只删本次自己存出来的文件，绝不碰事先就存在的
    return closed, note


def _failure(sw: Any, exc: Exception, state: Dict[str, Any], ctx: Dict[str, Any], ops: ImportOps,
             active: Any) -> Dict[str, Any]:
    """失败收尾，按分支和阶段区分：

    - 零件分支：删掉本次建的特征并回读特征树，当前零件按“未改动 / 已撤回 / 没撤干净”说明。
    - 装配体分支：新零件只是中间产物。insert（及之后）阶段失败时它已存好且内容与磁盘一致，原样保留、不回滚；
      其余阶段（含 save，此时磁盘上只是导入前另存的空壳）一律关掉并删掉本次存出的文件。
    - 两个分支都关掉自己开的临时文档（规则见 ``sw_step_bodies.close_temp_document``）。
    """
    stage = getattr(exc, "stage", state["stage"])
    target, new_file, assembly = ctx["target"], ctx["new_file"], bool(ctx["new_file"])
    rolled_back: Optional[bool] = None
    if not assembly and state["created"] and target is not None and state["names_before"] is not None:
        rolled_back = _rollback(target, state["created"], ops, state["names_before"])
    temp_closed: Optional[bool] = ctx.get("temp_closed")  # 装配体分支提前关过的结果
    if ctx["temp"] is not None:
        temp_closed = close_step_document(sw, ops, ctx["temp"], ctx["step"], active if assembly else target)[0]
    payload: Dict[str, Any] = {
        "status": "error", "error_type": type(exc).__name__, "stage": stage, "message": str(exc),
        "rolled_back": rolled_back, "temp_document_closed": temp_closed, "options": ctx["options"],
        "warnings": option_warnings(ctx["options"]),
    }
    if assembly and target is not None and stage in {"insert", "close_temp"}:
        payload["new_part_path"] = new_file
        payload["recovery"] = ("新零件完好（内容与磁盘一致），已保留且未回滚；装配体里可能已留下组件，"
                               "请先检查并清理，再决定是否重试，不要直接重复插入。")
    elif assembly and target is not None:
        closed, note = _discard_new_part(sw, ops, state, target, new_file)
        payload["new_part_removed"] = closed
        payload["recovery"] = "装配体没有被改动，新建的零件已关闭并删除。" if closed else (
            "装配体没有被改动，但新建的零件没能清理: " + str(note))
    elif assembly:
        payload["recovery"] = "装配体没有被改动。"
    elif not state["created"]:
        try:  # resolve 阶段在装配体里就失败时还没有 new_file，按活动文档类型说
            is_asm = int(_g(active, "GetType")) == 2
        except Exception:
            is_asm = False
        payload["recovery"] = "装配体没有被改动。" if is_asm else "当前零件没有被改动。"
    elif rolled_back:
        payload["recovery"] = "本次建的特征已删除（未保存）。"
    else:
        payload["recovery"] = "本次建的特征没能确认删干净：请在特征树里检查，必要时撤销或关闭不保存。"
    if payload["warnings"]:
        payload["recovery"] += " " + " ".join(payload["warnings"])
    return payload
