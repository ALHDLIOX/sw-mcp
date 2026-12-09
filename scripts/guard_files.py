"""临时保护目录中的现有文件，并在退出时核对内容。"""

import hashlib
import logging
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

_WRITE_BITS = stat.S_IWRITE if os.name == "nt" else (
    stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
)
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class FileDifference:
    """单项差异，路径为相对于根目录的路径。"""

    path: str
    kind: str
    detail: str = ""


@dataclass
class GuardReport:
    """受保护文件数、进入时的只读文件数和退出时的差异。"""

    protected_count: int = 0
    originally_readonly_count: int = 0
    differences: list[FileDifference] = field(default_factory=list)


@dataclass
class _Guard:
    report: GuardReport = field(default_factory=GuardReport)


@dataclass(frozen=True)
class _Snapshot:
    digest: str
    mode: int
    mtime_ns: int
    size: int


class GuardViolation(RuntimeError):
    """文件内容、成员或保护状态出现差异，详情见 differences。"""

    def __init__(self, differences: list[FileDifference]):
        self.differences = list(differences)
        summary = "\n".join(
            f"{item.kind}: {item.path!r} {item.detail}".rstrip()
            for item in self.differences
        )
        super().__init__(f"文件保护检测到差异：\n{summary}")


def _matches(name, relative, patterns):
    for pattern in patterns:
        if any(char in pattern for char in "*?["):
            if fnmatchcase(name, pattern) or fnmatchcase(relative, pattern):
                return True
        elif pattern in relative:
            return True
    return False


def _regular_file(info):
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _files(root, excluded):
    # 逐级扫描普通目录，跳过符号链接、Windows 联接点和特殊文件。
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            children = sorted(directory.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        for path in children:
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif _regular_file(info) and not _matches(path.name, relative, excluded):
                yield relative, info


def _digest(path, hash_algo):
    digest = hashlib.new(hash_algo)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _restore(root, snapshots, differences):
    for relative, snapshot in snapshots.items():
        path = root / relative
        try:
            if path.parent.resolve() != path.parent:
                continue
            info = path.lstat()
            if _regular_file(info):
                mode = stat.S_IMODE(info.st_mode)
                restored = (mode & ~_WRITE_BITS) | (snapshot.mode & _WRITE_BITS)
                if restored != mode:
                    os.chmod(path, restored)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, RuntimeError) as error:
            differences.append(FileDifference(relative, "restore_error", str(error)))


def _verify(root, snapshots, excluded, hash_algo, differences):
    try:
        current = {relative for relative, _ in _files(root, excluded)}
    except OSError as error:
        differences.append(FileDifference(".", "scan_error", str(error)))
        return

    for relative in sorted(snapshots.keys() - current):
        differences.append(FileDifference(relative, "missing"))
    for relative in sorted(current - snapshots.keys()):
        differences.append(FileDifference(relative, "added"))
    for relative in sorted(current & snapshots.keys()):
        try:
            if _digest(root / relative, hash_algo) != snapshots[relative].digest:
                differences.append(FileDifference(relative, "modified"))
        except (FileNotFoundError, NotADirectoryError):
            differences.append(FileDifference(relative, "missing"))
        except OSError as error:
            differences.append(FileDifference(relative, "hash_error", str(error)))


@contextmanager
def protect(root, ours_patterns=(), *, ignore_patterns=("~$*",), hash_algo="sha256"):
    """递归将 root 中符合条件的普通文件设为只读，并核对退出时的哈希。

    两组排除模式都区分大小写，路径统一用 /。普通字符串匹配相对路径的
    任意子串，如 "project/"。含 *、? 或 [ 的模式使用 fnmatch，同时匹配
    文件名和相对路径，如 "*.sldprt" 或 "output/*.step"。fnmatch 的 *
    也能跨过 /。符号链接、联接点与特殊文件不参与扫描。

    hash_algo 为 hashlib 支持的固定长度算法。上下文对象的 report 提供
    受保护文件数、原本只读数和差异。退出时按原相对路径恢复写权限，再
    对比内容及目录成员。块内已有异常时，将差异附到该异常或记入日志。
    """
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    if not hashlib.new(hash_algo).digest_size:
        raise ValueError("hash_algo 必须是固定长度的哈希算法")
    excluded = (*ours_patterns, *ignore_patterns)
    guard = _Guard()
    report = guard.report
    snapshots = {
        relative: _Snapshot(
            _digest(root / relative, hash_algo),
            stat.S_IMODE(info.st_mode),
            info.st_mtime_ns,
            info.st_size,
        )
        for relative, info in _files(root, excluded)
    }
    applied = {}
    entered = False
    original_error = None

    try:
        for relative, snapshot in snapshots.items():
            applied[relative] = snapshot
            if snapshot.mode & _WRITE_BITS:
                os.chmod(root / relative, snapshot.mode & ~_WRITE_BITS)
            else:
                report.originally_readonly_count += 1
        report.protected_count = len(snapshots)
        entered = True
        yield guard
    except BaseException as error:
        original_error = error
        raise
    finally:
        _restore(root, applied, report.differences)
        if entered:
            _verify(root, snapshots, excluded, hash_algo, report.differences)
        if report.differences:
            violation = GuardViolation(report.differences)
            if original_error is None:
                raise violation
            add_note = getattr(original_error, "add_note", None)
            if add_note is not None:
                add_note(str(violation))
            else:
                _LOG.error("%s", violation)
