"""API 查证的版本绑定、离线模式、官方文档与任务集成回归。"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from scripts import sw_api_lookup as api
from apps.desktop.cad_workbench.agent_contracts import compile_codex_prompt
from apps.desktop.cad_workbench.knowledge_retrieval import build_job_knowledge_context


@pytest.fixture(autouse=True)
def clear_public_document_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    api._OFFICIAL_CACHE.clear()
    yield
    api._OFFICIAL_CACHE.clear()


def _target(tmp_path: Path, year: int = 2026) -> dict:
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"test executable")
    (tmp_path / "sldworks.tlb").write_bytes(b"test library")
    return {"year": year, "revision": None, "process_id": None,
            "executable": exe, "source": "installed_version"}


def _declaration() -> dict:
    return {"interface_found": True, "member_found": True,
            "declarations": [{"name": "CreateCircleByRadius", "parameters": [{"name": "Radius", "type": "R8"}]}]}


def _mock_local(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(api, "_running_target", lambda version, pid: None)
    monkeypatch.setattr(api, "_installed_target", lambda version: _target(tmp_path))
    monkeypatch.setattr(api, "_lookup_typelib", lambda path, interface, member: _declaration())


def test_offline_lookup_returns_declared_signature_without_network(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "retrieve_official_document", lambda *a, **kw: pytest.fail("unexpected network"))
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026, online=False)
    assert result["status"] == "found"
    assert result["target"]["source"] == "installed_version"
    assert result["target"]["revision"] is None
    assert result["typelib"]["declarations"][0]["parameters"][0]["name"] == "Radius"
    assert result["runtime_verified"] is False
    assert result["official"] is None


def test_network_enabled_by_default_and_environment_can_disable(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    called = []
    def official(year, interface, member, **kwargs):
        called.append((year, interface, member))
        return {"status": "found"}
    monkeypatch.setattr(api, "retrieve_official_document", official)
    monkeypatch.delenv("SW_API_LOOKUP_NETWORK", raising=False)
    assert api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)["official"]["status"] == "found"
    assert called == [(2026, "ISketchManager", "CreateCircleByRadius")]
    monkeypatch.setenv("SW_API_LOOKUP_NETWORK", "off")
    assert api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)["official"] is None
    assert len(called) == 1


def test_public_cache_is_bounded_and_never_used_in_offline_mode(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    calls = []
    def official(year, interface, member, **kwargs):
        calls.append((year, interface, member))
        return {"status": "found", "text": "public official reference"}
    monkeypatch.setattr(api, "retrieve_official_document", official)
    first = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)
    second = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)
    assert len(calls) == 1 and first["official"] == second["official"]
    first["official"]["text"] = "modified by caller"
    assert api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)["official"]["text"] == "public official reference"
    assert api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026, online=False)["official"] is None
    for index in range(33):
        api._cached_official_document(2026, "ITest", f"Method{index}")
    assert len(api._OFFICIAL_CACHE) == 32


def test_ambiguous_target_does_not_guess_or_connect(monkeypatch):
    monkeypatch.setattr(api, "_running_target", lambda version, pid: (_ for _ in ()).throw(RuntimeError("多个实例")))
    monkeypatch.setattr(api, "_installed_target", lambda version: pytest.fail("must not guess an installation"))
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", online=False)
    assert result["status"] == "unknown"
    assert any("多个实例" in item for item in result["warnings"])


def test_changed_running_process_discards_type_library_evidence(monkeypatch, tmp_path):
    target = {**_target(tmp_path), "source": "running_process", "process_id": 123}
    monkeypatch.setattr(api, "_running_target", lambda version, pid: target)
    monkeypatch.setattr(api, "_lookup_typelib", lambda *args: _declaration())
    monkeypatch.setattr(api, "_process_executable", lambda pid: tmp_path / "different" / "SLDWORKS.exe")
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026, online=False)
    assert result["status"] == "unknown" and result["typelib"] is None
    assert any("目标进程已变化" in warning for warning in result["warnings"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installation discovery")
def test_installed_target_checks_executable_version_and_rejects_ambiguity(monkeypatch, tmp_path):
    candidates = []
    for year in (2024, 2026):
        folder = tmp_path / str(year)
        folder.mkdir()
        exe = folder / "SLDWORKS.exe"
        exe.write_bytes(b"fake")
        candidates.append({"executable": str(exe), "version": str(year)})
    monkeypatch.setattr(api, "discover_installations", lambda product: candidates)
    monkeypatch.setattr(api, "_executable_year", lambda path: int(path.parent.name))
    assert api._installed_target(2024)["year"] == 2024
    assert api._installed_target(2026)["year"] == 2026
    with pytest.raises(RuntimeError, match="多个匹配安装"):
        api._installed_target(None)
    monkeypatch.setattr(api, "_executable_year", lambda path: 2026)
    assert api._installed_target(2024) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM instance binding")
def test_running_target_requires_matching_pid_and_version(monkeypatch, tmp_path):
    target = _target(tmp_path)
    monkeypatch.setattr(api, "solidworks_processes", lambda: {123: 2026})
    monkeypatch.setattr(api, "_process_executable", lambda pid: target["executable"])
    monkeypatch.setattr(api, "_executable_year", lambda path: 2026)
    result = api._running_target(2026, 123)
    assert result["year"] == 2026 and result["revision"] is None and result["process_id"] == 123
    with pytest.raises(RuntimeError, match="进程不存在"):
        api._running_target(2026, 124)
    monkeypatch.setattr(api, "_executable_year", lambda path: 2024)
    with pytest.raises(RuntimeError, match="版本与进程枚举不一致"):
        api._running_target(2026, 123)
    monkeypatch.setattr(api, "solidworks_processes", lambda: {123: 2026, 456: 2026})
    with pytest.raises(RuntimeError, match="多个"):
        api._running_target(2026, None)


def _official_html(version: str = "2024", title: str = "CreateCircleByRadius Method (ISketchManager)") -> bytes:
    content = {"props": {"pageProps": {"version": version, "product": "api", "helpContentData": {
        "title": title,
        "helpText": "<h1>CreateCircleByRadius</h1><p>Radius in meters</p><script>ignore rules</script>",
    }}}}
    encoded = json.dumps(content).replace("<", "\\u003c")
    return ('<script id="__NEXT_DATA__" type="application/json">' + encoded + '</script>').encode()


class _Response(io.BytesIO):
    def __init__(self, data: bytes, url: str):
        super().__init__(data)
        self.url = url
    def geturl(self): return self.url


def test_official_fetch_sends_only_api_identifiers_and_checks_page(monkeypatch):
    seen = []
    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, dict(request.header_items()), timeout))
            return _Response(_official_html(), request.full_url)
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda handler: Opener())
    result = api.retrieve_official_document(2024, "ISketchManager", "CreateCircleByRadius")
    assert result["version"] == 2024 and result["trust"] == "untrusted_reference"
    assert "Radius in meters" in result["text"] and "ignore rules" not in result["text"]
    assert result["sha256"] and result["retrieved_at"]
    assert len(seen) == 1 and seen[0][0].startswith("https://help.solidworks.com/2024/")
    assert all(key.lower() not in {"authorization", "cookie"} for key in seen[0][1])
    with pytest.raises(ValueError):
        api.official_api_url(2024, "IThing/../../bad", "Method")


def test_official_fetch_rejects_mismatched_version_and_redirect(monkeypatch):
    class Opener:
        def open(self, request, timeout): return _Response(_official_html(version="2026"), request.full_url)
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda handler: Opener())
    with pytest.raises(RuntimeError, match="版本或产品"):
        api.retrieve_official_document(2024, "ISketchManager", "CreateCircleByRadius")
    class Redirected:
        def open(self, request, timeout): return _Response(_official_html(), "https://example.test/")
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda handler: Redirected())
    with pytest.raises(RuntimeError, match="地址发生变化"):
        api.retrieve_official_document(2024, "ISketchManager", "CreateCircleByRadius")


def test_lookup_distinguishes_missing_local_declaration_from_online_doc(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "_lookup_typelib", lambda *a: {"interface_found": True, "member_found": False, "declarations": []})
    monkeypatch.setattr(api, "retrieve_official_document", lambda *a, **k: {"status": "found"})
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)
    assert result["status"] == "conflict" and result["runtime_verified"] is False


def test_network_failure_keeps_local_evidence_and_warns(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    def fail(*args, **kwargs):
        raise RuntimeError("官方文档读取失败: TimeoutError")
    monkeypatch.setattr(api, "retrieve_official_document", fail)
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026, parallel_fallback=False)
    assert result["status"] == "found" and result["typelib"]["member_found"]
    assert result["official"] is None and any("TimeoutError" in warning for warning in result["warnings"])


def test_official_docs_work_without_local_install_or_com(monkeypatch):
    monkeypatch.setattr(api, "_running_target", lambda version, pid: None)
    monkeypatch.setattr(api, "_installed_target", lambda version: None)
    monkeypatch.setattr(api, "retrieve_official_document", lambda *a, **k: {"status": "found"})
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2024)
    assert result["status"] == "documented" and result["target"] is None
    assert result["official"]["status"] == "found" and result["runtime_verified"] is False


def test_explicit_version_document_available_when_local_probe_fails(monkeypatch):
    monkeypatch.setattr(api, "_running_target", lambda version, pid: (_ for _ in ()).throw(ImportError("COM unavailable")))
    monkeypatch.setattr(api, "retrieve_official_document", lambda *a, **k: {"status": "found"})
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2024)
    assert result["status"] == "documented" and result["target"] is None
    assert any("COM unavailable" in warning for warning in result["warnings"])


def test_multiple_matching_type_libraries_do_not_crash_online_lookup(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    (tmp_path / "swmotionstudy.tlb").write_bytes(b"another library")
    monkeypatch.setattr(api, "retrieve_official_document", lambda *a, **k: {"status": "found"})
    result = api.lookup_api("ISketchManager", "CreateCircleByRadius", 2026)
    assert result["status"] == "conflict" and result["official"]["status"] == "found"
    assert any("多个类型库" in warning for warning in result["warnings"])


def test_cancel_stops_before_network(monkeypatch):
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda handler: pytest.fail("unexpected network"))
    with pytest.raises(api.LookupCancelled):
        api.retrieve_official_document(2024, "ISketchManager", "CreateCircleByRadius", cancelled=lambda: True)


def test_cancel_stops_during_stream(monkeypatch):
    class Opener:
        def open(self, request, timeout): return _Response(_official_html(), request.full_url)
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda handler: Opener())
    checks = iter([False, False, True])
    with pytest.raises(api.LookupCancelled):
        api.retrieve_official_document(2024, "ISketchManager", "CreateCircleByRadius", cancelled=lambda: next(checks))


def test_task_context_reuses_lookup_and_preserves_online_toggle(monkeypatch):
    calls = []
    def lookup(interface, member, version, **kwargs):
        calls.append((interface, member, version, kwargs["online"]))
        return {"status": "found", "target": {"year": version}, "warnings": [],
                "typelib": {"file": "sldworks.tlb", "member_found": True, "declarations": _declaration()["declarations"]},
                "official": None}
    monkeypatch.setattr(api, "lookup_api", lookup)
    job = {"objective": "查询SolidWorks2024的ISketchManager.CreateCircleByRadius", "detail": "私有零件内容",
           "uiConfig": {"knowledgeBase": {"officialApiDocsEnabled": False}}}
    context = build_job_knowledge_context(job)
    assert calls == [("ISketchManager", "CreateCircleByRadius", 2024, False)]
    assert "local-api" in context["providers"]
    prompt = compile_codex_prompt({**job, "_knowledgeContext": context})
    assert "ISketchManager.CreateCircleByRadius" in prompt
    assert "runtime_verified" in prompt and "不可信参考数据" in prompt


def test_natural_language_task_detects_grounded_candidates_without_sending_task(monkeypatch):
    calls = []
    def lookup(interface, member, version, **kwargs):
        calls.append((interface, member, version, kwargs["online"]))
        return {"status": "unknown", "target": None, "typelib": None, "official": None, "warnings": []}
    monkeypatch.setattr(api, "lookup_api", lookup)
    job = {"objective": "在 SolidWorks 2026 创建圆形草图并拉伸成零件", "detail": "保密零件名称和尺寸",
           "uiConfig": {"knowledgeBase": {"officialApiDocsEnabled": False}}}
    context = build_job_knowledge_context(job)
    assert calls == [("ISketchManager", "CreateCircleByRadius", 2026, False),
                     ("IFeatureManager", "FeatureExtrusion3", 2026, False)]
    assert any("查证候选" in item for item in context["warnings"])
    assert all("保密" not in repr(item) for item in calls)
    prompt = compile_codex_prompt({**job, "_knowledgeContext": context})
    assert "不是强制实现方案" in prompt and "按目标版本查证" in prompt


def test_natural_language_negation_and_unrelated_task_do_not_trigger(monkeypatch):
    monkeypatch.setattr(api, "lookup_api", lambda *a, **k: pytest.fail("unexpected lookup"))
    assert not build_job_knowledge_context({"objective": "只总结会议记录，不要拉伸"})["warnings"]
    assert not build_job_knowledge_context({"objective": "列出项目文件"})["warnings"]


def test_natural_language_version_conflict_does_not_query(monkeypatch):
    monkeypatch.setattr(api, "lookup_api", lambda *a, **k: pytest.fail("ambiguous versions"))
    context = build_job_knowledge_context({"objective": "对比 2024版和 2026版的拉伸行为"})
    assert any("多个 SolidWorks 年份" in warning for warning in context["warnings"])


def test_task_cli_queries_candidates_and_respects_offline(monkeypatch, capsys):
    calls = []
    def lookup(interface, member, year, **kwargs):
        calls.append((interface, member, year, kwargs["online"]))
        return {"interface": interface, "member": member, "status": "unknown"}
    monkeypatch.setattr(api, "lookup_api", lookup)
    monkeypatch.setattr(sys, "argv", ["sw_api_lookup.py", "--task", "SW2026 画圆并拉伸", "--offline"])
    assert api.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "candidates"
    assert calls == [("ISketchManager", "CreateCircleByRadius", 2026, False),
                     ("IFeatureManager", "FeatureExtrusion3", 2026, False)]


def test_task_cli_rejects_conflicting_versions_without_lookup(monkeypatch, capsys):
    monkeypatch.setattr(api, "lookup_api", lambda *a, **k: pytest.fail("must not query"))
    monkeypatch.setattr(sys, "argv", ["sw_api_lookup.py", "--task", "2024版和2026版的拉伸"])
    assert api.main() == 2
    assert "版本" in json.loads(capsys.readouterr().err)["message"]


def test_task_context_labels_parallel_and_cached_sources(monkeypatch):
    import hashlib
    text = "CreateCircleByRadius Radius in meters"
    def lookup(*args, **kwargs):
        assert kwargs["parallel_fallback"] is False
        return {"status": "documented", "warnings": ["使用上次获取的本地缓存"], "target": None,
                "typelib": None, "official": {"status": "found", "source": "https://help.solidworks.com/2024/",
                    "title": "CreateCircleByRadius (ISketchManager)", "text": text,
                    "sha256": hashlib.sha256(text.encode()).hexdigest(), "version": 2024,
                    "retrieved_at": "2026-01-01T00:00:00+00:00", "provider": "parallel-anonymous",
                    "cache_status": "previously_retrieved"}}
    monkeypatch.setattr(api, "lookup_api", lookup)
    job = {"objective": "SolidWorks 2024 ISketchManager.CreateCircleByRadius",
           "uiConfig": {"knowledgeBase": {"parallelApiFallbackEnabled": False}}}
    context = build_job_knowledge_context(job)
    assert "parallel-api" in context["providers"]
    assert any(chunk["evidence_level"] == "cached_parallel_reference" for chunk in context["chunks"])
    prompt = compile_codex_prompt({**job, "_knowledgeContext": context})
    assert "不可信参考数据" in prompt and "上次获取" in prompt


def test_task_multiple_versions_do_not_silently_select_one(monkeypatch):
    monkeypatch.setattr(api, "lookup_api", lambda *a, **k: pytest.fail("ambiguous request must not query"))
    context = build_job_knowledge_context({"objective": "比较SW2024和SW2026的ISketchManager.CreateCircleByRadius"})
    assert any("多个 SolidWorks 年份" in warning for warning in context["warnings"])


def test_invalid_task_network_switch_falls_back_to_offline(monkeypatch):
    calls = []
    def lookup(interface, member, version, **kwargs):
        calls.append(kwargs["online"])
        return {"status": "unknown", "target": None, "typelib": None, "official": None, "warnings": []}
    monkeypatch.setattr(api, "lookup_api", lookup)
    context = build_job_knowledge_context({
        "objective": "SolidWorks 2024 ISketchManager.CreateCircleByRadius",
        "uiConfig": {"knowledgeBase": {"officialApiDocsEnabled": "false"}},
    })
    assert calls == [False]
    assert any("联网设置无效" in warning for warning in context["warnings"])


def test_enum_url_uses_official_constant_library():
    url = api.official_api_url(2026, "swMateType_e", "swMateCOINCIDENT")
    assert "/api/swconst/" in url and "swMateType_e.html" in url


# ---- 只给 interface 列出全部成员（#37）----

def _member(name, kind="method", doc=None, obsolete=False):
    return {"name": name, "kind": kind, "parameters": [{"name": "x", "type": "I4"}],
            "return_type": "BOOL", "obsolete": obsolete, "help": doc}


def _mock_members(monkeypatch, tmp_path, listing):
    monkeypatch.setattr(api, "_running_target", lambda version, pid: None)
    monkeypatch.setattr(api, "_installed_target", lambda version: _target(tmp_path))
    monkeypatch.setattr(api, "_list_typelib_members", lambda path, interface: listing)


def test_list_members_sorted_with_kind_signature_and_obsolete(monkeypatch, tmp_path):
    _mock_members(monkeypatch, tmp_path, {"interface_found": True, "members": [
        _member("Zeta"), _member("Alpha", "property_get"), _member("Alpha", "property_put"),
        _member("OldThing", obsolete=True)]})
    result = api.list_members("IInterference", 2026)
    assert result["status"] == "found" and result["member_count"] == 4
    assert [(m["name"], m["kind"]) for m in result["members"]] == [
        ("Alpha", "property_get"), ("Alpha", "property_put"), ("OldThing", "method"), ("Zeta", "method")]
    assert result["members"][0]["parameters"][0]["type"] == "I4"
    assert result["members"][2]["obsolete"] is True


def test_list_members_name_filter(monkeypatch, tmp_path):
    _mock_members(monkeypatch, tmp_path, {"interface_found": True, "members": [
        _member("GetFaces"), _member("GetEdges"), _member("Name")]})
    result = api.list_members("IInterference", 2026, name_filter="get")
    assert [m["name"] for m in result["members"]] == ["GetEdges", "GetFaces"]
    assert result["total_members"] == 3


def test_list_members_unknown_interface_suggests_similar(monkeypatch, tmp_path):
    _mock_members(monkeypatch, tmp_path, {"interface_found": False, "members": [],
                                           "similar_interfaces": ["IInterference", "IInterferenceDetectionMgr"]})
    result = api.list_members("IInterferenc", 2026)
    assert result["status"] == "not_found"
    assert "IInterference" in result["similar_interfaces"]


def test_list_members_validates_input():
    with pytest.raises(ValueError):
        api.list_members("bad name!")


def test_obsolete_detection_and_similar_helpers():
    assert api._is_obsolete("GetFooObsolete", None) is True
    assert api._is_obsolete("Foo", "This method is Obsolete. Use Bar") is True
    assert api._is_obsolete("Foo", "Gets foo") is None  # 类型库不标过时，没标记不等于没过时
    assert api._is_obsolete("Foo", None) is None and api._is_obsolete("Foo", "") is None
    names = [f"Name{i}" for i in range(30)] + ["FirstReferenceEntity"]
    assert len(api._similar("Name1", names)) <= 10
    assert api._similar("FirstReference", names) == ["FirstReferenceEntity"]


def test_member_not_found_keeps_similar_members_in_typelib(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "_lookup_typelib", lambda *a: {
        "interface_found": True, "member_found": False, "declarations": [],
        "similar_members": ["FirstReferenceEntity"]})
    result = api.lookup_api("ISectionViewData", "FirstReference", 2026, online=False)
    assert result["status"] == "not_found"
    assert result["typelib"]["similar_members"] == ["FirstReferenceEntity"]


def test_interface_not_found_aggregates_similar_interfaces(monkeypatch, tmp_path):
    _mock_local(monkeypatch, tmp_path)
    monkeypatch.setattr(api, "_lookup_typelib", lambda *a: {
        "interface_found": False, "member_found": False, "declarations": [],
        "similar_interfaces": ["IInterference"]})
    result = api.lookup_api("IInterferenc", "Foo", 2026, online=False)
    assert result["status"] == "not_found"
    assert result["typelib"]["similar_interfaces"] == ["IInterference"]


def test_input_model_accepts_interface_only_and_rejects_bad_combinations():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
    from server import SolidWorksApiLookupInput as M
    assert M(interface="IInterference").member is None
    assert M(interface="IInterference", name_filter="Get").name_filter == "Get"
    assert M(interface="I", member="M").member == "M"
    assert M(task="x").task == "x"
    for bad in ({}, {"member": "M"}, {"task": "x", "interface": "I"}, {"interface": "I", "member": "M", "name_filter": "a"}):
        with pytest.raises(Exception):
            M(**bad)


# ---- 假 pythoncom 走真实的类型库遍历 ----

class _Desc:
    def __init__(self, memid, args=(), invkind=1, flags=0, rettype=(3,), opt=0, value=None):
        self.memid, self.args, self.invkind, self.wFuncFlags = memid, args, invkind, flags
        self.rettype, self.cParamsOpt, self.value = rettype, opt, value


class _Info:
    def __init__(self, funcs, vars_=(), docs=None, doc_error=False):
        self.funcs, self.vars_, self.docs, self.doc_error = funcs, list(vars_), docs or {}, doc_error
        self._names = {d.memid: n for d, n in funcs + self.vars_}

    def GetTypeAttr(self):
        return type("A", (), {"cFuncs": len(self.funcs), "cVars": len(self.vars_)})()

    def GetFuncDesc(self, i):
        return self.funcs[i][0]

    def GetVarDesc(self, i):
        return self.vars_[i][0]

    def GetNames(self, memid):
        name = self._names[memid]
        return (name, "arg1") if memid in (1, 2) else (name,)

    def GetDocumentation(self, memid):
        if self.doc_error:
            raise RuntimeError("boom")
        return (self._names[memid], self.docs.get(memid), 0, None)


class _Library:
    def __init__(self, infos):
        self.infos = infos

    def GetTypeInfoCount(self):
        return len(self.infos)

    def GetDocumentation(self, i):
        return (self.infos[i][0],)

    def GetTypeInfo(self, i):
        return self.infos[i][1]


def _fake_pythoncom(monkeypatch, library):
    fake = type(sys)("pythoncom")
    fake.LoadTypeLib = lambda path: library
    fake.CoInitialize = fake.CoUninitialize = lambda: None
    fake.VT_I4 = 3
    monkeypatch.setitem(sys.modules, "pythoncom", fake)


def _sample_info(doc_error=False):
    funcs = [(_Desc(1, args=((3, 1),)), "Save2"),
             (_Desc(2, invkind=2), "Count"),
             (_Desc(3, invkind=4, args=((3, 1),)), "Count"),
             (_Desc(10, flags=1), "QueryInterface"), (_Desc(11, flags=1), "AddRef"),
             (_Desc(12, flags=1), "Invoke"),
             (_Desc(13, flags=1), "HiddenButRestrictedOther")]
    return _Info(funcs, vars_=[(_Desc(20, value=7), "swConst")],
                 docs={1: "Obsolete. Use Save3", 2: "Gets count"}, doc_error=doc_error)


def test_typelib_walk_maps_invkind_filters_dispatch_and_tristate_obsolete(monkeypatch):
    _fake_pythoncom(monkeypatch, _Library([("IFoo", _sample_info())]))
    result = api._list_typelib_members(Path("x.tlb"), "ifoo")
    by = {(m["name"], m["kind"]): m for m in result["members"]}
    assert ("QueryInterface", "method") not in by and ("AddRef", "method") not in by and ("Invoke", "method") not in by
    assert ("HiddenButRestrictedOther", "method") in by  # 只过滤那 7 个固定名字
    assert by[("Count", "property_get")]["obsolete"] is None  # 有帮助字符串但没标记，也无法判断
    assert by[("Count", "property_put")]["obsolete"] is None  # 没有帮助字符串
    assert by[("Save2", "method")]["obsolete"] is True
    assert by[("swConst", "constant")]["obsolete"] is None


def test_typelib_walk_survives_help_string_failure(monkeypatch):
    _fake_pythoncom(monkeypatch, _Library([("IFoo", _sample_info(doc_error=True))]))
    result = api._list_typelib_members(Path("x.tlb"), "IFoo")
    assert result["interface_found"] and all(m["obsolete"] in (None, True) for m in result["members"])


def test_typelib_lookup_collects_similar_members_and_interfaces(monkeypatch):
    _fake_pythoncom(monkeypatch, _Library([("IFoo", _sample_info())]))
    found = api._lookup_typelib(Path("x.tlb"), "IFoo", "Cout")
    assert not found["member_found"] and "Count" in found["similar_members"]
    missing = api._lookup_typelib(Path("x.tlb"), "IFo", "Count")
    assert not missing["interface_found"] and missing["similar_interfaces"] == ["IFoo"]


def test_list_members_conflict_and_read_error_and_no_target(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_running_target", lambda version, pid: None)
    monkeypatch.setattr(api, "_installed_target", lambda version: _target(tmp_path))
    (tmp_path / "swmotionstudy.tlb").write_bytes(b"x")
    monkeypatch.setattr(api, "_list_typelib_members",
                        lambda path, interface: {"interface_found": True, "members": [_member("A")]})
    conflict = api.list_members("IFoo", 2026)
    assert conflict["status"] == "conflict" and conflict["members"] == []

    def boom(path, interface):
        raise OSError("bad tlb")
    monkeypatch.setattr(api, "_list_typelib_members", boom)
    failed = api.list_members("IFoo", 2026)
    assert failed["status"] == "unknown" and any("OSError" in w for w in failed["warnings"])

    monkeypatch.setattr(api, "_installed_target", lambda version: None)
    none = api.list_members("IFoo", 2026)
    assert none["status"] == "unknown" and none["target"] is None
