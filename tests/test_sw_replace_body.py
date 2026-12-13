"""原地替换导入实体（issue #32）的离线测试：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_replace_body as rb  # noqa: E402

NOW = lambda: datetime(2026, 12, 12, 10, 30, 0)  # noqa: E731
BOX = (0.0, 0.0, 0.0, 0.1, 0.05, 0.02)


class FakeBody:
    def __init__(self, volume_m3=1e-4, faces=12, box=BOX):
        self.volume_m3, self.faces, self.box = volume_m3, faces, box

    def GetMassProperties(self, _density):
        return [0.0, 0.0, 0.0, self.volume_m3, 0.01, 0.1]

    def GetBodyBox(self):
        return list(self.box)

    def GetFaceCount(self):
        return self.faces

    def Copy(self):
        return FakeBody(self.volume_m3, self.faces, self.box)


class FakeFeature:
    def __init__(self, name, type_name):
        self.Name, self.type_name = name, type_name
        self._next = None

    def GetTypeName2(self):
        return self.type_name

    def GetNextFeature(self):
        return self._next

    def Select2(self, append, mark):
        self.selected = True
        return True


class FakePart:
    """零件：特征链 + 实体；支持删除、CreateFeatureFromBody3、EditUndo2（按快照回退）。"""

    def __init__(self, path, title="P117", features=None, bodies=None, read_only=False, save_flag=False):
        self.path, self.title = str(path), title
        self.features = features if features is not None else default_features()
        self.bodies = bodies if bodies is not None else [FakeBody()]
        self.read_only, self.save_flag = read_only, save_flag
        self.history = []
        self.undo_works = True
        self.create_volume_factor = 1.0
        self.create_returns_feature = True
        self.rebuild_ok = True
        self.saved = 0
        self.unlock_ok = True
        self.calls = []
        self.delete_works = True

    # 文档信息
    def SetReadOnlyState(self, state):
        """IModelDoc2.SetReadOnlyState：成功返回 True 并解除只读。"""
        self.calls.append(("SetReadOnlyState", state))
        if self.unlock_ok:
            self.read_only = bool(state)
        return self.unlock_ok

    def GetType(self):
        return 1

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return self.title

    def GetSaveFlag(self):
        return self.save_flag

    def IsOpenedReadOnly(self):
        return self.read_only

    # 特征树
    def FirstFeature(self):
        for first, second in zip(self.features, self.features[1:]):
            first._next = second
        if self.features:
            self.features[-1]._next = None
        return self.features[0] if self.features else None

    def GetBodies2(self, body_type, hidden):
        assert body_type == 0
        return list(self.bodies)

    def ClearSelection2(self, _all):
        pass

    def EditDelete(self):
        """与真机一样是无返回值的方法（318 实测返回 None）。"""
        self.calls.append("EditDelete")
        if not self.delete_works:
            return None
        self.history.append((list(self.features), list(self.bodies)))
        self.features = [f for f in self.features if not getattr(f, "selected", False)]
        self.bodies = []
        return None

    def CreateFeatureFromBody3(self, body, simplify, options):
        self.calls.append(("CreateFeatureFromBody3", simplify, options))
        if not self.create_returns_feature:
            return None
        self.history.append((list(self.features), list(self.bodies)))
        feature = FakeFeature("Imported1", "BaseBody")
        self.features = self.features + [feature]
        self.bodies = [FakeBody(body.volume_m3 * self.create_volume_factor, body.faces, body.box)]
        return feature

    def ForceRebuild3(self, top_only):
        return self.rebuild_ok

    def EditUndo2(self, steps):
        self.calls.append(("EditUndo2", steps))
        if not self.undo_works:
            return
        for _ in range(steps):
            self.features, self.bodies = self.history.pop()


def default_features():
    return [
        FakeFeature("Front Plane", "RefPlane"), FakeFeature("Top Plane", "RefPlane"),
        FakeFeature("Right Plane", "RefPlane"), FakeFeature("Origin", "OriginProfileFeature"),
        FakeFeature("Material <not specified>", "MaterialFolder"), FakeFeature("Imported1", "BaseBody"),
    ]


class FakeStepDoc:
    def __init__(self, bodies=None, title="P117_new"):
        self.bodies = bodies if bodies is not None else [FakeBody()]
        self.title = title

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return ""

    def GetBodies2(self, body_type, hidden):
        return list(self.bodies)


class FakeComponent:
    def __init__(self, path):
        self.path = path

    def GetPathName(self):
        return self.path


class FakeAssembly:
    def __init__(self, path, component_paths):
        self.path, self.component_paths = str(path), component_paths
        self.rebuilt = 0
        self.rebuild_ok = True

    def GetType(self):
        return 2

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return Path(self.path).name

    def GetComponents(self, top_only):
        return [FakeComponent(p) for p in self.component_paths]

    def ForceRebuild3(self, top_only):
        self.rebuilt += 1
        return self.rebuild_ok


class FakeSW:
    def __init__(self, documents):
        self.docs = list(documents)
        self.ActiveDoc = self.docs[0] if self.docs else None
        self.closed = []

    def GetDocuments(self):
        return list(self.docs)

    def CloseDoc(self, name):
        """按标题或完整路径关第一个匹配的文档（与真机一样，重名时可能关到别的文档）。"""
        self.closed.append(name)
        for doc in self.docs:
            if name in (doc.GetTitle(), doc.GetPathName()):
                self.docs.remove(doc)
                break


class Rig:
    """装好假 SW、假 ops 和磁盘文件的一次替换。"""

    def __init__(self, tmp_path, *, step_doc=None, preopen_step=False, **part_kwargs):
        self.dir = tmp_path
        self.part_file = tmp_path / "P117.SLDPRT"
        self.part_file.write_bytes(b"part-bytes")
        self.step_file = tmp_path / "P117_new.step"
        self.step_file.write_text("ISO-10303-21;")
        self.part = FakePart(self.part_file, **part_kwargs)
        self.step_doc = step_doc or FakeStepDoc()
        self.asm = FakeAssembly(tmp_path / "A024.SLDASM", [str(self.part_file)])
        self.sw = FakeSW([self.part, self.asm])
        self.preopen_step = preopen_step
        if preopen_step:
            self.sw.docs.append(self.step_doc)
        self.log = []
        self.save_ok = True
        self.interference_calls = []
        self.undo_count = 0

        def load_step(sw, path):
            self.log.append(("load_step", path))
            if not self.preopen_step:
                sw.docs.append(self.step_doc)
            sw.ActiveDoc = self.step_doc
            return self.step_doc

        def activate(sw, path):
            self.log.append(("activate", Path(path).name))
            sw.ActiveDoc = next(d for d in sw.docs if Path(d.GetPathName()).name == Path(path).name)

        def save(model):
            self.log.append(("save", model.read_only))
            if model.read_only:
                return False
            model.saved += 1
            return self.save_ok

        def interference(asm):
            self.interference_calls.append(asm)
            return {"status": "warn", "interference_count": 1, "severity": "minor", "max_volume_mm3": 2.5,
                    "errors": [], "items": [{"index": 0, "volume_mm3": 2.5}]}

        self.ops = rb.ReplaceOps(
            load_step=load_step, activate=activate, save=save, interference=interference)

    def run(self, **kwargs):
        kwargs.setdefault("part_path", str(self.part_file))
        return rb.replace_imported_body(self.sw, str(self.step_file), ops=self.ops, now=NOW, **kwargs)


def test_replaces_single_imported_feature_and_reads_back(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run()
    assert result["status"] == "ok"
    assert "saved" not in result and "success" not in result  # 顶层不放布尔，避免被判成出错
    assert result["replaced_feature"] == "Imported1"
    assert result["readback"] == {"volume_diff_mm3": 0.0, "bbox_max_diff_mm": 0.0, "face_count_match": True}
    assert result["after"]["volume_mm3"] == pytest.approx(100000.0)
    assert result["after"]["face_count"] == 12
    assert result["after"]["bbox_max_mm"] == pytest.approx([100.0, 50.0, 20.0])
    assert ("CreateFeatureFromBody3", False, 1) in rig.part.calls
    assert result["save"] == {"ok": True, "read_only_before": False, "set_writable_called": False}
    assert rig.part.saved == 1
    # 备份：零件旁边带时间戳子目录，文件名带时间戳，内容与原文件一致
    backup = Path(result["backup"]["path"])
    assert backup.parent == tmp_path / "_backup_20261212_103000"
    assert backup.read_bytes() == b"part-bytes"
    # 自己读进来的 STEP 文档用完关掉
    assert result["step_document_closed"] is True and rig.sw.closed == ["P117_new"]
    assert result["parent"] is None


def test_step_import_feature_type_mbimport_is_accepted(tmp_path):
    # 318 实测：SW 2024 打开 STEP 另存的零件，导入特征名 "xxx.step<1>"、类型 MBimport
    features = default_features()[:5] + [FakeFeature("p58_v1.step<1>", "MBimport")]
    result = Rig(tmp_path, features=features).run()
    assert result["status"] == "ok"
    assert result["replaced_feature"] == "p58_v1.step<1>"


def test_delete_without_effect_errors_without_undo(tmp_path):
    # EditDelete 没有返回值；删没删看特征树。没删掉时不能 EditUndo2，否则会撤掉用户之前的操作
    rig = Rig(tmp_path)
    rig.part.delete_works = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["part_modified_in_memory"] is False and result["reverted"] is None
    assert not any(isinstance(c, tuple) and c[0] == "EditUndo2" for c in rig.part.calls)
    assert rig.part.saved == 0


def test_custom_backup_dir_and_existing_backup_not_overwritten(tmp_path):
    target = tmp_path / "bk"
    first = Rig(tmp_path).run(backup_dir=str(target))
    rig = Rig(tmp_path)
    rig.part_file.write_bytes(b"replaced-bytes")  # 第一次替换后磁盘上已是新内容
    second = rig.run(backup_dir=str(target))
    assert Path(first["backup"]["path"]).parent == target
    assert first["backup"]["path"] != second["backup"]["path"]
    assert Path(first["backup"]["path"]).read_bytes() == b"part-bytes"  # 旧备份保持原样
    assert Path(second["backup"]["path"]).read_bytes() == b"replaced-bytes"


def test_extra_feature_refuses_without_touching_anything(tmp_path):
    features = default_features() + [FakeFeature("Boss-Extrude1", "Extrusion")]
    rig = Rig(tmp_path, features=features)
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "inspect"
    assert "Boss-Extrude1" in result["message"]
    assert result["part_modified_in_memory"] is False and result["backup_path"] is None
    assert not (tmp_path / "_backup_20261212_103000").exists()
    assert not any(entry[0] == "load_step" for entry in rig.log)
    assert rig.part.calls == [] and rig.part.saved == 0


def test_user_reference_plane_counts_as_extra_feature(tmp_path):
    features = default_features() + [FakeFeature("基准面1", "RefPlane")]
    result = Rig(tmp_path, features=features).run()
    assert result["status"] == "error" and "基准面1" in result["message"]


@pytest.mark.parametrize("names,count", [([], 0), (["Imported1", "Imported2"], 2)])
def test_requires_exactly_one_imported_feature(tmp_path, names, count):
    features = default_features()[:5] + [FakeFeature(n, "BaseBody") for n in names]
    result = Rig(tmp_path, features=features).run()
    assert result["status"] == "error" and result["stage"] == "inspect"
    assert f"实际 {count} 个" in result["message"]


def test_volume_mismatch_errors_reverts_and_does_not_save(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 1.001
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "verify"
    assert "体积" in result["message"]
    assert result["reverted"] is True and result["part_modified_in_memory"] is False
    assert ("EditUndo2", 2) in rig.part.calls
    assert rig.part.saved == 0
    assert Path(result["backup_path"]).read_bytes() == b"part-bytes"
    assert [f.Name for f in rig.part.features][-1] == "Imported1"  # 撤回后原导入特征回来了
    assert rig.sw.closed == ["P117_new"]


def test_face_count_and_bbox_mismatch_reported(tmp_path):
    rig = Rig(tmp_path, step_doc=FakeStepDoc([FakeBody(faces=14, box=(0, 0, 0, 0.2, 0.05, 0.02))]))
    # 零件里的导入体按 STEP 复制，所以人为让回读体与 STEP 不同
    rig.part.create_volume_factor = 1.0
    original_create = rig.part.CreateFeatureFromBody3

    def create(body, simplify, options):
        feature = original_create(body, simplify, options)
        rig.part.bodies = [FakeBody(body.volume_m3, 13, (0, 0, 0, 0.2005, 0.05, 0.02))]
        return feature

    rig.part.CreateFeatureFromBody3 = create
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "verify"
    assert "面数" in result["message"] and "包围盒" in result["message"]


def test_undo_failure_is_reported_not_hidden(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 2.0
    rig.part.undo_works = False
    result = rig.run()
    assert result["status"] == "error"
    assert result["reverted"] is False and result["part_modified_in_memory"] is True
    assert "关闭" in result["recovery"] and result["backup_path"] in result["recovery"]
    assert rig.part.saved == 0


def test_create_feature_none_undoes_the_delete(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_returns_feature = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["reverted"] is True
    assert ("EditUndo2", 1) in rig.part.calls
    assert [f.Name for f in rig.part.features][-1] == "Imported1"


def test_read_only_part_is_made_writable_and_recorded(tmp_path):
    rig = Rig(tmp_path, read_only=True)
    result = rig.run()
    assert result["status"] == "ok"
    assert result["save"] == {"ok": True, "read_only_before": True, "set_writable_called": True}
    assert rig.part.read_only is False and ("save", False) in rig.log


def test_save_failure_reverts_and_reports_disk_untouched(tmp_path):
    rig = Rig(tmp_path)
    rig.save_ok = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "save"
    assert result["disk_file_modified"] == "unknown" and result["reverted"] is True


def test_parent_assembly_rebuilt_and_interference_checked(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok"
    assert result["parent"]["rebuild_ok"] is True
    assert result["parent"]["interference"]["interference_count"] == 1
    assert result["parent"]["interference_items"] == [{"index": 0, "volume_mm3": 2.5}]
    assert rig.interference_calls == [rig.asm] and rig.asm.rebuilt == 1
    names = [entry[1] for entry in rig.log if entry[0] == "activate"]
    assert "A024.SLDASM" in names and names[-1] == "P117.SLDPRT"  # 保存前切回零件


def test_parent_not_using_part_refuses_before_backup(tmp_path):
    rig = Rig(tmp_path)
    rig.asm.component_paths = [str(tmp_path / "other.SLDPRT")]
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "error" and result["stage"] == "resolve"
    assert result["backup_path"] is None and rig.part.calls == []


def test_parent_not_open_refuses(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run(parent_path=str(tmp_path / "missing.SLDASM"))
    assert result["status"] == "error" and "未打开" in result["message"]


def test_uses_active_part_when_no_path(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run(part_path=None)
    assert result["status"] == "ok"
    assert result["part"]["path"] == str(rig.part_file)


def test_unsaved_part_refused(tmp_path):
    rig = Rig(tmp_path, save_flag=True)
    result = rig.run()
    assert result["status"] == "error" and "未保存" in result["message"] and rig.part.calls == []


def test_step_with_two_bodies_refused_and_temp_doc_closed(tmp_path):
    rig = Rig(tmp_path, step_doc=FakeStepDoc([FakeBody(), FakeBody()]))
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "load_step"
    assert result["part_modified_in_memory"] is False and rig.part.calls == []
    assert rig.sw.closed == ["P117_new"]


def test_preopened_step_document_is_not_closed(tmp_path):
    rig = Rig(tmp_path, preopen_step=True)
    result = rig.run()
    assert result["status"] == "ok"
    assert result["step_document_closed"] is None and rig.sw.closed == []


def test_bad_step_path(tmp_path):
    rig = Rig(tmp_path)
    rig.step_file.unlink()
    assert rig.run()["stage"] == "resolve"
    other = tmp_path / "x.sldprt"
    other.write_text("x")
    result = rb.replace_imported_body(rig.sw, str(other), ops=rig.ops, now=NOW)
    assert result["status"] == "error" and ".step" in result["message"]


def test_tool_registered_graded_and_wired(tmp_path, monkeypatch):
    import policy
    import server

    name = "solidworks_replace_imported_body"
    assert name in server.mcp._tool_manager._tools
    effect, note = policy.classify(name)
    assert effect is policy.Effect.DESTRUCTIVE and "备份" in note
    assert policy.needs_active_document_identity(name) and not policy.supports_document_identity(name)

    seen = {}
    monkeypatch.setattr(server, "_run_locked", lambda op, response_format, **kw: op())
    monkeypatch.setattr(server, "connect_solidworks", lambda wait_seconds=1: ("SW", None), raising=False)

    def fake_replace(sw, step, **kwargs):
        seen.update(sw=sw, step=step, **kwargs)
        return {"status": "ok"}

    monkeypatch.setattr(server.sw_replace_body, "replace_imported_body", fake_replace)
    params = server.SolidWorksReplaceImportedBodyInput(
        step_path="C:/x/new.step", part_path="C:/x/P117.SLDPRT", parent_assembly_path="C:/x/A024.SLDASM")
    assert server.solidworks_replace_imported_body(params) == {"status": "ok"}
    assert seen == {"sw": "SW", "step": "C:/x/new.step", "part_path": "C:/x/P117.SLDPRT",
                    "backup_dir": None, "parent_path": "C:/x/A024.SLDASM"}


def test_error_payload_passes_normalizer_as_error_and_ok_does_not(tmp_path):
    from scripts.core.execution import normalize_tool_payload

    ok = Rig(tmp_path).run()
    assert normalize_tool_payload(ok)["status"] == "ok"
    bad = Rig(tmp_path / "..").run(part_path=str(tmp_path / "nope.SLDPRT"))
    assert normalize_tool_payload(bad)["status"] == "error"
    json.dumps(ok, ensure_ascii=False)  # 返回值可序列化


def test_read_only_unlock_failure_is_reported_and_reverted(tmp_path):
    rig = Rig(tmp_path, read_only=True)
    rig.part.unlock_ok = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "save"
    assert "只读解除失败" in result["message"] and result["reverted"] is True
    assert rig.part.saved == 0 and ("save", True) not in rig.log


def test_set_writable_prefers_model_doc_then_falls_back_to_extension():
    from types import SimpleNamespace

    model_level = SimpleNamespace(SetReadOnlyState=lambda state: state is False)
    assert rb._set_writable(model_level) is True
    calls = []

    def missing(_state):
        raise AttributeError("SetReadOnlyState")

    legacy = SimpleNamespace(SetReadOnlyState=missing,
                             Extension=SimpleNamespace(SetReadOnlyState=lambda state: calls.append(state) or True))
    assert rb._set_writable(legacy) is True and calls == [False]


def test_step_document_without_path_is_closed_by_title_and_verified(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run()
    assert rig.sw.closed == ["P117_new"]
    assert result["step_document_closed"] is True and result["warnings"] == []


def test_step_document_with_path_is_closed_by_full_path(tmp_path):
    step_doc = FakeStepDoc()
    step_doc.GetPathName = lambda: str(tmp_path / "other" / "P117_new.SLDPRT")
    rig = Rig(tmp_path, step_doc=step_doc)
    result = rig.run()
    assert rig.sw.closed == [str(tmp_path / "other" / "P117_new.SLDPRT")]
    assert result["step_document_closed"] is True


def test_same_name_step_document_close_is_verified_not_assumed(tmp_path):
    # P117.step 换 P117.SLDPRT：导入文档标题与零件相同，按标题关会关到零件
    rig = Rig(tmp_path, step_doc=FakeStepDoc(title="P117"))
    result = rig.run()
    assert result["status"] == "ok"  # 零件此时已保存
    assert result["step_document_closed"] is False
    assert any("零件也被关掉" in w for w in result["warnings"])


def test_parent_failure_switches_back_to_part_before_undo(tmp_path):
    rig = Rig(tmp_path)
    rig.asm.rebuild_ok = False
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "error" and result["stage"] == "parent"
    assert result["reverted"] is True and rig.part.saved == 0
    activations = [entry[1] for entry in rig.log if entry[0] == "activate"]
    assert activations[-1] == "P117.SLDPRT" and "A024.SLDASM" in activations
    assert rig.part.calls[-1][0] == "EditUndo2"
    assert rig.asm.rebuilt == 2  # 撤回后再重建一次装配体


def test_delete_that_raises_after_deleting_is_still_reverted(tmp_path):
    rig = Rig(tmp_path)

    def delete_then_raise(model, feature, name):
        feature.selected = True
        model.EditDelete()
        raise RuntimeError("COM 异常")

    rig.ops.delete_feature = delete_then_raise
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["reverted"] is True and ("EditUndo2", 1) in rig.part.calls
    assert [f.Name for f in rig.part.features][-1] == "Imported1"
