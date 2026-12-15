from datetime import datetime
from pathlib import Path

import pytest

from scripts.build_safe import staged_rebuild


NOW = datetime(2026, 1, 2, 3, 4, 5)


@pytest.fixture
def paths(tmp_path):
    final = tmp_path / "part.SLDPRT"
    final.write_bytes(b"old")
    return final, tmp_path / "part__new.SLDPRT", tmp_path / "part__old_20260102_030405.SLDPRT"


def build(path):
    path.write_bytes(b"new")


def verify(path):
    assert path.read_bytes() == b"new"
    return True, []


def unused(*args):
    pytest.fail("不应调用此回调")


@pytest.mark.parametrize("keep_old", [True, False])
def test_rebuild_promotes_only_after_close(paths, keep_old):
    final, staged, backup = paths
    closed = []

    def close():
        assert final.read_bytes() == b"old"
        assert staged.read_bytes() == b"new"
        closed.append(True)

    options = {} if keep_old else {"keep_old": False}
    result = staged_rebuild(final, build, verify, closer=close, now=NOW, **options)
    assert result.status == "ok"
    assert result.final_path == final
    assert result.tmp_path == staged
    assert result.reasons == []
    assert closed == [True]
    assert final.read_bytes() == b"new"
    assert not staged.exists()
    if keep_old:
        assert result.old_backup == backup
        assert backup.read_bytes() == b"old"
    else:
        assert result.old_backup is None
        assert not backup.exists()


def test_verify_failure_keeps_both_files(paths):
    final, staged, _ = paths
    result = staged_rebuild(
        final, build, lambda path: (False, ["体积不符", "缺少特征"]), closer=unused,
    )
    assert result.status == "verify_failed"
    assert result.reasons == ["体积不符", "缺少特征"]
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"new"


def test_build_failure_keeps_partial_file(paths):
    final, staged, _ = paths

    def fail(path):
        path.write_bytes(b"partial")
        raise RuntimeError("建模中断")

    result = staged_rebuild(final, fail, unused, closer=unused)
    assert result.status == "build_failed"
    assert "建模中断" in result.reasons[0]
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"partial"


@pytest.mark.parametrize("blocked_file", ["final", "staged"])
def test_rename_failure_preserves_old_and_staged(paths, monkeypatch, blocked_file):
    final, staged, backup = paths
    rename = Path.rename
    blocked = final if blocked_file == "final" else staged

    def deny(source, target):
        if source == blocked:
            raise PermissionError("文件占用")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", deny)
    result = staged_rebuild(final, build, verify, closer=lambda: None, now=NOW, keep_old=False)
    assert result.status == "busy"
    assert "关闭文档或重启 SolidWorks" in result.reasons[0]
    assert result.old_backup is None
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"new"
    assert not backup.exists()


def test_existing_staged_file_is_not_overwritten(paths):
    final, staged, _ = paths
    staged.write_bytes(b"previous")
    result = staged_rebuild(final, unused, unused, closer=unused)
    assert result.status == "build_failed"
    assert "临时路径已存在" in result.reasons[0]
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"previous"


def test_closer_returning_false_keeps_both_files(paths, monkeypatch):
    final, staged, backup = paths
    monkeypatch.setattr(Path, "rename", unused)
    result = staged_rebuild(final, build, verify, closer=lambda: False, now=NOW)
    assert result.status == "busy"
    assert "关闭文档或重启 SolidWorks" in result.reasons[0]
    assert result.old_backup is None
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"new"
    assert not backup.exists()


def test_failed_rollback_reports_backup_path(paths, monkeypatch):
    final, staged, backup = paths
    rename = Path.rename

    def deny_promotion_and_rollback(source, target):
        if target == final:
            raise PermissionError("目标路径无法写入")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", deny_promotion_and_rollback)
    result = staged_rebuild(final, build, verify, closer=lambda: None, now=NOW)
    assert result.status == "busy"
    assert result.old_backup == backup
    assert any("回滚失败" in reason and str(backup) in reason for reason in result.reasons)
    assert not final.exists()
    assert staged.read_bytes() == b"new"
    assert backup.read_bytes() == b"old"


def test_existing_backup_is_not_overwritten(paths):
    final, staged, backup = paths
    backup.write_bytes(b"previous backup")
    result = staged_rebuild(final, build, verify, closer=lambda: None, now=NOW)
    assert result.status == "build_failed"
    assert "备份路径已存在" in result.reasons[0]
    assert final.read_bytes() == b"old"
    assert staged.read_bytes() == b"new"
    assert backup.read_bytes() == b"previous backup"


def test_second_build_cannot_take_same_staged_path(paths):
    final, staged, _ = paths
    lock = staged.with_name(f"{staged.name}.lock")

    def build_with_contender(path):
        contender = staged_rebuild(final, unused, unused, closer=unused)
        assert contender.status == "build_failed"
        assert str(lock) in contender.reasons[0]
        assert "确认没有进程在建模后删除它" in contender.reasons[0]
        build(path)

    result = staged_rebuild(final, build_with_contender, verify, closer=lambda: None, now=NOW)
    assert result.status == "ok"


class _FakeSw:
    def __init__(self, *docs):
        self.docs = list(docs)

    def CloseDoc(self, name):
        self.docs.remove(name)

    def CloseAllDocuments(self, include_unsaved):
        pytest.fail("默认 closer 不应关闭全部文档")


def test_default_closer_closes_only_temp_document(paths, monkeypatch):
    import scripts.build_safe as build_safe

    final, staged, _ = paths
    sw = _FakeSw("other.SLDASM", str(staged))
    original = build_safe._close_temp_document
    monkeypatch.setattr(
        build_safe, "_close_temp_document", lambda p: original(p, sw)
    )

    result = staged_rebuild(final, build, verify, now=NOW)

    assert result.status == "ok"
    assert sw.docs == ["other.SLDASM"]
