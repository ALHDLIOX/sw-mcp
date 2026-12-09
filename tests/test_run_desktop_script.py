"""scripts/run_desktop.ps1 的离线静态检查：退出码说明与代码一致（实机行为靠 318 验收）。"""
import re
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[1] / "scripts" / "run_desktop.ps1").read_text(encoding="utf-8-sig")


def test_header_documents_timeout_124_and_mutex_4() -> None:
    header = SCRIPT.split("#>")[0]
    assert "超时 124" in header and "4（互斥）" in header
    assert "powershell -ExecutionPolicy Bypass -File scripts\\run_desktop.ps1" in header
    assert "$code = 124" in SCRIPT
    assert "超时 2" not in header
    assert "$code = 2" not in SCRIPT


def test_task_and_mutex_derive_from_flag_path() -> None:
    assert "GetBytes($flag.ToLowerInvariant())" in SCRIPT
    assert re.search(r'Mutex\(\$false, "Global\\run_desktop_\$hash"\)', SCRIPT)
    assert "WaitOne(0)" in SCRIPT and "Fail" in SCRIPT and "上一次还在跑" in SCRIPT


def test_task_kept_only_on_real_timeout() -> None:
    assert "$timedOut -or $state" in SCRIPT
    assert "$code -eq 2" not in SCRIPT


def test_file_starts_with_single_bom() -> None:
    raw = (Path(__file__).resolve().parents[1] / "scripts" / "run_desktop.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
