"""Offline tests for session rebuilds and opt-in disk writes."""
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
    sub.Extension.NeedsRebuild2 = lambda: False
    matrix = Obj(ArrayData=[0.] * 16)
    child = Obj(Name2="sub-1/part-1", Transform2=matrix, GetPathName=part.GetPathName)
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
    allowed = None if names is None else [d.GetPathName.upper() for d in sw.GetDocuments if d.GetTitle in names]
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
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt: op())
    monkeypatch.setattr(server, "connect_solidworks", lambda **kwargs: (sw, root), raising=False)
    monkeypatch.setattr(server, "get_com_member", sw_documents.get_com_member, raising=False)

    def open_doc(sw, path, state, **kwargs):
        state.update(load_warnings={"code": 32, "names": ["swFileLoadWarning_NeedsRegen"]},
                     needs_rebuild=True)
        return root

    monkeypatch.setattr(server, "open_document", open_doc, raising=False)
    opened = server.solidworks_open_document(Obj(path=root.GetPathName, read_only=False, silent=True,
                                                 response_format="json"))
    assert opened["needs_rebuild_count"] == 2 and opened["load_warnings"]["code"] == 32
    assert [d["title"] for d in opened["needs_rebuild_documents"]] == ["root", "part"]
    assert server.solidworks_rebuild_check()["geometry_changed"] is False
    assert not sw.saved
