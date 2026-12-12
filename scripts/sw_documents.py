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
        return "（无）"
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

def read_open_documents(sw) -> List[Any]:
    """返回已打开文档对象列表。

    真机待验证：``GetDocuments`` 在 dynamic.Dispatch 下是属性还是方法
    （get_com_member 两种都兼容），无文档时可能返回 None。
    """
    return list(get_com_member(sw, "GetDocuments", None) or ())


def read_active_document(sw) -> Optional[Any]:
    """返回当前活动文档，没有则 None。真机待验证：``ActiveDoc`` 属性/方法形态。"""
    return get_com_member(sw, "ActiveDoc", default=None)


def read_save_flag(model) -> bool:
    """文档是否有未保存修改。真机待验证：``GetSaveFlag`` 的返回值与属性/方法形态。"""
    return bool(get_com_member(model, "GetSaveFlag"))


def read_read_only(model) -> bool:
    """文档是否只读。真机待验证：``IsOpenedReadOnly`` 的属性/方法形态。"""
    return bool(get_com_member(model, "IsOpenedReadOnly", False))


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
        "read_only": read_read_only(model),
    }


def list_documents(sw, *, documents: Callable = read_open_documents,
                   active: Callable = read_active_document,
                   top_level: Callable = read_top_level_paths) -> Dict[str, Any]:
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
    return {"documents": items, "active_path": active_path if active_model is not None else None}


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
    if is_bare_file_name(path):
        hits = [m for m in models if _file_name(m) == target]
        if len(hits) > 1:
            paths = [str(get_com_member(m, "GetPathName") or "") for m in hits]
            raise AmbiguousDocumentError(
                f"文件名 {path} 匹配到多个已打开文档，请给完整路径。匹配项（{_short_listing(paths)}）")
        if hits:
            target = normalize_path(get_com_member(hits[0], "GetPathName"))
        elif open_if_needed:
            raise DocumentNotOpenError(f"文档未打开: {path}。只给文件名时无法打开，请给完整路径。")
    found = _find(models, target)
    opened = False
    if found is None:
        if not open_if_needed:
            names = [_file_name_or_title(m) for m in models]
            raise DocumentNotOpenError(
                f"文档未打开: {path}。已打开文档（{_short_listing(names)}）；完整路径用 solidworks_list_documents 查。")
        if open_fn is None:
            raise ValueError("open_if_needed 需要提供 open_fn")
        open_fn(sw, path)
        opened = True
        found = _find(documents(sw), target)
        if found is None:
            raise ActivationMismatchError(f"打开后仍未在已打开文档中找到: {path}")
    title = str(get_com_member(found, "GetTitle") or "")
    full_path = str(get_com_member(found, "GetPathName") or "")
    activate(sw, title)
    now_path = _active_path(sw, active)
    if normalize_path(now_path) != target:
        # 隐藏扩展名的机器上 X.SLDPRT 与 X.SLDASM 标题可能相同，改用完整路径再试一次
        activate(sw, full_path)
        now_path = _active_path(sw, active)
        if normalize_path(now_path) != target:
            raise ActivationMismatchError(
                f"激活后活动文档与目标不符: 期望 {path}，实际 {now_path or '（无活动文档）'}"
                "（标题重名时可能激活了同名的另一个文档）"
            )
    return {"status": "ok", "activated_path": now_path, "title": title, "opened": opened}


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
