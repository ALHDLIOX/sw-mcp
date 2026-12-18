"""Offline tests for session rebuilds and opt-in disk writes."""
import json
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

from scripts import sw_connect, sw_documents, sw_output_summary
from scripts.sw_rebuild import rebuild_check


@pytest.fixture
def session(tmp_path, monkeypatch):
    docs = []
    for name, kind in [("root", 2), ("sub", 2), ("part", 1)]:
        path = tmp_path / name
        path.write_text(name)
        docs.append(Obj(GetTitle=name, GetPathName=str(path), GetType=kind,
                        GetSaveFlag=False, Extension=Obj(NeedsRebuild2=True)))
    root, sub, part = docs
    part.GetPartBox = lambda _: [0., 0., 0., 1., 1., 1.]
    part.ConfigurationManager = Obj(ActiveConfiguration=Obj(Name="Short"))
    part.Extension.CreateMassProperty = lambda: Obj(Volume=1.)
    sub.Extension.NeedsRebuild2 = lambda: False
    matrix = Obj(ArrayData=[0.] * 16)
    child = Obj(Name2="sub-1/part-1", ReferencedConfiguration="Short", Transform2=matrix, GetPathName=part.GetPathName)
    root.GetComponents = lambda _: [child, Obj(Name2="sub-1", Transform2=Obj(ArrayData=[0.] * 16),
                                             GetPathName=sub.GetPathName)]
    sub.GetComponents = lambda _: [child]
    sw = Obj(GetDocuments=docs, ActiveDoc=root, saved=[], delta=0.)

    def rebuild():
        for doc in docs:
            doc.GetSaveFlag = True
            doc.Extension.NeedsRebuild2 = False
        matrix.ArrayData[9] += sw.delta
        return True

    def save(doc):
        sw.saved.append(doc.GetTitle)
        Path(doc.GetPathName).write_text("saved")
        return True

    root.EditRebuild3 = rebuild
    monkeypatch.setattr(sw_connect, "save_document", save)
    return sw, root


def test_diagnose(session):
    sw, root = session
    listing = sw_documents.list_documents(sw, top_level=lambda _: set())
    page = sw_output_summary.shape_documents(listing, limit=2)
    assert listing["needs_rebuild_count"] == page["needs_rebuild_count"] == 2
    assert [d["needs_rebuild"] for d in page["documents"]] == [True, False]
    sw.delta = 1e-7
    result = rebuild_check(sw, root)
    assert result["dirty_before"] == result["needs_rebuild_after"] == []
    assert result["newly_dirty"] == [d.GetPathName for d in sw.GetDocuments]
    assert result["geometry_changed"] is False
    assert sw.saved == result["backups"] == []


@pytest.mark.parametrize("names", [None, ["sub"], []])
def test_save(session, names):
    sw, root = session
    allowed = None if names is None else [d.GetPathName for d in sw.GetDocuments if d.GetTitle in names]
    result = rebuild_check(sw, root, save_dirty=True, only_paths=allowed)
    assert sw.saved == (["part", "sub", "root"] if names is None else names)
    assert [Path(b["backup"]).read_text() for b in result["backups"]] == sw.saved


def test_changed_and_backup_collision(session, tmp_path):
    sw, root = session
    sw.delta = 0.01
    opts = dict(save_dirty=True, backup_dir=tmp_path / "backup")
    blocked = rebuild_check(sw, root, **opts)
    assert blocked["status"] == "blocked" and blocked["geometry_changed"]
    assert not sw.saved and not blocked["backups"]
    opts["allow_save_on_geometry_change"] = True
    saved = rebuild_check(sw, root, **opts)
    assert saved["status"] == "ok"
    assert rebuild_check(sw, root, **opts)["failed"][0]["stage"] == "backup"
    assert Path(saved["backups"][0]["backup"]).read_text() == "part"
    assert len(sw.saved) == 3


def test_part_geometry(session):
    sw, root = session
    root.GetType = 1
    root.GetPartBox = lambda _: [0.] * 5 + [float(root.GetSaveFlag)]
    root.Extension.CreateMassProperty = lambda: Obj(Volume=float(root.GetSaveFlag))
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "blocked"
    assert [d["item"] for d in result["geometry_diffs"]] == ["bounds_mm", "volume_mm3"]


def test_skip_read_only_and_unsaved(session):
    sw, root = session
    sw.GetDocuments[1].GetReadOnlyState = lambda: True
    sw.GetDocuments[2].GetPathName = ""
    result = rebuild_check(sw, root, save_dirty=True)
    assert sw.saved == ["root"]
    assert {item["reason"] for item in result["skipped"]} == {"no_path", "read_only"}


def test_unavailable_geometry_blocks_save(session):
    sw, root = session
    root.GetComponents = lambda _: None
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "blocked" and result["geometry_errors"]
    assert not sw.saved


def test_failed_rebuild_never_saves(session):
    sw, root = session
    root.GetSaveFlag = True
    root.EditRebuild3 = False
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "failed" and not result["newly_dirty"]
    assert not sw.saved


def test_server_open_and_rebuild(session, monkeypatch):

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server

    sw, root = session
    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "_coinitialize", lambda: None)
    monkeypatch.setattr(server, "_artifact_access", lambda: Obj(publish=lambda payload: []))
    monkeypatch.setattr(server, "connect_solidworks", lambda **kwargs: (sw, root), raising=False)
    monkeypatch.setattr(server, "get_com_member", sw_documents.get_com_member, raising=False)

    def open_doc(sw, path, state, **kwargs):
        state.update(load_warnings={"code": 32, "names": ["swFileLoadWarning_NeedsRegen"]},
                     needs_rebuild=True)
        return root

    monkeypatch.setattr(server, "open_document", open_doc, raising=False)
    opened = json.loads(server.solidworks_open_document(Obj(path=root.GetPathName, read_only=False, silent=True,
                                                 response_format=server.ResponseFormat.JSON)))
    assert opened["needs_rebuild_count"] == 2 and opened["load_warnings"]["code"] == 32
    assert [d["title"] for d in opened["needs_rebuild_documents"]] == ["root", "part"]
    diagnostic = json.loads(server.solidworks_rebuild_check())
    assert diagnostic["status"] == "ok", diagnostic
    assert diagnostic["geometry_changed"] is False and diagnostic["saved_paths"] == []
    assert not sw.saved
    saved = json.loads(server.solidworks_rebuild_check(server.SolidWorksRebuildCheckInput(save_dirty=True)))
    assert saved["status"] == "ok", saved
    assert saved["saved_paths"] == [d.GetPathName for d in reversed(sw.GetDocuments)]
    for response in (diagnostic, saved):
        assert "unverified_fields" not in response and "saved" not in response


@pytest.mark.parametrize("change", ["volume", "bounds", "missing"])
def test_stationary_component_shape_guard(session, change):
    sw, root = session
    part = sw.GetDocuments[2]
    if change == "volume":
        part.Extension.CreateMassProperty = lambda: Obj(Volume=1. + part.GetSaveFlag)
    elif change == "bounds":
        part.GetPartBox = lambda _: [0.] * 5 + [1. + part.GetSaveFlag]
    else:
        part.GetPartBox = lambda _: None if part.GetSaveFlag else [0.] * 6
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["geometry_changed"] and result["status"] == "blocked"
    assert "this rebuild only" in result["message"]
    assert not sw.saved and not result["backups"]
    if change == "missing":
        assert result["geometry_errors"]
    else:
        assert [d["path"] for d in result["geometry_diffs"]] == [part.GetPathName]


@pytest.mark.parametrize("literal,other", [("$PROJECT", "shared"), ("straße", "strasse")])
def test_only_paths_keeps_literal_names(session, tmp_path, monkeypatch, literal, other):
    sw, root = session
    monkeypatch.setenv("PROJECT", other)
    part = sw.GetDocuments[2]
    path = tmp_path / literal
    path.write_text("original")
    part.GetPathName = str(path)
    result = rebuild_check(sw, root, save_dirty=True, only_paths=[str(tmp_path / other)])
    assert not result["saved_paths"] and not sw.saved
    assert path.read_text() == "original"


def test_duplicate_document_path_blocks_save(session):
    sw, root = session
    sw.GetDocuments[1].GetPathName = root.GetPathName
    result = rebuild_check(sw, root, save_dirty=True, only_paths=[root.GetPathName])
    assert result["status"] == "blocked" and not sw.saved


def test_assembly_order_across_configurations(session, tmp_path):
    sw, root = session
    _, sub, part = sw.GetDocuments
    path = tmp_path / "z-child"
    path.write_text("child")
    child = Obj(GetTitle=path.name, GetPathName=str(path), GetType=2, GetSaveFlag=False,
                Extension=Obj(NeedsRebuild2=False), GetComponents=lambda direct: [Obj(GetPathName=part.GetPathName)])
    sw.GetDocuments.append(child)

    # Root references a configuration of sub where z-child is suppressed.
    # The open sub document's configuration nevertheless depends on z-child.
    sub_instance = Obj(Name2="sub-1", GetPathName=sub.GetPathName, Transform2=Obj(ArrayData=[0.] * 16))
    root.GetComponents = lambda direct: [sub_instance]
    sub.GetComponents = lambda direct: [Obj(GetPathName=str(path))] if direct else []
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "ok"
    assert sw.saved == ["part", "z-child", "sub", "root"]


def test_cycle_blocks_before_backup(session):
    sw, root = session
    sw.GetDocuments[1].GetComponents = lambda direct: [Obj(GetPathName=root.GetPathName)]
    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "blocked" and not result["backups"] and not sw.saved


def test_missing_snapshot_for_excluded_part_does_not_block(session):
    sw, root = session
    sw.GetDocuments[2].GetPartBox = lambda _: None
    result = rebuild_check(sw, root, save_dirty=True, only_paths=[root.GetPathName])
    assert result["status"] == "ok"
    assert result["saved_paths"] == [root.GetPathName]


@pytest.mark.parametrize("multiple", [False, True], ids=["long-vs-short", "long-and-short"])
def test_uncovered_part_configuration_blocks_save(session, multiple):
    sw, root = session
    part = sw.GetDocuments[2]
    instances = root.GetComponents(False)
    if multiple:
        instances.append(Obj(Name2="part-2", GetPathName=part.GetPathName,
                             ReferencedConfiguration="Long", Transform2=Obj(ArrayData=[0.] * 16)))
    else:
        instances[0].ReferencedConfiguration = "Long"
    root.GetComponents = lambda _: instances

    result = rebuild_check(sw, root, save_dirty=True)
    assert result["status"] == "blocked" and not sw.saved and not result["backups"]
    assert any(part.GetPathName in error and "Long" in error for error in result["geometry_errors"])
    override = rebuild_check(sw, root, save_dirty=True, allow_save_on_geometry_change=True)
    assert override["status"] == "ok" and part.GetPathName in override["saved_paths"]
    assert override["geometry_errors"] == result["geometry_errors"]


def test_diagnosis_ignores_unrelated_unmeasurable_part(session, tmp_path):
    sw, root = session
    other = Obj(GetTitle="other", GetPathName=str(tmp_path / "other"), GetType=1,
                GetSaveFlag=False, Extension=Obj(NeedsRebuild2=False))
    sw.GetDocuments.append(other)
    result = rebuild_check(sw, root)
    assert result["geometry_changed"] is False and not result["geometry_errors"]
    sw.GetDocuments[2].GetPartBox = lambda _: None
    result = rebuild_check(sw, root)
    assert result["geometry_changed"] is True
    assert len(result["geometry_errors"]) == 1
    assert sw.GetDocuments[2].GetPathName in result["geometry_errors"][0]
