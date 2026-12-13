"""原地替换导入实体（issue #32、#60）的离线测试：假 COM，不连 SolidWorks。"""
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

NO_PARENT_WARNING = ("没有给 parent_assembly_path：引用旧实体面/边的配合和尺寸会断，未检查父装配体，"
                     "替换后请检查装配体并重新配合")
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
        self.children = []
        self._next_sub = None
        self.error_code, self.is_warning = 0, False

    def GetTypeName2(self):
        return self.type_name

    def GetNextFeature(self):
        return self._next

    def GetFirstSubFeature(self):
        for first, second in zip(self.children, self.children[1:]):
            first._next_sub = second
        return self.children[0] if self.children else None

    def GetNextSubFeature(self):
        return self._next_sub

    def Select2(self, append, mark):
        self.selected = True
        return True


class FakePart:
    """零件：特征链 + 实体；支持删除、CreateFeatureFromBody3、ReloadOrReplace（回到磁盘快照）。"""

    def __init__(self, path, title="P117", features=None, bodies=None, read_only=False, save_flag=False):
        self.path, self.title = str(path), title
        self.features = features if features is not None else default_features()
        self.bodies = bodies if bodies is not None else [FakeBody()]
        self.read_only, self.save_flag = read_only, save_flag
        self.disk_state = (list(self.features), list(self.bodies))  # 磁盘上的样子，重载就回到它
        self.reload_works = True
        self.closed = False
        self.reload_rename = False  # 重载回来的导入特征名与替换前不同
        self.reload_extra_body = False  # 模拟 318 实测 3a：恢复后实体多出一个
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
        if self.closed:
            raise RuntimeError("文档已关闭，GetTitle 不可用")  # 与真机一样：读已关闭文档会抛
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
        self.features = [f for f in self.features if not getattr(f, "selected", False)]
        self.bodies = []
        return None

    def CreateFeatureFromBody3(self, body, simplify, options):
        self.calls.append(("CreateFeatureFromBody3", simplify, options))
        if not self.create_returns_feature:
            return None
        feature = FakeFeature("Imported1", "BaseBody")
        self.features = self.features + [feature]
        self.bodies = [FakeBody(body.volume_m3 * self.create_volume_factor, body.faces, body.box)]
        return feature

    def ForceRebuild3(self, top_only):
        return self.rebuild_ok

    def ReloadOrReplace(self, read_only, new_name, discard_changes):
        """IModelDoc2.ReloadOrReplace：丢弃内存修改，从磁盘重新载入（回到快照）。"""
        self.calls.append(("ReloadOrReplace", read_only, new_name, discard_changes))
        if not self.reload_works:
            raise RuntimeError("重载失败")
        features, bodies = self.disk_state
        for feature in features:
            feature.selected = False
        self.features, self.bodies = list(features), list(bodies)
        if self.reload_rename:
            self.features = self.features[:-1] + [FakeFeature("Other", "BaseBody")]
        if self.reload_extra_body:
            self.bodies = self.bodies + [FakeBody()]
        return 0


def default_features():
    return [
        FakeFeature("Front Plane", "RefPlane"), FakeFeature("Top Plane", "RefPlane"),
        FakeFeature("Right Plane", "RefPlane"), FakeFeature("Origin", "OriginProfileFeature"),
        FakeFeature("Material <not specified>", "MaterialFolder"), FakeFeature("Imported1", "BaseBody"),
    ]


class FakeStepDoc:
    def __init__(self, bodies=None, title=None, path=None):
        self.bodies = bodies if bodies is not None else [FakeBody()]
        self.title = title  # None：Rig 按 318 实测填成“<STEP 文件名>.SLDPRT”
        self.path = path  # None：Rig 填成 STEP 文件路径；""：模拟没有路径的导入文档

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return self.path or ""

    def GetBodies2(self, body_type, hidden):
        return list(self.bodies)


class FakeComponent:
    def __init__(self, path, doc=None):
        self.path, self.doc = path, doc

    def GetPathName(self):
        return self.path

    def GetModelDoc2(self):
        return self.doc


class FakeAssembly:
    def __init__(self, path, component_paths, mates=None, sub_assemblies=None):
        self.path, self.component_paths = str(path), component_paths
        self.rebuilt = 0
        self.rebuild_ok = True
        self.rebuild_ok_before_replace = None  # 不为 None 时，零件替换前的重建返回它
        self.features = [FakeFeature("MateGroup1", "MateGroup")]
        self.features[0].children = list(mates or [])
        self.sub_assemblies = sub_assemblies or []  # [(路径, FakeAssembly 或 None)]
        self.errors_after_rebuild = {}  # 配合名 -> (错误码, 是否警告)：零件被替换后的重建才出现
        self.part_replaced = lambda: True  # Rig 里接成“零件已调过 CreateFeatureFromBody3”

    def GetType(self):
        return 2

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return Path(self.path).name

    def FirstFeature(self):
        for first, second in zip(self.features, self.features[1:]):
            first._next = second
        return self.features[0] if self.features else None

    def GetComponents(self, top_only):
        parts = [FakeComponent(p) for p in self.component_paths]
        return parts + [FakeComponent(path, doc) for path, doc in self.sub_assemblies]

    def ForceRebuild3(self, top_only):
        self.rebuilt += 1
        if self.rebuild_ok_before_replace is not None and not self.part_replaced():
            return self.rebuild_ok_before_replace
        for doc in ([self] + [d for _, d in self.sub_assemblies if d is not None]) if self.part_replaced() else []:
            for group in doc.features:
                for mate in group.children:
                    if mate.Name in self.errors_after_rebuild:
                        mate.error_code, mate.is_warning = self.errors_after_rebuild[mate.Name]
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
                doc.closed = True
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
        if self.step_doc.path is None:
            self.step_doc.path = str(self.step_file)
        if self.step_doc.title is None:
            self.step_doc.title = f"{self.step_file.stem}.SLDPRT"
        self.asm = FakeAssembly(tmp_path / "A024.SLDASM", [str(self.part_file)])
        self.sw = FakeSW([self.part, self.asm])
        self.asm.part_replaced = lambda: any(
            isinstance(c, tuple) and c[0] == "CreateFeatureFromBody3" for c in self.part.calls)
        self.preopen_step = preopen_step
        if preopen_step:
            self.sw.docs.append(self.step_doc)
        self.log = []
        self.save_ok = True
        self.interference_calls = []
        self.health = lambda f: {"error_code": f.error_code, "is_warning": f.is_warning, "health_status": "x"}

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
            load_step=load_step, activate=activate, save=save, interference=interference,
            read_mates=lambda asm: rb.read_mates(asm, health=lambda f: self.health(f)))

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
    assert result["step_document_closed"] is True and rig.sw.closed == [str(rig.step_file)]
    assert result["parent"] is None


def test_step_import_feature_type_mbimport_is_accepted(tmp_path):
    # 318 实测：SW 2024 打开 STEP 另存的零件，导入特征名 "xxx.step<1>"、类型 MBimport
    features = default_features()[:5] + [FakeFeature("p58_v1.step<1>", "MBimport")]
    result = Rig(tmp_path, features=features).run()
    assert result["status"] == "ok"
    assert result["replaced_feature"] == "p58_v1.step<1>"


def test_delete_without_effect_errors_without_reload(tmp_path):
    # EditDelete 没有返回值；删没删看特征树。没删掉就没有要恢复的改动，不重载
    rig = Rig(tmp_path)
    rig.part.delete_works = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["part_modified_in_memory"] is False and result["reverted"] is None
    assert not any(isinstance(c, tuple) and c[0] == "ReloadOrReplace" for c in rig.part.calls)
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


def test_volume_mismatch_errors_reloads_and_does_not_save(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 1.001
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "verify"
    assert "体积" in result["message"]
    assert result["reverted"] is True and result["part_modified_in_memory"] is False
    assert ("ReloadOrReplace", False, str(rig.part_file), True) in rig.part.calls  # 丢弃修改、从磁盘重载
    assert not any(isinstance(c, tuple) and c[0] == "EditUndo2" for c in rig.part.calls)  # 不再靠撤销栈
    assert rig.part.saved == 0
    assert Path(result["backup_path"]).read_bytes() == b"part-bytes"
    assert [f.Name for f in rig.part.features][-1] == "Imported1"  # 重载后原导入特征回来了
    assert rig.sw.closed == [str(rig.step_file)]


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


def test_reload_failure_is_reported_not_hidden(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 2.0
    rig.part.reload_works = False
    result = rig.run()
    assert result["status"] == "error"
    assert result["reverted"] is False and result["part_modified_in_memory"] is True
    assert "关闭" in result["recovery"] and result["backup_path"] in result["recovery"]
    assert rig.part.saved == 0


def test_recovery_with_extra_body_is_not_reported_as_reverted(tmp_path):
    # 318 实测 3a：EditUndo2 之后特征树回到原样但实体有 2 个。恢复后回读实体数，对不上就如实报 False
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 2.0
    rig.part.reload_extra_body = True
    result = rig.run()
    assert result["reverted"] is False and result["part_modified_in_memory"] is True
    assert "没恢复" in result["recovery"]


def test_recovery_checks_feature_name_not_just_count(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_volume_factor = 2.0
    rig.part.reload_rename = True  # 重载回来的导入特征名与替换前不同
    result = rig.run()
    assert result["reverted"] is False


def test_create_feature_none_reloads_after_the_delete(tmp_path):
    rig = Rig(tmp_path)
    rig.part.create_returns_feature = False
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["reverted"] is True
    assert any(isinstance(c, tuple) and c[0] == "ReloadOrReplace" for c in rig.part.calls)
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
    assert rig.interference_calls == [rig.asm] and rig.asm.rebuilt == 2  # 读基线前一次、替换后一次
    assert result["parent"]["mates"]["status"] == "ok" and result["parent"]["mates"]["newly_broken_count"] == 0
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
    assert rig.sw.closed == [str(rig.step_file)]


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
                    "backup_dir": None, "parent_path": "C:/x/A024.SLDASM", "revert_if_mates_break": False}
    seen.clear()
    server.solidworks_replace_imported_body(server.SolidWorksReplaceImportedBodyInput(
        step_path="C:/x/new.step", parent_assembly_path="C:/x/A024.SLDASM", revert_if_mates_break=True))
    assert seen["revert_if_mates_break"] is True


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


def test_step_document_without_path_is_closed_by_unique_title(tmp_path):
    # 318 实测：LoadFile4 读进来的 STEP 文档没有路径，CloseDoc(STEP 路径) 关不掉，CloseDoc(标题) 能关
    rig = Rig(tmp_path, step_doc=FakeStepDoc(path=""))
    result = rig.run()
    assert rig.sw.closed == ["P117_new.SLDPRT"]
    assert result["step_document_closed"] is True and result["warnings"] == [NO_PARENT_WARNING]
    assert any(d is rig.part for d in rig.sw.docs)
    assert not any(d is rig.step_doc for d in rig.sw.docs)


@pytest.mark.parametrize("title", ["P117.SLDPRT", "P117", "p117.SLDPRT", "P117.sldprt"])
def test_pathless_step_document_named_like_the_part_is_never_closed_by_title(tmp_path, title):
    # 同名（P117.step 换 P117.SLDPRT）：按标题关会关到零件，只试 STEP 路径，关不掉如实报
    rig = Rig(tmp_path, step_doc=FakeStepDoc(title=title, path=""))
    result = rig.run()
    assert result["status"] == "ok"
    assert rig.sw.closed == [str(rig.step_file)]
    assert result["step_document_closed"] is False
    assert any("没有关掉" in w for w in result["warnings"])
    assert any(d is rig.part for d in rig.sw.docs)  # 零件还开着


def test_pathless_step_document_with_non_unique_title_is_not_closed_by_title(tmp_path):
    rig = Rig(tmp_path, step_doc=FakeStepDoc(path=""))
    other = FakeStepDoc(title="P117_new.SLDASM", path=str(tmp_path / "x" / "P117_new.SLDASM"))
    rig.sw.docs.append(other)
    result = rig.run()
    assert rig.sw.closed == [str(rig.step_file)]
    assert result["step_document_closed"] is False
    assert any(d is other for d in rig.sw.docs)


def test_step_document_with_path_is_closed_by_its_own_full_path(tmp_path):
    step_doc = FakeStepDoc(path=str(tmp_path / "other" / "P117_new.SLDPRT"))
    rig = Rig(tmp_path, step_doc=step_doc)
    result = rig.run()
    assert rig.sw.closed == [str(tmp_path / "other" / "P117_new.SLDPRT")]
    assert result["step_document_closed"] is True and result["warnings"] == [NO_PARENT_WARNING]


def test_same_name_step_document_never_closes_the_part(tmp_path):
    # 318 实测 3b：P117.step 换 P117.SLDPRT，导入文档标题也是 P117；按标题关会关掉零件
    rig = Rig(tmp_path, step_doc=FakeStepDoc(title="P117.SLDPRT"))  # P117.step 读进来的标题就是 P117.SLDPRT
    rig.step_file = tmp_path / "P117.step"
    rig.step_file.write_text("ISO-10303-21;")
    rig.step_doc.path = str(rig.step_file)
    result = rig.run()
    assert result["status"] == "ok"
    assert "P117" not in rig.sw.closed  # 绝不按标题
    assert rig.sw.closed == [str(rig.step_file)]
    assert result["step_document_closed"] is True and result["warnings"] == [NO_PARENT_WARNING]
    assert any(d is rig.part for d in rig.sw.docs)  # 目标零件仍打开
    assert not any(d is rig.step_doc for d in rig.sw.docs)


def test_same_name_failure_path_closes_step_by_path_and_keeps_part(tmp_path):
    rig = Rig(tmp_path, step_doc=FakeStepDoc(title="P117.SLDPRT", bodies=[FakeBody(), FakeBody()]))
    result = rig.run()
    assert result["stage"] == "load_step"
    assert rig.sw.closed == [str(rig.step_file)] and any(d is rig.part for d in rig.sw.docs)


def test_close_step_reports_when_target_part_got_closed(tmp_path):
    rig = Rig(tmp_path)
    def wrong_close(sw, model, step_path, part_file):  # 假设某实现关错了，关掉的是零件
        sw.docs.remove(rig.part)
        rig.part.closed = True

    rig.ops.close_doc = wrong_close
    result = rig.run()
    # 这是真机 3b 的路径：零件已存盘，关错后读零件标题会抛，但结果仍是成功，不能让人“从备份恢复”
    assert result["status"] == "ok" and rig.part.saved == 1
    assert result["part"]["title"] == "P117"
    assert result["step_document_closed"] is False
    assert any("零件也被关掉" in w for w in result["warnings"])
    assert not any(isinstance(c, tuple) and c[0] == "ReloadOrReplace" for c in rig.part.calls)


def test_parent_failure_switches_back_to_part_before_reload(tmp_path):
    rig = Rig(tmp_path)
    rig.asm.rebuild_ok = False
    rig.asm.rebuild_ok_before_replace = True  # 替换前能重建、替换后不能，又没有断开的配合能解释
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "error" and result["stage"] == "parent"
    assert result["reverted"] is True and rig.part.saved == 0
    assert result["mates"]["status"] == "ok"
    assert "未保存修改" in result["recovery"]
    activations = [entry[1] for entry in rig.log if entry[0] == "activate"]
    assert activations[-1] == "P117.SLDPRT" and "A024.SLDASM" in activations
    assert rig.part.calls[-1][0] == "ReloadOrReplace"
    assert rig.asm.rebuilt == 3  # 基线前一次、替换后一次、恢复后一次


def test_delete_that_raises_after_deleting_is_still_reverted(tmp_path):
    rig = Rig(tmp_path)

    def delete_then_raise(model, feature, name):
        feature.selected = True
        model.EditDelete()
        raise RuntimeError("COM 异常")

    rig.ops.delete_feature = delete_then_raise
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "replace"
    assert result["reverted"] is True
    assert any(isinstance(c, tuple) and c[0] == "ReloadOrReplace" for c in rig.part.calls)
    assert [f.Name for f in rig.part.features][-1] == "Imported1"


# ---- 配合前后对比（issue #60）-------------------------------------------------

def make_mates():
    concentric = FakeFeature("Concentric1", "MateConcentric")
    coincident = FakeFeature("Coincident1", "MateCoincident")
    reference = FakeFeature("MateReference1", "MateReference")  # 不是配合，不读
    reference.error_code = 99
    return [concentric, coincident, reference]


def rig_with_mates(tmp_path, **kwargs):
    rig = Rig(tmp_path, **kwargs)
    rig.asm.features[0].children = make_mates()
    return rig


def test_broken_mate_is_reported_but_replacement_still_saved(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.errors_after_rebuild = {"Concentric1": (51, False)}
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and rig.part.saved == 1  # 配合断了不算失败，照常保存
    mates = result["parent"]["mates"]
    assert mates["status"] == "ok" and mates["before_count"] == 2 and mates["after_count"] == 2
    assert mates["newly_broken_count"] == 1
    assert mates["newly_broken"] == [{
        "scope": str(rig.asm.path), "name": "Concentric1", "type": "MateConcentric",
        "error_code": 51, "is_warning": False, "error_code_before": 0}]
    assert any("1 个配合断开" in w and "重新配合" in w for w in result["warnings"])


def test_mate_check_reads_baseline_before_modifying_anything(tmp_path):
    rig = rig_with_mates(tmp_path)
    order = []
    inner = rig.ops.read_mates
    rig.ops.read_mates = lambda asm: order.append(("read", len(rig.part.calls))) or inner(asm)
    rig.run(parent_path=str(rig.asm.path))
    assert order[0] == ("read", 0)  # 第一次读时零件还没被动过
    assert len(order) == 2 and order[1][1] > 0


def test_no_broken_mates_leaves_no_warning(tmp_path):
    rig = rig_with_mates(tmp_path)
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and result["warnings"] == []
    assert result["parent"]["mates"]["newly_broken"] == []


def test_revert_if_mates_break_reloads_part_and_does_not_save(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.errors_after_rebuild = {"Concentric1": (51, False), "Coincident1": (51, False)}
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "mates"
    assert result["reverted"] is True and result["part_modified_in_memory"] is False
    assert rig.part.saved == 0 and result["disk_file_modified"] is False
    assert {m["name"] for m in result["mates"]["newly_broken"]} == {"Concentric1", "Coincident1"}
    assert result["mates"]["newly_broken"][0]["error_code"] == 51
    assert rig.part.calls[-1][0] == "ReloadOrReplace" and rig.asm.rebuilt == 3
    assert [f.Name for f in rig.part.features][-1] == "Imported1"


def test_revert_flag_without_broken_mates_saves_normally(tmp_path):
    rig = rig_with_mates(tmp_path)
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "ok" and rig.part.saved == 1


def test_revert_flag_requires_parent_and_touches_nothing(tmp_path):
    rig = Rig(tmp_path)
    result = rig.run(revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "resolve"
    assert "parent_assembly_path" in result["message"]
    assert result["backup_path"] is None and rig.part.calls == []


def test_already_broken_mate_is_not_counted_as_new(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.features[0].children[0].error_code = 51
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "ok"
    mates = result["parent"]["mates"]
    assert mates["newly_broken_count"] == 0 and mates["already_abnormal_count"] == 1


def test_warning_level_mate_issue_is_listed_separately_and_does_not_revert(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.errors_after_rebuild = {"Coincident1": (7, True)}
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "ok"
    mates = result["parent"]["mates"]
    assert mates["newly_broken_count"] == 0 and mates["newly_warning_count"] == 1
    assert mates["newly_warning"][0]["name"] == "Coincident1"


def test_sub_assembly_mates_are_included_and_unloaded_ones_flagged(tmp_path):
    rig = Rig(tmp_path)
    sub_path = str(tmp_path / "SUB.SLDASM")
    sub = FakeAssembly(sub_path, [], mates=[FakeFeature("SubMate1", "MateCoincident")])
    rig.asm.sub_assemblies = [(sub_path, sub), (str(tmp_path / "LAZY.SLDASM"), None)]
    rig.asm.errors_after_rebuild = {"SubMate1": (51, False)}
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok"
    mates = result["parent"]["mates"]
    assert mates["before_count"] == 1 and mates["newly_broken_count"] == 1
    assert mates["newly_broken"][0]["scope"] == sub_path  # 标明是哪个子装配体里的配合
    assert any("LAZY.SLDASM" in item and "没有加载" in item for item in mates["unreadable"])


def test_unreadable_mate_is_marked_not_guessed(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.health = lambda f: ({"error_code": None, "health_error": "COM 出错"} if f.Name == "Coincident1"
                            else {"error_code": f.error_code, "is_warning": f.is_warning})
    result = rig.run(parent_path=str(rig.asm.path))
    mates = result["parent"]["mates"]
    assert result["status"] == "ok" and mates["before_count"] == 1 and mates["newly_broken_count"] == 0
    assert any("Coincident1" in item and "COM 出错" in item for item in mates["unreadable"])


def test_baseline_unreadable_still_replaces_but_says_so(tmp_path):
    rig = rig_with_mates(tmp_path)
    inner = rig.ops.read_mates
    calls = []

    def flaky(asm):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("读不到")
        return inner(asm)

    rig.ops.read_mates = flaky
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and rig.part.saved == 1
    assert result["parent"]["mates"]["status"] == "unavailable"
    assert any("没能比较配合" in w for w in result["warnings"])


def test_baseline_unreadable_with_revert_flag_refuses_before_touching(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.ops.read_mates = lambda asm: (_ for _ in ()).throw(RuntimeError("读不到"))
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "mates"
    assert result["backup_path"] is None and rig.part.calls == [] and result["part_modified_in_memory"] is False


def test_after_unreadable_with_revert_flag_reverts(tmp_path):
    rig = rig_with_mates(tmp_path)
    inner = rig.ops.read_mates
    calls = []

    def flaky(asm):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("读不到")
        return inner(asm)

    rig.ops.read_mates = flaky
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "mates"
    assert result["reverted"] is True and rig.part.saved == 0


def test_rebuild_failure_with_broken_mates_is_reported_not_fatal(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.rebuild_ok = False
    rig.asm.errors_after_rebuild = {"Concentric1": (51, False)}
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and result["parent"]["rebuild_ok"] is False
    assert any("重建返回失败" in w for w in result["warnings"])
    assert result["parent"]["mates"]["newly_broken_count"] == 1


def test_rebuild_failure_with_already_broken_mates_still_saves(tmp_path):
    # 318 实测：第一次替换后配合都是 51、装配体重建本来就失败；再替换一次应照常保存，不算新断
    rig = rig_with_mates(tmp_path)
    for mate in rig.asm.features[0].children:
        mate.error_code = 51
    rig.asm.rebuild_ok = False
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and rig.part.saved == 1
    mates = result["parent"]["mates"]
    assert mates["newly_broken_count"] == 0 and mates["already_abnormal_count"] == 2
    assert result["mates_newly_broken"] == 0
    assert any("替换前就有问题 2 个" in w for w in result["warnings"])


def test_rebuild_failure_when_baseline_rebuild_also_failed_is_a_warning(tmp_path):
    rig = Rig(tmp_path)
    rig.asm.rebuild_ok = False  # 替换前后都失败，又没有配合：不是替换造成的
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and rig.part.saved == 1
    assert any("替换前重建就已失败" in w for w in result["warnings"])


def test_compare_mates_changed_code_and_missing():
    row = lambda name, code, warning=False: {  # noqa: E731
        "scope": "A", "name": name, "type": "MateCoincident", "error_code": code, "is_warning": warning}
    before = {"mates": [row("a", 0), row("b", 3), row("c", 0)], "unreadable": ["x"]}
    after = {"mates": [row("a", 51), row("b", 9), row("d", 51)], "unreadable": ["x", "y"]}
    report = rb.compare_mates(before, after)
    assert [(m["name"], m["error_code_before"]) for m in report["newly_broken"]] == [("a", 0), ("b", 3), ("d", None)]
    assert report["missing_after"] == ["A 的配合 c"] and report["unreadable"] == ["x", "y"]


def test_default_close_and_reload_signatures_use_full_path_and_reload_api():
    from types import SimpleNamespace

    closed = []
    part = SimpleNamespace(GetPathName=lambda: "C:/y/a.SLDPRT", GetTitle=lambda: "a.SLDPRT")
    pathless = SimpleNamespace(GetPathName=lambda: "", GetTitle=lambda: "a")
    sw = SimpleNamespace(CloseDoc=lambda name: closed.append(name), GetDocuments=lambda: [part, pathless])
    rb._close_doc(sw, SimpleNamespace(GetPathName=lambda: "C:/x/a.step", GetTitle=lambda: "a"), "C:/y/b.step",
                  "C:/y/a.SLDPRT")
    rb._close_doc(sw, pathless, "C:/y/a.step", "C:/y/a.SLDPRT")  # 与零件同名：不按标题
    assert closed == ["C:/x/a.step", "C:/y/a.step"]
    seen = []
    rb._reload(None, SimpleNamespace(ReloadOrReplace=lambda *a: seen.append(a) or 0), "C:/x/p.SLDPRT")
    assert seen == [(False, "C:/x/p.SLDPRT", True)]


# ---- 复审意见（第 2 轮）------------------------------------------------------

def test_failure_after_successful_save_never_reloads_or_says_restore_from_backup(tmp_path):
    # P2-1：保存成功后收尾出异常，仍是成功，不重载、不建议从备份恢复
    rig2 = Rig(tmp_path)
    state = {"stage": "save", "backup": "B", "modified": True, "saved": True,
             "ok_result": {"status": "ok", "warnings": ["w0"], "step_document_closed": None}}
    result = rb._failure(rig2.sw, RuntimeError("收尾炸了"), state, rig2.part, rig2.ops, None,
                         str(rig2.part_file), str(rig2.step_file), before={}, old_name="Imported1", parent=None)
    assert result["status"] == "ok"
    assert "不要从备份恢复" in result["warnings"][0] and "收尾炸了" in result["warnings"][0]
    assert result["warnings"][1] == "w0"
    assert rig2.part.calls == []  # 没有重载


def test_post_save_exception_inside_close_is_a_warning_not_a_failure(tmp_path):
    rig = Rig(tmp_path)

    def boom(sw, model, step_path, part_file):
        raise RuntimeError("CloseDoc 抛了")

    rig.ops.close_doc = boom
    result = rig.run()
    assert result["status"] == "ok" and rig.part.saved == 1
    assert result["step_document_closed"] is False
    assert any("CloseDoc 抛了" in w for w in result["warnings"])
    assert not any(isinstance(c, tuple) and c[0] == "ReloadOrReplace" for c in rig.part.calls)


def test_part_title_read_before_step_close(tmp_path):
    rig = Rig(tmp_path)
    order = []
    original_title = rig.part.GetTitle
    rig.part.GetTitle = lambda: order.append("title") or original_title()
    inner = rig.ops.close_doc
    rig.ops.close_doc = lambda sw, model, path, part: order.append("close") or inner(sw, model, path, part)
    rig.run()
    assert order.index("title") < order.index("close")


def test_no_parent_adds_fixed_mate_warning_and_no_count(tmp_path):
    result = Rig(tmp_path).run()
    assert result["status"] == "ok" and result["warnings"] == [NO_PARENT_WARNING]
    assert "mates_newly_broken" not in result


def test_parent_given_puts_broken_count_at_top_level(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.asm.errors_after_rebuild = {"Concentric1": (51, False), "Coincident1": (51, False)}
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["mates_newly_broken"] == 2
    assert NO_PARENT_WARNING not in result["warnings"]
    (tmp_path / "x").mkdir()
    clean = rig_with_mates(tmp_path / "x")
    assert clean.run(parent_path=str(clean.asm.path))["mates_newly_broken"] == 0


def test_top_level_count_is_none_when_mates_cannot_be_compared(tmp_path):
    rig = rig_with_mates(tmp_path)
    rig.ops.read_mates = lambda asm: (_ for _ in ()).throw(RuntimeError("读不到"))
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok" and result["mates_newly_broken"] is None


def test_revert_flag_reverts_when_a_mate_disappears(tmp_path):
    rig = rig_with_mates(tmp_path)
    original = rig.asm.ForceRebuild3

    def rebuild_and_drop(top_only):
        out = original(top_only)
        if rig.asm.part_replaced():
            rig.asm.features[0].children = [m for m in rig.asm.features[0].children if m.Name != "Coincident1"]
        return out

    rig.asm.ForceRebuild3 = rebuild_and_drop
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "mates" and result["reverted"] is True
    assert "无法确认" in result["message"] and "Coincident1" in result["message"]
    assert rig.part.saved == 0
    # 不开参数时只在 warnings 里提示，照常保存
    (tmp_path / "p").mkdir()
    plain = rig_with_mates(tmp_path / "p")
    original2 = plain.asm.ForceRebuild3

    def drop2(top_only):
        out = original2(top_only)
        if plain.asm.part_replaced():
            plain.asm.features[0].children = [m for m in plain.asm.features[0].children if m.Name != "Coincident1"]
        return out

    plain.asm.ForceRebuild3 = drop2
    ok = plain.run(parent_path=str(plain.asm.path))
    assert ok["status"] == "ok" and any("没能确认" in w and "Coincident1" in w for w in ok["warnings"])


def test_revert_flag_reverts_when_more_mates_become_unreadable(tmp_path):
    rig = rig_with_mates(tmp_path)

    def health(feature):
        if feature.Name == "Coincident1" and rig.asm.part_replaced():
            return {"error_code": None, "health_error": "替换后读不到"}
        return {"error_code": feature.error_code, "is_warning": feature.is_warning}

    rig.health = health
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "error" and result["stage"] == "mates" and result["reverted"] is True
    assert "多出 1 处读不到" in result["message"] and rig.part.saved == 0


def test_revert_flag_keeps_going_when_unreadable_count_is_unchanged(tmp_path):
    # 替换前后都读不到的子装配体（没加载）不算“多出来”，不触发恢复
    rig = rig_with_mates(tmp_path)
    rig.asm.sub_assemblies = [(str(tmp_path / "LAZY.SLDASM"), None)]
    result = rig.run(parent_path=str(rig.asm.path), revert_if_mates_break=True)
    assert result["status"] == "ok" and rig.part.saved == 1


def test_baseline_read_happens_after_a_parent_rebuild_that_is_not_saved(tmp_path):
    rig = rig_with_mates(tmp_path)
    order = []
    original = rig.asm.ForceRebuild3
    rig.asm.ForceRebuild3 = lambda top: order.append("rebuild") or original(top)
    inner = rig.ops.read_mates
    rig.ops.read_mates = lambda asm: order.append("read") or inner(asm)
    rig.run(parent_path=str(rig.asm.path))
    assert order[:2] == ["rebuild", "read"]
    assert not hasattr(rig.asm, "saved")  # 父装配体始终没被保存


def test_baseline_rebuild_failure_is_warned_not_fatal(tmp_path):
    rig = rig_with_mates(tmp_path)
    original = rig.asm.ForceRebuild3
    calls = []

    def flaky(top):
        calls.append(1)
        out = original(top)
        return False if len(calls) == 1 else out

    rig.asm.ForceRebuild3 = flaky
    result = rig.run(parent_path=str(rig.asm.path))
    assert result["status"] == "ok"
    assert any("替换前重建父装配体返回失败" in w for w in result["warnings"])
