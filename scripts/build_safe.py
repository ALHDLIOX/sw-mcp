"""建模脚本用的临时构建、验证和替换流程。"""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal


@dataclass
class StagedRebuildResult:
    """记录构建结果和可供检查或恢复的文件路径。"""

    status: Literal["ok", "verify_failed", "busy", "build_failed"]
    final_path: Path
    old_backup: Path | None
    tmp_path: Path
    reasons: list[str] = field(default_factory=list)


def _close_solidworks_documents():
    from win32com.client import GetActiveObject

    sw = GetActiveObject("SldWorks.Application")
    return sw.CloseAllDocuments(False)


def staged_rebuild(
    final_path, build_fn, verify_fn, *, keep_old=True, now=None, closer=None, replacer=None
) -> StagedRebuildResult:
    """先构建并验证同目录临时文件，通过后才执行替换。

    build_fn 写入临时 Path，verify_fn 返回 (ok, reasons)。
    keep_old 控制是否保留旧件，now 接受 datetime，closer 默认关闭当前
    SolidWorks 会话中已保存的文档。

    replacer(final_path, tmp_path) 可封装 ReplaceReferencedDocument，接管
    替换和回滚。返回 False 表示失败。

    返回 StagedRebuildResult。失败时保留已有临时文件及备份。
    """
    final_path = Path(final_path)
    tmp_path = final_path.with_name(f"{final_path.stem}__new{final_path.suffix}")
    result = StagedRebuildResult("build_failed", final_path, None, tmp_path)
    lock_path = tmp_path.with_name(f"{tmp_path.name}.lock")

    # 用独占目录协调同一目标的构建，临时模型路径留给构建回调创建。
    try:
        lock_path.mkdir()
    except OSError as exc:
        result.reasons.append(f"无法锁定临时路径 {tmp_path}：{exc}")
        return result

    try:
        if tmp_path.exists() or tmp_path.is_symlink():
            result.reasons.append(f"临时路径已存在：{tmp_path}")
            return result

        try:
            build_fn(tmp_path)
            if not tmp_path.is_file():
                raise FileNotFoundError(f"构建未生成临时文件：{tmp_path}")
        except Exception as exc:
            result.reasons.append(f"构建失败：{exc}")
            return result

        try:
            ok, reasons = verify_fn(tmp_path)
        except Exception as exc:
            ok, reasons = False, [f"验证异常：{exc}"]
        if not ok:
            result.status = "verify_failed"
            result.reasons.extend(reasons)
            return result

        try:
            close_documents = _close_solidworks_documents if closer is None else closer
            if close_documents() is False:
                raise OSError("SolidWorks 未能关闭文档")
        except Exception as exc:
            result.status = "busy"
            result.reasons.append(f"需要关闭文档或重启 SolidWorks：{exc}")
            return result

        if replacer is not None:
            try:
                if replacer(final_path, tmp_path) is False:
                    raise OSError("引用替换失败")
            except Exception as exc:
                result.status = "busy"
                result.reasons.append(f"需要关闭文档或重启 SolidWorks：{exc}")
                return result
            result.status = "ok"
            return result

        return _promote(result, keep_old, now)
    finally:
        lock_path.rmdir()


def _promote(result, keep_old, now):
    final_path = result.final_path
    try:
        if final_path.exists() or final_path.is_symlink():
            if not final_path.is_file() and not final_path.is_symlink():
                result.reasons.append(f"目标路径不是文件：{final_path}")
                return result
            timestamp = (now if now is not None else datetime.now()).strftime("%Y%m%d_%H%M%S")
            backup = final_path.with_name(f"{final_path.stem}__old_{timestamp}{final_path.suffix}")
            if backup.exists() or backup.is_symlink():
                result.reasons.append(f"备份路径已存在：{backup}")
                return result
            final_path.rename(backup)
            result.old_backup = backup
        result.tmp_path.rename(final_path)
    except OSError as exc:
        result.status = "busy"
        result.reasons.append(f"需要关闭文档或重启 SolidWorks：{exc}")
        if result.old_backup is not None:
            try:
                if final_path.exists() or final_path.is_symlink():
                    raise FileExistsError(f"目标路径已被占用：{final_path}")
                result.old_backup.rename(final_path)
            except OSError as rollback_exc:
                result.reasons.append(f"回滚失败，旧文件保留在 {result.old_backup}：{rollback_exc}")
            else:
                result.old_backup = None
        return result

    result.status = "ok"
    if not keep_old and result.old_backup is not None:
        try:
            result.old_backup.unlink()
        except OSError as exc:
            result.reasons.append(f"新文件已就位，无法删除旧备份：{exc}")
        else:
            result.old_backup = None
    return result
