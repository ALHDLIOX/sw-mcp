"""@brief 原生路径工具的宿主启动、延迟连接和执行结果回归。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp-server"))
import server
from scripts import sw_native_wire as native

NATIVE_TOOLS = {
    "solidworks_inspect_native_geometry",
    "solidworks_build_round_sweeps",
    "solidworks_import_step_part",
    "solidworks_replace_component_preserving_transform",
    "solidworks_exclude_reviewed_bodies",
}


def test_server_registers_native_tools_without_com_imports():
    """@brief 禁止 CAD COM 自动化导入时仍可启动；SDK 自身可使用 Windows 基础类型。"""
    code = '''
import importlib.abc, json, sys
class NoCom(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'pythoncom', 'win32com', 'comtypes'}:
            raise ImportError('COM import is forbidden during MCP startup: ' + fullname)
sys.meta_path.insert(0, NoCom())
sys.path.insert(0, sys.argv[1])
import server
assert not server._automation_loaded
assert server.pythoncom is None
print(json.dumps(sorted(server.mcp._tool_manager._tools)))
'''
    result = subprocess.run(
        [sys.executable, "-c", code, str(ROOT / "mcp-server")],
        cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert NATIVE_TOOLS <= set(json.loads(result.stdout))


def test_connection_is_resolved_after_loader_under_host_lock(monkeypatch, tmp_path):
    """@brief 工具注册后仍能取得宿主新加载的连接函数，并且连接发生在锁内。"""
    calls = []
    sw = object()

    def connect(**kwargs):
        assert server._sw_lock._is_owned()
        assert kwargs == {"wait_seconds": 1}
        calls.append("connect")
        return sw, None

    def load():
        calls.append("load")
        monkeypatch.setattr(server, "connect_solidworks", connect, raising=False)

    def inspect(actual_sw, target, action, **values):
        assert actual_sw is sw and action == "inspect"
        calls.append("inspect")
        return {"status": "ok", "bodies": []}

    monkeypatch.delattr(server, "connect_solidworks", raising=False)
    monkeypatch.setattr(server, "_load_automation_modules", load)
    monkeypatch.setattr(server, "pythoncom", None)
    monkeypatch.setattr(server, "_artifact_access", lambda: type("Artifacts", (), {"publish": lambda self, payload: []})())
    monkeypatch.setattr(native, "invoke_native", inspect)
    params = native.Target(expected_document_path=str(tmp_path / "target.sldprt"))
    result = json.loads(asyncio.run(server.mcp._tool_manager._tools["solidworks_inspect_native_geometry"].fn(params)))
    assert result["status"] == "ok"
    assert calls == ["load", "connect", "inspect"]


@pytest.mark.parametrize("operation", ["inspect", "dry_run", "build", "exclude", "replace", "import"])
def test_native_results_preserve_success_and_save_facts(operation, monkeypatch, tmp_path):
    """@brief 不保存的成功操作与确实保存的导入均能通过真实宿主结果判定。"""
    target = str(tmp_path / "target.sldprt")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"boxes": [{"name": "Block", "bounds_mm": [0, 0, 0, 10, 10, 5]}]}), encoding="utf-8")
    component = tmp_path / "component.sldprt"
    component.touch()
    step = tmp_path / "fixture.step"
    step.touch()
    requests = {
        "inspect": ("solidworks_inspect_native_geometry", native.Target(expected_document_path=target)),
        "dry_run": ("solidworks_build_round_sweeps", native.BuildInput(expected_document_path=target, spec_path=str(spec))),
        "build": ("solidworks_build_round_sweeps", native.BuildInput(expected_document_path=target, spec_path=str(spec), dry_run=False)),
        "exclude": ("solidworks_exclude_reviewed_bodies", native.DeleteInput(expected_document_path=target, body_names=["Body1"])),
        "replace": ("solidworks_replace_component_preserving_transform", native.ReplaceInput(expected_document_path=target, component_name="Part-1", replacement_path=str(component))),
        "import": ("solidworks_import_step_part", native.ImportInput(expected_document_path=target, step_path=str(step), output_path=str(tmp_path / "imported.sldprt"))),
    }
    backend_result = {"status": "ready" if operation == "dry_run" else "ok", "save_requested": operation == "import", "manual_review_required": True}
    if operation == "import":
        backend_result["saved"] = True
    calls = []

    def invoke(sw, path, action, **values):
        calls.append(action)
        return backend_result.copy()

    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "pythoncom", None)
    monkeypatch.setattr(server, "connect_solidworks", lambda **kwargs: (object(), None), raising=False)
    monkeypatch.setattr(server, "_artifact_access", lambda: SimpleNamespace(publish=lambda payload: []))
    monkeypatch.setattr(native, "invoke_native", invoke)
    tool_name, params = requests[operation]
    result = json.loads(asyncio.run(server.mcp._tool_manager._tools[tool_name].fn(params)))
    assert result == backend_result
    assert calls == [{"dry_run": "build"}.get(operation, operation)]


def test_real_save_failure_is_still_an_error(monkeypatch):
    """@brief 新工具的未保存语义不能削弱现有保存失败保护。"""
    monkeypatch.setattr(server, "pythoncom", None)
    result = json.loads(server._run_locked(
        lambda: {"status": "ok", "save_requested": True, "saved": False},
        server.ResponseFormat.JSON, load_automation=False,
    ))
    assert result["status"] == "error"
    assert result["error_code"] == "TOOL_OPERATION_FAILED"
    assert "saved" in result["failed_fields"]


def _fake_inspect(n):
    """@brief 生成 n 个假实体（含曲面体、一个出错实体）和同数量特征。"""
    bodies = [
        {"name": f"Part{i % 5}-{i}", "type": 1 if i % 10 == 0 else 0, "color": None,
         "bounds_mm": [i, 0, 0, i + 1, 2, 3], "volume_mm3": 1.0, "face_count": 6}
        for i in range(n)
    ]
    if n > 3:
        bodies[2]["error"] = "bad"
    return {"status": "ok", "process_id": 1, "save_requested": False, "manual_review_required": True,
            "bodies": bodies, "features": [{"name": f"F{i}", "type": "Boss"} for i in range(n)]}


def test_inspect_default_is_summary_when_many_bodies():
    """@brief 199 个实体默认只返回汇总，且小于 10k 字符。"""
    out = native.paginate_inspect(_fake_inspect(199))
    assert len(json.dumps(out, ensure_ascii=False)) < 10000
    assert out["total_bodies"] == 199 and out["returned"] == 0 and "bodies" not in out
    s = out["summary"]
    assert s["solid_bodies"] + s["surface_bodies"] == 199 and s["surface_bodies"] == 20
    assert s["bounds_mm"] == [0, 0, 0, 199, 2, 3]
    assert "error_items" not in s and sum(s["by_group"].values()) == 199
    assert out["feature_count"] == 199 and out["next_offset"] is None
    # 照着汇总给的 detail_args 调用，必须拿到第一页明细
    page = native.paginate_inspect(_fake_inspect(199), **out["detail_args"])
    assert page["returned"] == 50 and page["bodies"][0]["name"] == "Part0-0" and page["next_offset"] == 50


def test_inspect_paging_collects_every_body():
    """@brief 逐页取明细能拿全 199 个实体，不重不漏。"""
    names, offset = [], 0
    while offset is not None:
        out = native.paginate_inspect(_fake_inspect(199), max_bodies=60, offset=offset)
        assert out["returned"] == len(out["bodies"]) and out["total_bodies"] == 199
        names += [b["name"] for b in out["bodies"]]
        offset = out["next_offset"]
    assert names == [b["name"] for b in _fake_inspect(199)["bodies"]]


def test_inspect_name_filter_and_summary_only():
    """@brief name_filter 按子串生效；少量实体也可强制汇总。"""
    out = native.paginate_inspect(_fake_inspect(199), name_filter="part3-")
    assert out["total_bodies"] == 40 and all("Part3-" in b["name"] for b in out["bodies"])
    assert native.paginate_inspect(_fake_inspect(3), summary_only=True)["summary"]["solid_bodies"] == 2


def test_inspect_small_result_unchanged():
    """@brief 3 个实体、未指定参数时输出与原来完全一致。"""
    raw = _fake_inspect(3)
    assert native.paginate_inspect(raw) is raw


def test_inspect_tool_pages_through_mcp(monkeypatch, tmp_path):
    """@brief 经 MCP 注册的工具：199 个实体默认汇总，指定 max_bodies 返回明细。"""
    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "pythoncom", None)
    monkeypatch.setattr(server, "connect_solidworks", lambda **kw: (object(), None), raising=False)
    monkeypatch.setattr(server, "_artifact_access", lambda: SimpleNamespace(publish=lambda payload: []))
    monkeypatch.setattr(native, "invoke_native", lambda *a, **k: _fake_inspect(199))
    fn = server.mcp._tool_manager._tools["solidworks_inspect_native_geometry"].fn
    target = str(tmp_path / "t.sldprt")
    full = asyncio.run(fn(native.InspectInput(expected_document_path=target)))
    assert len(full) < 10000 and json.loads(full)["total_bodies"] == 199
    page = json.loads(asyncio.run(fn(native.InspectInput(expected_document_path=target, max_bodies=10))))
    assert page["returned"] == 10 and page["next_offset"] == 10
