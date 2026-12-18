"""已打开文档的枚举与切换激活。

COM 调用都收口在本模块的小函数里，真机上属性/方法形态不确定的地方
（标注“真机待验证”）可以在测试里注入替身，也方便真机验证时单点修正。
"""
from __future__ import annotations

import os
import posixpath
from typing import Any, Callable, Dict, List, Optional

_UNSET = object()


def get_com_member(obj, name, default=_UNSET):
    """属性/方法两种形态都兼容地读取 COM 成员。

    不直接复用 sw_connect.get_com_member：后者所在模块导入时要装 pywin32，
    会让本模块无法在非 Windows 上离线测试。真机待验证：dynamic.Dispatch 下
    成员为属性时直接取值，为方法时调用。
    """
    try:
        member = getattr(obj, name)
    except AttributeError:
        if default is not _UNSET:
            return default
        raise
    if not callable(member):
        return member
    try:
        return member()
    except Exception as exc:
        # pywin32 动态分发下属性可能表现为“伪可调用”，调用默认成员会报找不到成员，
        # 此时成员本身就是要读的值（与 sw_connect.get_com_member 一致）。
        message = str(exc)
        if "-2147352573" in message or "找不到成员" in message or "Member not found" in message:
            return member
        raise


class DocumentNotOpenError(RuntimeError):
    """目标文档未打开，且调用方没有允许自动打开。"""


class ActivationMismatchError(RuntimeError):
    """ActivateDoc3 之后回读的活动文档与目标不一致。"""


class AmbiguousDocumentError(RuntimeError):
    """只给了文件名，已打开文档里有多个同名文件。"""


# 错误信息里最多列出的文档数（issue #41：几十个文档全列出来太长）
LISTING_LIMIT = 10


def _short_listing(items: List[str], limit: int = LISTING_LIMIT) -> str:
    """列出前 limit 项并注明总数。"""
    if not items:
        return "无"
    shown = ", ".join(items[:limit])
    if len(items) > limit:
        return f"共 {len(items)} 个，前 {limit} 个: {shown}"
    return f"共 {len(items)} 个: {shown}"


def is_bare_file_name(path: Any) -> bool:
    """只有文件名、不含目录（展开环境变量和 ~ 之后看）。"""
    text = os.path.expanduser(os.path.expandvars(str(path or ""))).strip()
    return bool(text) and not any(ch in text for ch in "/\\:")


def normalize_path(path: Any) -> str:
    """统一分隔符、折叠 ``.``/``..``、不分大小写，用于路径比较。空值返回空串。"""
    if not path:
        return ""
    text = os.path.expanduser(os.path.expandvars(str(path))).strip().replace("\\", "/")
    return posixpath.normpath(text).casefold() if text else ""


# ---- 可注入的 COM 小函数（真机待验证） -------------------------------------

def read_open_documents(sw, *, strict=False) -> List[Any]:
    """返回已打开文档对象列表。

    真机待验证：``GetDocuments`` 在 dynamic.Dispatch 下是属性还是方法
    （get_com_member 两种都兼容），无文档时可能返回 None。
    """
    documents = get_com_member(sw, "GetDocuments", _UNSET if strict else None)
    return [] if documents is None else list(documents)


def read_active_document(sw) -> Optional[Any]:
    """返回当前活动文档，没有则 None。真机待验证：``ActiveDoc`` 属性/方法形态。"""
    return get_com_member(sw, "ActiveDoc", default=None)


def read_needs_rebuild(model) -> Optional[bool]:
    """NeedsRebuild2 不可用时保留未知状态。"""
    try:
        value = get_com_member(get_com_member(model, "Extension"), "NeedsRebuild2")
        return bool(value) if isinstance(value, int) else None
    except Exception:
        return None


def read_save_flag(model) -> bool:
    """文档是否有未保存修改。真机待验证：``GetSaveFlag`` 的返回值与属性/方法形态。"""
    return bool(get_com_member(model, "GetSaveFlag"))


def read_visible(model) -> bool:
    """文档窗口是否可见（IModelDoc2.Visible）。真机待验证：属性/方法形态；读不到按可见处理。"""
    try:
        return bool(get_com_member(model, "Visible", True))
    except Exception:
        return True


def read_read_only(model) -> bool:
    """文档是否只读。真机待验证：``IsOpenedReadOnly`` 的属性/方法形态。"""
    return bool(get_com_member(model, "IsOpenedReadOnly", False) or
                get_com_member(model, "GetReadOnlyState", False))


def read_component_paths(model) -> Optional[set]:
    """装配体各层组件的文件路径（``normalize_path`` 规范化）；读不到返回 None。

    ``GetComponents(False)`` 返回所有层级的组件。只用来判断“哪些已打开文档属于这个装配体”，
    读不到时调用方退回旧判定（所有非顶层文档都算候选）。
    """
    try:
        components = model.GetComponents(False)
    except Exception:
        return None
    paths = set()
    for component in components or ():
        try:
            path = normalize_path(get_com_member(component, "GetPathName"))
        except Exception:
            return None
        if path:
            paths.add(path)
    return paths


def read_top_level_paths(sw) -> set:
    """不是任何已打开装配体的组件的文档路径集合。

    复用 sw_connect.top_level_documents；该模块导入时依赖 pywin32，故延迟导入，
    离线测试通过 ``top_level`` 参数注入。真机待验证：判定在真实装配体上的结果。
    """
    from scripts.sw_connect import top_level_documents
    return {normalize_path(get_com_member(d, "GetPathName")) for d in top_level_documents(sw)}


def activate_by_name(sw, name: str) -> Any:
    """按名称（标题或完整路径）调用 ``ActivateDoc3``，返回其原始返回值。

    真机待验证：``ActivateDoc3(Name, UseUserPreferences, Option, Errors)`` 的 by-ref
    ``Errors`` 参数在 dynamic.Dispatch 下是否需要 VARIANT 包装；
    Option 取 swRebuildOnActivation_e.swDontRebuildActiveDoc(=1)。
    """
    return sw.ActivateDoc3(name, True, 1, None)


# ---- 对外函数 --------------------------------------------------------------

def _describe(model) -> Dict[str, Any]:
    path = str(get_com_member(model, "GetPathName") or "")
    return {
        "title": str(get_com_member(model, "GetTitle") or ""),
        "path": path,
        "type": get_com_member(model, "GetType"),
        "dirty": read_save_flag(model),
        "needs_rebuild": read_needs_rebuild(model),
        "read_only": read_read_only(model),
    }


def list_documents(sw, *, documents: Callable = read_open_documents,
                   active: Callable = read_active_document,
                   top_level: Callable = read_top_level_paths,
                   with_visible: bool = False) -> Dict[str, Any]:
    """列出已打开文档，并标出活动文档；``top_level`` 为 False 表示它是某个已打开装配体的组件（即使也单独开了窗口）。

    未保存的新文档没有路径，用标题区分（active 以对象标题比对）。
    """
    active_model = active(sw)
    active_title = str(get_com_member(active_model, "GetTitle") or "") if active_model is not None else ""
    active_path = str(get_com_member(active_model, "GetPathName") or "") if active_model is not None else ""
    models = documents(sw)
    top_paths = top_level(sw)
    items: List[Dict[str, Any]] = []
    for model in models:
        info = _describe(model)
        if with_visible:  # 汇总/分页时输出；数据少时由 shape_documents 去掉
            info["visible"] = read_visible(model)
        # 无路径的未保存新文档一定是用户新建的，算顶层
        info["top_level"] = (not info["path"]) or normalize_path(info["path"]) in top_paths
        if active_model is not None:
            if info["path"] or active_path:
                info["active"] = normalize_path(info["path"]) == normalize_path(active_path)
            else:
                info["active"] = info["title"] == active_title
        else:
            info["active"] = False
        items.append(info)
    return {"documents": items, "needs_rebuild_count": sum(d["needs_rebuild"] is True for d in items),
            "active_path": active_path if active_model is not None else None}


def activate_document(sw, path: str, *, open_if_needed: bool = False,
                      open_fn: Optional[Callable[[Any, str], Any]] = None,
                      documents: Callable = read_open_documents,
                      active: Callable = read_active_document,
                      activate: Callable = activate_by_name) -> Dict[str, Any]:
    """把已打开文档切到前台，并回读 ActiveDoc 路径核对。

    - ``path`` 可以是完整路径，也可以只给文件名（不分大小写）：文件名唯一匹配时激活，
      多个匹配抛 AmbiguousDocumentError 并只列匹配项。
    - 已打开：``ActivateDoc3``。
    - 未打开且 ``open_if_needed`` 为假：抛 DocumentNotOpenError，列出已打开文档的文件名（截断）。
    - 未打开且为真：用 ``open_fn(sw, path)``（现有 open_document）打开后再核对；只给文件名时不能打开。
    """
    target = normalize_path(path)
    if not target:
        raise ValueError("path 不能为空")
    models = documents(sw)
    found = find_open_document(models, path)
    if found is not None:
        target = normalize_path(get_com_member(found, "GetPathName"))
    elif is_bare_file_name(path) and open_if_needed:
        raise DocumentNotOpenError(f"文档未打开: {path}。只给文件名时无法打开，请给完整路径。")
    opened = False
    if found is None:
        if not open_if_needed:
            raise not_open_error(models, path)
        if open_fn is None:
            raise ValueError("open_if_needed 需要提供 open_fn")
        open_fn(sw, path)
        opened = True
        found = _find(documents(sw), target)
        if found is None:
            raise ActivationMismatchError(f"打开后仍未在已打开文档中找到: {path}")
    title = str(get_com_member(found, "GetTitle") or "")
    _activate_and_verify(sw, found, lambda: normalize_path(_active_path(sw, active)) == target,
                         activate, active, path)
    return {"status": "ok", "activated_path": _active_path(sw, active), "title": title, "opened": opened}


def ensure_active(sw, model, *, active: Callable = read_active_document,
                  activate: Callable = activate_by_name) -> None:
    """让 ``model`` 成为活动文档：已经是就不动，否则激活并回读 ActiveDoc，仍不是则抛 ActivationMismatchError。"""
    if _is_active(sw, model, active):
        return
    label = str(get_com_member(model, "GetPathName") or "") or str(get_com_member(model, "GetTitle") or "")
    _activate_and_verify(sw, model, lambda: _is_active(sw, model, active), activate, active, label)


def _is_active(sw, model, active: Callable) -> bool:
    """按路径比较；两边都没有路径（未保存文档）时按标题比较。"""
    now = active(sw)
    if now is None:
        return False
    path = normalize_path(get_com_member(model, "GetPathName"))
    now_path = normalize_path(get_com_member(now, "GetPathName"))
    if path or now_path:
        return path == now_path
    return str(get_com_member(now, "GetTitle") or "") == str(get_com_member(model, "GetTitle") or "")


def _activate_and_verify(sw, model, is_target: Callable[[], bool], activate: Callable,
                         active: Callable, label: str) -> None:
    activate(sw, str(get_com_member(model, "GetTitle") or ""))
    if is_target():
        return
    # 隐藏扩展名的机器上 X.SLDPRT 与 X.SLDASM 标题可能相同，改用完整路径再试一次
    full_path = str(get_com_member(model, "GetPathName") or "")
    if full_path:
        activate(sw, full_path)
        if is_target():
            return
    raise ActivationMismatchError(
        f"激活后活动文档与目标不符: 期望 {label}，实际 {_active_path(sw, active) or '（无活动文档）'}"
        "（标题重名时可能激活了同名的另一个文档）"
    )


def _active_path(sw, active: Callable) -> str:
    now = active(sw)
    return str(get_com_member(now, "GetPathName") or "") if now is not None else ""


def _file_name(model) -> str:
    """文档文件名（不分大小写的比较用）；未保存的新文档没有路径，返回空串。"""
    path = normalize_path(get_com_member(model, "GetPathName"))
    return posixpath.basename(path) if path else ""


def _file_name_or_title(model) -> str:
    path = str(get_com_member(model, "GetPathName") or "")
    return os.path.basename(path.replace("\\", "/")) if path else str(get_com_member(model, "GetTitle") or "")


def _find(models: List[Any], target: str) -> Optional[Any]:
    for model in models:
        if normalize_path(get_com_member(model, "GetPathName")) == target:
            return model
    return None


def find_open_document(models: List[Any], target: Any) -> Optional[Any]:
    """按完整路径或文件名在已打开文档里找唯一一个（activate / close 共用）。

    - 只给文件名（无目录）：按文件名比较，不分大小写；多个匹配抛 AmbiguousDocumentError，只列匹配项。
    - 给了路径：按规范化后的完整路径比较。
    - 没找到返回 None；调用方用 ``not_open_error`` 生成统一的提示。
    """
    norm = normalize_path(target)
    if not norm:
        raise ValueError("path 不能为空")
    if not is_bare_file_name(target):
        return _find(models, norm)
    hits = [m for m in models if _file_name(m) == norm]
    if len(hits) > 1:
        paths = [str(get_com_member(m, "GetPathName") or "") for m in hits]
        raise AmbiguousDocumentError(
            f"文件名 {target} 匹配到多个已打开文档，请给完整路径。匹配项（{_short_listing(paths)}）")
    return hits[0] if hits else None


# ---- 同名文档冲突（SolidWorks 不允许两个同标题文档，issue #103） -----------

_DOC_EXTENSIONS = (".sldprt", ".sldasm", ".slddrw")


class DocumentTitleConflictError(RuntimeError):
    """导入后的标题会和已打开文档重名；在导入前抛出，什么都没改。"""
    code = "DOCUMENT_TITLE_CONFLICT"


def _same_name(model, name: str) -> bool:
    """文档是否占用了文件名 ``name``（带扩展名）；有路径看文件名，没路径看标题（标题可能隐藏扩展名）。"""
    own = _file_name_or_title(model).casefold()
    wanted = name.casefold()
    if own == wanted:
        return True
    return os.path.splitext(own)[1] not in _DOC_EXTENSIONS and own == os.path.splitext(wanted)[0]


def describe_title_conflicts(models: List[Any], names: List[str]) -> str:
    """列出占用了这些文件名的已打开文档和解决办法（最多 3 个）；没有返回空串。"""
    found = []
    for model in models:
        if not any(_same_name(model, n) for n in names):
            continue
        title = str(get_com_member(model, "GetTitle") or "")
        path = str(get_com_member(model, "GetPathName") or "")
        if path:
            found.append(f"{title}（{path}；先用 solidworks_close_documents paths=[该路径] 关掉，注意保存）")
        else:
            found.append(f"{title}（无路径的未保存文档，多为导入产生；先用 solidworks_close_documents "
                         f'pathless_titles=["{title}"] 关掉，需要保留就先另存为别的名字）')
    return "；".join(found[:3])


def assert_import_title_free(sw, source_path: str, documents: Callable = read_open_documents) -> None:
    """导入 STEP/IGES 前检查：导入出来的标题是“文件主名 + .SLDPRT/.SLDASM”，已被占用就抛错。

    真机待验证：同名时 LoadFile4 产生的无路径文档会挡住按路径打开/插入同名文件（318 只实测过 STEP）。
    """
    stem = os.path.splitext(os.path.basename(str(source_path).replace("\\", "/")))[0]
    blockers = describe_title_conflicts(documents(sw), [f"{stem}.SLDPRT", f"{stem}.SLDASM"])
    if blockers:
        raise DocumentTitleConflictError(
            f"没有导入: {stem} 导入后的标题会和已打开文档重名: {blockers}。也可以把导入源文件改名后再导入。")


def not_open_error(models: List[Any], target: Any) -> DocumentNotOpenError:
    """目标未打开的统一错误：只列前 10 个已打开文档的文件名加总数。"""
    names = [_file_name_or_title(m) for m in models]
    return DocumentNotOpenError(
        f"文档未打开: {target}。已打开文档（{_short_listing(names)}）；完整路径用 solidworks_list_documents 查。")


# ---- 按路径/文件名关闭指定文档 ----------------------------------------------

class CloseTargetError(RuntimeError):
    """关闭目标无法唯一确定（未打开或匹配到多个），此时一个文档都不关。"""


def close_by_name(sw, name: str) -> Any:
    """按名称关闭文档，不保存。调用方传完整路径（有路径时），避免隐藏扩展名下同名文档关错。

    真机待验证：``CloseDoc`` 是否接受完整路径、返回值（可能为 None）。
    """
    return sw.CloseDoc(name)


def _doc_key(model) -> str:
    path = normalize_path(get_com_member(model, "GetPathName"))
    return path or "title:" + str(get_com_member(model, "GetTitle") or "")


class CloseMismatchError(RuntimeError):
    """关闭后回读发现多关了别的文档；调用方应停止并把已关情况报告出去。"""


def _snapshot(models: List[Any]) -> Dict[str, Dict[str, str]]:
    return {_doc_key(m): {"title": str(get_com_member(m, "GetTitle") or ""),
                          "path": str(get_com_member(m, "GetPathName") or "")} for m in models}


def _component_candidates(sw, model, info, key, open_models, top_level,
                          components: Optional[Callable[[Any], Optional[set]]] = read_component_paths
                          ) -> Dict[str, Dict[str, Any]]:
    """装配体目标关闭时可能随之卸载的组件文档：key -> {title, path, discarded_changes}。

    只对装配体（GetType == 2）且提供了 ``top_level`` 时计算；非顶层、有路径、并且是这个装配体
    自己的组件（``components`` 读出的路径集合）的文档才算候选，别的装配体的组件不算。
    ``components`` 读不到（None）时退回旧判定：所有非顶层文档都算。discarded_changes 取保存之后的未保存标志。
    """
    if top_level is None or info["type"] != 2:
        return {}
    top_paths = top_level(sw)
    owned = components(model) if components is not None else None
    result = {}
    for k, m in open_models.items():
        path = str(get_com_member(m, "GetPathName") or "")
        if k == key or not path or normalize_path(path) in top_paths:
            continue
        if owned is not None and normalize_path(path) not in owned:
            continue
        result[k] = {"title": str(get_com_member(m, "GetTitle") or ""), "path": path,
                     "discarded_changes": read_save_flag(m)}
    return result


def needs_save_before_close(sw, model, *, top_level: Optional[Callable[[Any], set]] = None,
                            components: Optional[Callable[[Any], Optional[set]]] = read_component_paths,
                            documents: Callable = read_open_documents) -> bool:
    """关闭前要不要保存：文档自己有未保存修改，或（装配体时）属于它、会随它卸载的组件有未保存修改。

    与按路径关闭（close_documents）同一套判定；不带 paths 关活动文档时用，避免装配体没改、
    只改了组件时组件修改随 CloseDoc 被丢掉。
    """
    info = _describe(model)
    if info["dirty"]:
        return True
    open_models = {_doc_key(m): m for m in documents(sw)}
    candidates = _component_candidates(sw, model, info, _doc_key(model), open_models, top_level, components)
    return any(c["discarded_changes"] for c in candidates.values())


def close_documents(sw, targets: List[str], *, save_changes: bool = False,
                    save: Optional[Callable[[Any], bool]] = None,
                    close: Callable = close_by_name,
                    documents: Callable = read_open_documents,
                    active: Callable = read_active_document,
                    activate: Callable = activate_by_name,
                    on_closed: Optional[Callable[[Any], None]] = None,
                    top_level: Optional[Callable[[Any], set]] = None,
                    components: Optional[Callable[[Any], Optional[set]]] = read_component_paths) -> Dict[str, Any]:
    """只关指定文档（路径或文件名），不先激活，也不动其他文档。

    - 先全部解析（与 activate_document 共用 find_open_document）：任一目标未打开或文件名匹配多个
      就抛 CloseTargetError，一个都不关。
    - 关闭时传完整路径（无路径的新文档才用标题），关前核对目标仍开着，关后按路径回读：
      目标之外的文档少了就停止并报错（``error``，``unexpectedly_closed`` 列出多关的），不再关后面的。
    - ``save_changes`` 为真且文档有未保存修改时先保存，保存失败则不关；为假则丢弃修改。
      装配体目标只要它或候选组件有未保存修改就调 ``save``；``save`` 回调应对装配体连同引用文档
      一起保存（真机 12-12：只 Save3(1) 时组件修改会随装配体关闭被丢弃）。
    - 关前记下活动文档；关完后若它还开着但前台变了，切回去并回读；它自己被关掉则不切。
    - 目标是装配体时，随它卸载的组件文档（``top_level`` 判定不是顶层、且 ``components`` 读出属于它的）不算多关，
      列在该条 closed 的 ``unloaded_components`` 里；不传 ``top_level`` 则一律按多关处理。
    - 轮到某个目标时它已随前面的装配体卸载（按关前记下的路径判断，不再读它的 COM 对象），不算出错：
      closed 里记 ``status: "unloaded_with_assembly"`` 和所属 ``assembly``。
    - 目标关后仍开着的（例如还被已打开装配体引用）记入 ``still_open``，不带 discarded_changes；
      全部关完再复核，后来随本次关掉的装配体一起卸载的移进 closed，记 ``unloaded_with_assembly``。
    - 中途抛异常时不丢进度：返回已关掉的 ``closed`` 加 ``error``，状态 ``partial``。
    """
    if not targets:
        raise ValueError("targets 不能为空")
    if save_changes and save is None:
        raise ValueError("save_changes 需要提供 save")
    models = documents(sw)
    resolved: List[Any] = []
    problems: List[str] = []
    not_open: List[str] = []
    for target in targets:
        try:
            hit = find_open_document(models, target)
        except AmbiguousDocumentError as exc:
            problems.append(str(exc))
            continue
        if hit is None:
            not_open.append(str(target))
        elif all(_doc_key(hit) != _doc_key(r) for r in resolved):
            resolved.append(hit)
    if not_open:  # 已打开文档清单只列一次
        problems.insert(0, str(not_open_error(models, ", ".join(not_open))))
    if problems:
        raise CloseTargetError("; ".join(problems))

    before = active(sw)
    before_key = _doc_key(before) if before is not None else None
    before_path = str(get_com_member(before, "GetPathName") or "") if before is not None else ""
    before_title = str(get_com_member(before, "GetTitle") or "") if before is not None else ""

    # 关任何文档之前记下目标的键、标题、路径：组件随装配体卸载后 COM 对象已失效，不能再读
    pending = [(m, _doc_key(m), str(get_com_member(m, "GetTitle") or ""),
                str(get_com_member(m, "GetPathName") or "")) for m in resolved]
    with_assembly: Dict[str, Dict[str, Any]] = {}  # 组件键 -> 随哪个装配体卸载

    closed: List[Dict[str, Any]] = []
    still_open: List[Dict[str, Any]] = []
    still_open_keys: List[str] = []
    failed: List[Dict[str, Any]] = []
    unexpected: List[Dict[str, str]] = []
    error: Optional[str] = None
    try:
        for model, key, title, path in pending:
            open_models = {_doc_key(m): m for m in documents(sw)}
            snap = _snapshot(list(open_models.values()))
            if key not in snap:
                if key not in with_assembly:
                    raise CloseMismatchError(f"关闭前目标已不在已打开文档中: {path or title}")
                closed.append({"title": title, "path": path, "status": "unloaded_with_assembly",
                               **with_assembly[key]})
                continue
            info = _describe(model)
            entry = {"title": info["title"], "path": info["path"]}
            saved = False
            unloadable = _component_candidates(sw, model, info, key, open_models, top_level, components)
            # 装配体本身没改、只有组件改了也要保存（save 回调对装配体连同引用文档一起存）
            if save_changes and (info["dirty"] or any(c["discarded_changes"] for c in unloadable.values())):
                if not save(model):
                    failed.append({**entry, "reason": "保存失败，未关闭"})
                    continue
                saved = True
                unloadable = _component_candidates(sw, model, info, key, open_models, top_level, components)
            close(sw, info["path"] or info["title"])
            if on_closed is not None:
                on_closed(model)
            after = _snapshot(documents(sw))
            vanished = [(k, v) for k, v in snap.items() if k != key and k not in after]
            unloaded = [unloadable[k] for k, _v in vanished if k in unloadable]
            unexpected = [v for k, v in vanished if k not in unloadable]
            closed_entry = {**entry, "saved": saved, "discarded_changes": bool(info["dirty"]) and not saved}
            # 已消失的组件记下所属装配体；装配体本身关掉时，稍后才卸载的组件也算它的
            for k, component in unloadable.items():
                if k not in after or key not in after:
                    with_assembly.setdefault(k, {"assembly": info["path"] or info["title"],
                                                 "discarded_changes": component["discarded_changes"]})
            if unloaded:
                closed_entry["unloaded_components"] = unloaded
            if unexpected:
                if key not in after:
                    closed.append(closed_entry)
                raise CloseMismatchError("关闭后发现多关了别的文档，已停止: "
                                         + ", ".join(u["path"] or u["title"] for u in unexpected))
            if key in after:
                still_open.append({**entry, "saved": saved,
                                   "reason": "关闭后仍在已打开文档中（可能被其他已打开文档引用）"})
                still_open_keys.append(key)
            else:
                closed.append(closed_entry)
    except Exception as exc:  # 含 COM 异常：保住已关闭的进度，不让调用方以为一个都没关
        error = f"{type(exc).__name__}: {exc}"

    # 先关组件、后关装配体时，组件轮到时还被装配体引用而进了 still_open，随后随装配体一起卸载：
    # 复核一遍，已不在已打开文档中、且属于本次关掉的装配体的，改记为 unloaded_with_assembly
    if still_open:
        try:
            remaining_keys = {_doc_key(m) for m in documents(sw)}
            kept = []
            for entry, key in zip(still_open, still_open_keys):
                if key not in remaining_keys and key in with_assembly:
                    closed.append({"title": entry["title"], "path": entry["path"], "saved": entry["saved"],
                                   "status": "unloaded_with_assembly", **with_assembly[key]})
                else:
                    kept.append(entry)
            still_open = kept
        except Exception as exc:
            error = error or f"{type(exc).__name__}: {exc}"

    restored = False
    now = None
    restore_error: Optional[str] = None
    try:
        remaining = {_doc_key(m) for m in documents(sw)}
        now = active(sw)
        if before is not None and before_key in remaining and (now is None or _doc_key(now) != before_key):
            activate(sw, before_title or before_path)
            now = active(sw)
            if now is None or _doc_key(now) != before_key:
                activate(sw, before_path)
                now = active(sw)
            restored = now is not None and _doc_key(now) == before_key
    except Exception as exc:
        restore_error = f"{type(exc).__name__}: {exc}"
    result: Dict[str, Any] = {
        "status": "ok" if not (failed or still_open or error or restore_error) else "partial",
        "closed": closed,
        "active_path": str(get_com_member(now, "GetPathName") or "") if now is not None else None,
        "active_restored": restored,
    }
    if failed:
        result["failed"] = failed
    if still_open:
        result["still_open"] = still_open
    if unexpected:
        result["unexpectedly_closed"] = unexpected
    if error:
        result["error"] = error
    if restore_error:
        result["restore_error"] = restore_error
    return result


def close_pathless_documents(sw, titles: List[str], *, documents: Callable = read_open_documents,
                             active: Callable = read_active_document, close: Callable = close_by_name,
                             on_closed: Optional[Callable[[Any], None]] = None,
                             top_level: Optional[Callable[[Any], set]] = None) -> Dict[str, Any]:
    """按标题关没有路径的文档（导入或新建后从未保存），不保存；有路径的同名文档绝不关。

    关后核对有路径的文档一个没少；给了 ``top_level`` 时只核对顶层文档，随无路径装配体卸载的组件不算多关。

    同一标题的无路径文档会全部关掉。标题和别的文档重名时，先用 ``SetTitle2`` 换成一次性唯一标题
    再关（``sw_step_bodies.retitle_unique``，318 实测可行）；换不了就不关。任一标题没有匹配时一个都不关。
    """
    from scripts.sw_step_bodies import retitle_unique, title_close_is_safe  # noqa: PLC0415  避免循环导入

    def path_of(model) -> str:
        return str(get_com_member(model, "GetPathName") or "")

    def paths() -> set:
        return {normalize_path(path_of(m)) for m in documents(sw) if path_of(m)}

    pending = [m for m in documents(sw) if not path_of(m)]
    targets: List[Any] = []
    missing = []
    for title in titles:
        hits = [m for m in pending if _same_name(m, title)]
        if not hits:
            missing.append(title)
        targets.extend(m for m in hits if m not in targets)
    if missing:
        raise CloseTargetError(f"没有这个标题的无路径文档: {', '.join(missing)}；标题用 solidworks_list_documents 查。")

    before = active(sw)
    before_closed = before is not None and not path_of(before) and any(_same_name(before, t) for t in titles)
    closed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    result: Dict[str, Any] = {}
    try:
        for model in targets:
            title = str(get_com_member(model, "GetTitle") or "")
            dirty = read_save_flag(model)
            name = title
            if not title_close_is_safe(sw, title, ""):
                name = retitle_unique(sw, model, "")
                if name is None:
                    failed.append({"title": title, "reason": "与别的文档重名且改不了标题，为免关错没有关闭，请手动关闭"})
                    continue
            count, kept = len(documents(sw)), paths()
            if top_level is not None:
                kept &= top_level(sw)
            close(sw, name)
            lost = kept - paths()
            if lost:
                raise CloseMismatchError("关闭后发现有路径的文档少了，已停止: " + _short_listing(sorted(lost)))
            if len(documents(sw)) >= count:
                failed.append({"title": name, "reason": "关闭后仍在已打开文档中"})
                continue
            if on_closed is not None:
                on_closed(model)
            closed.append({"title": title, "discarded_changes": dirty})
        if before is not None and not before_closed:
            ensure_active(sw, before, active=active)
    except Exception as exc:  # 保住已关闭的进度
        result["error"] = f"{type(exc).__name__}: {exc}"
    now = active(sw)
    result.update(status="partial" if failed or result.get("error") else "ok", closed=closed,
                  active_path=(path_of(now) if now is not None else None))
    if failed:
        result["failed"] = failed
    return result


def _save_dirty_documents(sw, models, save_doc):
    """保存子装配体可能再次弄脏先前检查过的总装，每轮重新枚举。"""
    failures = {}
    for _ in range(5):
        pending = [m for m in models if read_save_flag(m) and get_com_member(m, "GetPathName")
                   and _doc_key(m) not in failures]
        if not pending:
            break
        for model in sorted(pending, key=lambda m: get_com_member(m, "GetType")):
            if not read_save_flag(model):
                continue
            key = _doc_key(model)
            info = _describe(model)
            try:
                if save_doc and save_doc(model):
                    continue
                reason = "保存失败"
            except Exception as exc:
                reason = f"保存失败: {exc}"
            failures[key] = {**info, "reason": reason}
        models = read_open_documents(sw, strict=True)
    return models, failures


def _indexed_documents(models):
    """无路径同名文档按出现次数区分，保留意外卸载前记录的每项失败。"""
    counts = {}
    for model in models:
        key = _doc_key(model)
        if not get_com_member(model, "GetPathName"):
            counts[key] = counts.get(key, 0) + 1
            key = (key, counts[key])
        yield key, model


def _check_close_safety(models, failures):
    """即使关闭普通零件也可能卸载隐藏文档。只有确认可见才允许继续。"""
    safe = True
    for key, model in _indexed_documents(models):
        if key not in failures:
            if not read_save_flag(model):
                continue
            info = _describe(model)
            reason = "保存后仍有未保存修改" if info["path"] else "无路径，无法原位保存"
            failures[key] = {**info, "reason": reason}
        try:
            if not get_com_member(model, "Visible", None):
                safe = False
        except Exception:
            safe = False
    return safe


def close_all_documents(sw, *, save_changes=False, save_doc=None):
    """严格回读，枚举失败时让异常传到工具层，不能推断文档已全部关闭。"""
    from scripts.sw_step_bodies import title_close_is_safe  # 避免循环导入

    models = read_open_documents(sw, strict=True)
    failures = {}
    errors = {}
    if save_changes:
        models, failures = _save_dirty_documents(sw, models, save_doc)
    elif models:
        # IncludeUnsaved=True 表示连同未保存修改一起丢弃。
        try:
            sw.CloseAllDocuments(True)
        except Exception as exc:
            errors["bulk"] = str(exc)
        models = read_open_documents(sw, strict=True)

    for _ in range(3):
        targets = []
        for key, model in _indexed_documents(models):
            name = get_com_member(model, "GetPathName") or get_com_member(model, "GetTitle")
            if name:
                targets.append((get_com_member(model, "GetType") != 2, not read_visible(model), name, key))
        attempted = False
        for _, _, name, key in sorted(targets, key=lambda target: target[:3]):
            if save_changes and not _check_close_safety(models, failures):
                errors["bulk"] = "未保存文档隐藏或可见性未知，已停止关闭"
                break
            model = dict(_indexed_documents(models)).get(key)
            if model is None or key in failures:
                continue
            if failures and get_com_member(model, "GetType") in (2, 3):
                errors[key] = "可能卸载未保存的模型"
                continue
            if not get_com_member(model, "GetPathName") and not title_close_is_safe(sw, name, ""):
                errors[key] = "标题不唯一，无法安全关闭"
                continue
            attempted = True
            try:
                close_by_name(sw, name)
            except Exception as exc:
                errors[key] = str(exc)
            # 前一次关闭可能卸载或弄脏队列中其他文档。
            models = read_open_documents(sw, strict=True)
        if not attempted or (save_changes and "bulk" in errors):
            break

    still_open = []
    failed = []
    for key, model in _indexed_documents(read_open_documents(sw, strict=True)):
        info = _describe(model)
        still_open.append(info)
        failure = failures.pop(key, None)
        if failure:
            reason = failure["reason"]
        elif save_changes and info["dirty"]:
            reason = "保存后仍有未保存修改" if info["path"] else "无路径，无法原位保存"
        else:
            reason = errors.get(key) or errors.get("bulk") or "关闭后仍打开"
        # 无路径文档可能同名，按回读条目逐个报告。
        failed.append({**info, "reason": reason})
    failed.extend(failures.values())
    if failed:
        return {"status": "partial", "save_changes": save_changes,
                "still_open": still_open, "failed": failed}
    return {"status": "ok", "closed": "all", "save_changes": save_changes}
