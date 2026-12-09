"""文件保护的离线测试，无需 CAD 或 COM。"""

import os
import stat

import pytest

from scripts import guard_files
from scripts.guard_files import GuardViolation, protect


def _writable(path):
    return bool(path.stat().st_mode & stat.S_IWRITE)


def test_protect_unchanged_files(tmp_path):
    part = tmp_path / "part.step"
    part.write_bytes(b"a" * (1024 * 1024 + 1))
    original_mode = stat.S_IMODE(part.stat().st_mode)

    with protect(tmp_path, hash_algo="sha512") as guard:
        assert not _writable(part)
        assert guard.report.protected_count == 1
        assert guard.report.originally_readonly_count == 0

    assert stat.S_IMODE(part.stat().st_mode) == original_mode
    assert guard.report.differences == []


def test_detects_modified_contents_with_unchanged_size_and_mtime(tmp_path):
    part = tmp_path / "part.step"
    part.write_bytes(b"old")
    before = part.stat()

    with pytest.raises(GuardViolation) as caught:
        with protect(tmp_path) as guard:
            part.chmod(stat.S_IREAD | stat.S_IWRITE)
            part.write_bytes(b"new")
            os.utime(part, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert _writable(part)
    assert caught.value.differences == guard.report.differences
    assert [(item.path, item.kind) for item in guard.report.differences] == [
        ("part.step", "modified"),
    ]


def test_detects_missing_and_added_files(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    old = folder / "old.step"
    old.write_bytes(b"old")

    with pytest.raises(GuardViolation) as caught:
        with protect(tmp_path):
            old.chmod(stat.S_IREAD | stat.S_IWRITE)
            old.unlink()
            (folder / "new.step").write_bytes(b"new")

    assert {(item.path, item.kind) for item in caught.value.differences} == {
        ("nested/old.step", "missing"),
        ("nested/new.step", "added"),
    }


def test_project_files_are_excluded_by_substring_or_glob(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    owned = project / "part.step"
    owned.write_bytes(b"before")
    scratch = tmp_path / "part.work"
    scratch.write_bytes(b"before")
    existing = tmp_path / "external.step"
    existing.touch()

    with protect(tmp_path, ["project/", "*.work"]) as guard:
        assert not _writable(existing)
        assert _writable(owned)
        assert _writable(scratch)
        owned.write_bytes(b"after")
        scratch.unlink()
        (project / "new.step").touch()

    assert guard.report.protected_count == 1
    assert guard.report.differences == []


def test_originally_readonly_file_stays_readonly(tmp_path):
    part = tmp_path / "readonly.step"
    part.touch()
    part.chmod(stat.S_IREAD)
    try:
        with protect(tmp_path) as guard:
            assert not _writable(part)
            part.chmod(stat.S_IREAD | stat.S_IWRITE)

        assert guard.report.originally_readonly_count == 1
        assert not _writable(part)
    finally:
        part.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_block_exception_survives_and_permissions_are_restored(tmp_path, caplog):
    part = tmp_path / "part.step"
    part.touch()
    error = ValueError("块内错误")

    with pytest.raises(ValueError) as caught:
        with protect(tmp_path) as guard:
            assert not _writable(part)
            (tmp_path / "extra.step").touch()
            raise error

    assert caught.value is error
    assert _writable(part)
    assert guard.report.differences[0].path == "extra.step"
    assert "extra.step" in ("\n".join(getattr(error, "__notes__", [])) + caplog.text)


def test_default_ignore_applies_to_existing_and_new_lock_files(tmp_path):
    folder = tmp_path / "nested"
    folder.mkdir()
    lock = folder / "~$part.step"
    lock.touch()

    with protect(tmp_path) as guard:
        assert _writable(lock)
        lock.unlink()
        (folder / "~$extra.step").touch()

    assert guard.report.protected_count == 0
    assert guard.report.differences == []


def test_partial_setup_failure_restores_permissions(tmp_path, monkeypatch):
    first = tmp_path / "a.step"
    second = tmp_path / "b.step"
    first.touch()
    second.touch()
    chmod = os.chmod

    def fail_on_second(path, mode):
        if path == second and not mode & stat.S_IWRITE:
            assert not _writable(first)
            raise PermissionError("保护失败")
        chmod(path, mode)

    with monkeypatch.context() as patch:
        patch.setattr(guard_files.os, "chmod", fail_on_second)
        with pytest.raises(PermissionError, match="保护失败"):
            with protect(tmp_path):
                pytest.fail("进入失败时不应执行块内代码")

    assert _writable(first)
    assert _writable(second)
