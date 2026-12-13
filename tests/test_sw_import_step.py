"""把 STEP 导入当前零件或装配体（issue #44）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_import_step as imp  # noqa: E402
import policy  # noqa: E402

M3 = 1e-9  # mm³ -> m³


class FakeBody:
    """体积单位 mm³，包围盒单位 mm；COM 一侧都是米。"""

    def __init__(self, volume_mm3=1000.0, faces=6, box_mm=(0, 0, 0, 10, 10, 10)):
        self.volume_mm3, self.faces, self.box_mm = volume_mm3, faces, tuple(box_mm)

    def GetMassProperties(self, density):
        return [0, 0, 0, self.volume_mm3 * M3, 0, 0, 0, 0, 0, 0, 0, 0]

    def GetBodyBox(self):
        return [v / 1000.0 for v in self.box_mm]

    def GetFaceCount(self):
        return self.faces

    def Copy(self):
        return FakeBody(self.volume_mm3, self.faces, self.box_mm)


class FakeFeature:
    def __init__(self, name, body):
        self.Name, self.body = name, body


class FakeDoc:
    def __init__(self, title, path="", doc_type=1, bodies=()):
        self.title, self.path, self.type = title, path, doc_type
        self.bodies = list(bodies)
        self.features = []

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return self.path

    def GetType(self):
        return self.type

    def GetBodies2(self, kind, visible_only):
        return list(self.bodies)


class FakeSw:
    def __init__(self, docs=()):
        self.GetDocuments = list(docs)
        self.prefs = {691: True, 900: False, 901: 7}  # 3D Interconnect 开、按零件导入关、中性装配映射 7
        self.closed_by = []
        self.pref_log = []


class Rig:
    """把 ImportOps 的每个 COM 调用接到假对象上，并记录调用。"""

    def __init__(self, sw, step_bodies, *, temp_path="", fuse=None, resolve=None, reuse=False,
                 create_fails_at=None, create_scale=1.0, load_error=None, close_removes_all=False,
                 temp_type=1):
        self.sw, self.step_bodies = sw, step_bodies
        self.temp_path, self.reuse, self.temp_type = temp_path, reuse, temp_type
        self.create_fails_at, self.create_scale, self.load_error = create_fails_at, create_scale, load_error
        self.close_removes_all = close_removes_all
        self.saved_as, self.saved, self.activated, self.deleted, self.rebuilt = [], [], [], [], 0
        self.during_load = None
        self.temp = None
        self.removed_dirs, self.removed_files = [], []
        self.new_part_doc = None
        ids = {"swMultiCAD_Enable3DInterconnect": 691, "swImportMultBodyAsPartData": 900,
               "swImportNeutralAssemblyStructureMapping": 901}
        self.ops = imp.ImportOps(
            resolve_option=resolve or (lambda name, fb: ids.get(name, fb)),
            get_toggle=lambda sw, i: sw.prefs[i], set_toggle=self._set, get_int=lambda sw, i: sw.prefs[i],
            set_int=self._set, load_step=self._load, new_part=self._new_part, save_as=self._save_as,
            save=lambda m: self.saved.append(m) or True, close_by_path=self._close,
            activate=lambda sw, m: self.activated.append(m), copy_body=lambda b: b.Copy(),
            fuse=fuse or (lambda a, b: []), create_feature=self._create, rebuild=self._rebuild,
            delete_feature=self._delete, feature_names=lambda m: [f.Name for f in m.features],
            make_scratch_dir=lambda: "/scratch/x", remove_dir=self.removed_dirs.append,
            remove_file=self.removed_files.append,
        )

    def _set(self, sw, option_id, value):
        sw.pref_log.append((option_id, value))
        sw.prefs[option_id] = value

    def _load(self, sw, path):
        self.during_load = dict(sw.prefs)
        if self.load_error:
            raise self.load_error
        if self.reuse:
            self.temp = sw.GetDocuments[0]
            return self.temp
        self.temp = FakeDoc("P117", self.temp_path, self.temp_type, self.step_bodies)
        sw.GetDocuments.append(self.temp)
        return self.temp

    def _new_part(self, sw):
        self.new_part_doc = FakeDoc("Part1")
        sw.GetDocuments.append(self.new_part_doc)
        return self.new_part_doc

    def _save_as(self, model, path):
        model.path = path
        model.title = Path(path).stem
        self.saved_as.append(path)
        return True

    def _close(self, sw, path):
        assert path and ("/" in path or "\\" in path), "只许按完整路径关闭"
        sw.closed_by.append(path)
        if self.close_removes_all:
            sw.GetDocuments[:] = []
            return
        sw.GetDocuments[:] = [d for d in sw.GetDocuments if d.path != path]

    def _create(self, part, body):
        if self.create_fails_at is not None and len(part.features) == self.create_fails_at:
            return None
        scaled = FakeBody(body.volume_mm3 * self.create_scale, body.faces, body.box_mm)
        feature = FakeFeature(f"Imported{len(part.features) + 1}", scaled)
        part.features.append(feature)
        part.bodies.append(scaled)
        return feature

    def _rebuild(self, part):
        self.rebuilt += 1
        return True

    def _delete(self, part, feature):
        self.deleted.append(feature.Name)
        part.features.remove(feature)
        part.bodies.remove(feature.body)


def two_bodies():
    return [FakeBody(1000, 6, (0, 0, 0, 10, 10, 10)), FakeBody(500, 8, (20, 0, 0, 25, 10, 10))]


def step_file(tmp_path):
    path = tmp_path / "model.step"
    path.write_text("ISO-10303-21;")
    return str(path)


def part_with_body():
    part = FakeDoc("Part9", "", 1, [FakeBody(77, 6, (0, 0, 0, 1, 1, 1))])
    part.features = [FakeFeature("Boss1", part.bodies[0])]
    return part


def run(rig, active, step, **kw):
    return imp.import_step_into_active(rig.sw, active, step, ops=rig.ops, **kw)


# ---- 零件分支 ---------------------------------------------------------------

def test_part_import_keeps_bodies_and_compares_with_step(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["mode"] == "part"
    assert result["step"]["body_count"] == 2 and result["step"]["volume_mm3"] == 1500.0
    assert result["imported"]["body_count"] == 2 and result["imported"]["volume_mm3"] == 1500.0
    assert result["imported"]["bbox_min_mm"] == [0.0, 0.0, 0.0] and result["imported"]["bbox_max_mm"] == [25.0, 10.0, 10.0]
    assert result["imported"]["feature_names"] == ["Imported2", "Imported3"]
    assert result["readback"]["volume_diff_mm3"] == 0 and result["readback"]["body_count_match"] is True
    assert result["part_body_count"] == {"before": 1, "after": 3}
    assert rig.saved == [] and "未保存" in result["document_note"]  # 不保存当前零件
    assert [b for b in part.bodies][0].volume_mm3 == 77  # 原有实体没动


def test_unsaved_part_is_fine_and_temp_closed_by_full_path_only(tmp_path):
    part = part_with_body()  # 没有路径
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    # 临时文档先存到一次性目录拿路径，再按这条完整路径关；零件还在
    assert rig.saved_as and sw.closed_by == rig.saved_as
    assert sw.GetDocuments == [part] and rig.removed_dirs == ["/scratch/x"]


def test_same_title_step_and_part_close_leaves_the_part(tmp_path):
    part = FakeDoc("P117", r"C:\w\P117.SLDPRT", 1, [])
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), temp_path="")  # STEP 文档标题也是 P117
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    assert sw.GetDocuments == [part]  # 零件没被关


def test_close_that_also_closes_the_part_is_reported(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), close_removes_all=True)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is False
    assert any("多关" in w or "目标文档也被关掉" in w for w in result["warnings"])


def test_reused_step_document_is_not_closed(tmp_path):
    part = part_with_body()
    already = FakeDoc("model", r"C:\w\model.step", 1, two_bodies())
    sw = FakeSw([already, part])
    rig = Rig(sw, [], reuse=True)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and "temp_document_closed" not in result
    assert sw.closed_by == [] and rig.saved_as == []


def test_merge_fuses_touching_bodies(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    # 两个实体并成一个：体积 1400（重叠 100），包围盒是两者的并集
    fused = FakeBody(1400, 10, (0, 0, 0, 25, 10, 10))
    rig = Rig(sw, two_bodies(), fuse=lambda a, b: [fused])
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok"
    assert result["merge"] == {"requested": True, "pieces_before": 2, "pieces_after": 1, "volume_lost_to_overlap_mm3": 100.0}
    assert result["imported"]["body_count"] == 1 and result["imported"]["volume_mm3"] == 1400.0
    assert result["step"]["volume_mm3"] == 1500.0  # STEP 本身的数字照样返回
    assert result["part_body_count"] == {"before": 1, "after": 2}


def test_merge_keeps_disjoint_bodies_separate(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    a, b = two_bodies()
    rig = Rig(sw, [a, b], fuse=lambda x, y: [x, y])  # 不相连：结果还是两个
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok" and result["merge"]["pieces_after"] == 2
    assert result["imported"]["body_count"] == 2


def test_merge_pieces_unit():
    a, b, c = "a", "b", "c"
    assert imp.merge_pieces([a], lambda x, y: ["boom"]) == ["a"]
    assert imp.merge_pieces([a, b, c], lambda x, y: [x + y]) == ["abc"]
    assert imp.merge_pieces([a, b, c], lambda x, y: []) == ["a", "b", "c"]  # 融合失败：保持独立
    assert imp.merge_pieces([a, b, c], lambda x, y: [x, y]) == ["a", "b", "c"]


def test_create_failure_rolls_back_created_features(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), create_fails_at=2)  # 原有 1 个特征，第二个新实体建不出来
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "create_feature"
    assert result["rolled_back"] is True and rig.deleted == ["Imported2"]
    assert [f.Name for f in part.features] == ["Boss1"] and len(part.bodies) == 1
    assert result["temp_document_closed"] is True and sw.GetDocuments == [part]
    assert "没有被改动" in result["recovery"] or "已删除" in result["recovery"]


def test_readback_mismatch_removes_new_features(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), create_scale=0.5)  # 回读体积只有一半
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "verify" and "体积" in result["message"]
    assert result["rolled_back"] is True and len(part.bodies) == 1


def test_assembly_inside_step_is_refused_and_temp_closed(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), temp_type=2)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "load_step" and "装配" in result["message"]
    assert result["temp_document_closed"] is True and sw.GetDocuments == [part]
    assert rig.saved_as[0].endswith(".sldasm")  # 临时文档是装配体，另存用 .sldasm


def test_bad_inputs_touch_nothing(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    assert run(rig, part, str(tmp_path / "nope.step"))["stage"] == "resolve"
    wrong = tmp_path / "a.igs"
    wrong.write_text("x")
    assert ".step" in run(rig, part, str(wrong))["message"]
    drawing = FakeDoc("D", "", 3)
    assert "零件或装配体" in run(rig, drawing, step_file(tmp_path))["message"]
    assert "没有活动文档" in run(rig, None, step_file(tmp_path))["message"]
    assert rig.during_load is None and sw.pref_log == []  # 一次都没动系统选项


# ---- 导入选项 ---------------------------------------------------------------

def test_options_set_during_load_and_restored_after(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    original = dict(sw.prefs)
    rig = Rig(sw, two_bodies())
    result = run(rig, part, step_file(tmp_path))
    assert rig.during_load == {691: False, 900: True, 901: 2}  # 关 3D Interconnect、按零件导入、映射取 2
    assert sw.prefs == original
    restored = result["options"]["restored"]
    assert restored["3D Interconnect"] == {"original": True, "during_import": False, "now": True}
    assert result["options"]["failed"] == [] and result["warnings"] == []


def test_options_can_keep_3d_interconnect_on(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    run(rig, part, step_file(tmp_path), use_3d_interconnect=True)
    assert rig.during_load[691] is True


def test_options_restored_when_load_fails(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    original = dict(sw.prefs)
    rig = Rig(sw, two_bodies(), load_error=RuntimeError("LoadFile4 挂了"))
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "load_step"
    assert sw.prefs == original and result["options"]["failed"] == []
    assert sw.GetDocuments == [part]


def test_options_restored_when_setting_fails_halfway(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    original = dict(sw.prefs)
    rig = Rig(sw, two_bodies())
    real = rig.ops.set_toggle

    def flaky(s, option_id, value):
        if option_id == 900:
            raise RuntimeError("设置失败")
        real(s, option_id, value)

    rig.ops.set_toggle = flaky
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and sw.prefs == original and rig.during_load is None


def test_unresolved_option_is_skipped_and_reported(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), resolve=lambda name, fb: fb)  # 只剩 3D Interconnect 的已知编号
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and rig.during_load == {691: False, 900: False, 901: 7}
    assert result["options"]["unresolved"] == ["swImportMultBodyAsPartData", "swImportNeutralAssemblyStructureMapping"]
    assert any("解析不到" in w for w in result["warnings"])


def test_restore_failure_is_reported_not_hidden(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    real = rig.ops.set_toggle
    calls = {"n": 0}

    def sticky(s, option_id, value):
        calls["n"] += 1
        if option_id == 691 and calls["n"] > 2:  # 恢复那一步写不回去
            return
        real(s, option_id, value)

    rig.ops.set_toggle = sticky
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["options"]["failed"] == ["3D Interconnect"]
    assert any("没恢复" in w for w in result["warnings"])


# ---- 装配体分支 -------------------------------------------------------------

def test_assembly_saves_new_part_then_inserts_component(tmp_path):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies())
    inserted = []
    out_dir = tmp_path / "parts"
    out_dir.mkdir()
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), part_name="bracket",
                 insert=lambda path: inserted.append(path) or {"component": {"name": "bracket<1>"}})
    new_path = str(out_dir / "bracket.SLDPRT")
    assert result["status"] == "ok" and result["mode"] == "assembly" and result["part_path"] == new_path
    assert inserted == [new_path] and result["component"]["component"]["name"] == "bracket<1>"
    assert new_path in rig.saved_as and rig.saved == [rig.new_part_doc]
    assert result["imported"]["body_count"] == 2 and result["part_body_count"] == {"before": 0, "after": 2}
    assert result["temp_document_closed"] is True and rig.new_part_doc in sw.GetDocuments  # 新零件被装配体引用，保持打开
    assert asm.features == []  # 装配体本身没被这个模块改


def test_assembly_defaults_part_name_to_step_name(tmp_path):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies())
    out_dir = tmp_path / "o"
    out_dir.mkdir()
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: {})
    assert result["part_path"].endswith("model.SLDPRT")


@pytest.mark.parametrize("make_dir,existing,name,message", [
    (False, False, None, "output_dir"),
    (True, True, None, "已存在"),
    (True, False, "a/b", "合法"),
])
def test_assembly_refuses_bad_destination_before_touching_anything(tmp_path, make_dir, existing, name, message):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies())
    out_dir = tmp_path / "o"
    if make_dir:
        out_dir.mkdir()
    if existing:
        (out_dir / "model.SLDPRT").write_text("old")
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), part_name=name, insert=lambda p: {})
    assert result["status"] == "error" and result["stage"] == "resolve" and message in result["message"]
    assert rig.during_load is None and rig.saved_as == []
    if existing:
        assert (out_dir / "model.SLDPRT").read_text() == "old"  # 不覆盖


def test_assembly_failure_before_save_removes_the_new_part(tmp_path):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies(), create_scale=0.5)  # 回读对不上
    out_dir = tmp_path / "o"
    out_dir.mkdir()
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    new_path = str(out_dir / "model.SLDPRT")
    assert result["status"] == "error" and result["stage"] == "verify"
    assert result["new_part_removed"] is True and rig.removed_files == [new_path]
    assert sw.GetDocuments == [asm] and "没有被改动" in result["recovery"]


def test_assembly_insert_failure_keeps_the_saved_part(tmp_path):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies())
    out_dir = tmp_path / "o"
    out_dir.mkdir()

    def boom(path):
        raise RuntimeError("AddComponent 失败")

    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=boom)
    assert result["status"] == "error" and result["stage"] == "insert"
    assert result["new_part_path"].endswith("model.SLDPRT") and rig.removed_files == []
    assert result["temp_document_closed"] is True


# ---- 小函数 -----------------------------------------------------------------

def test_compare_metrics_flags_each_kind_of_difference():
    base = imp.aggregate_metrics([imp.read_body_metrics(FakeBody())])
    assert imp.compare_metrics(base, dict(base))["problems"] == []
    assert any("体积" in p for p in imp.compare_metrics(base, {**base, "volume_mm3": 999.0})["problems"])
    assert any("面数" in p for p in imp.compare_metrics(base, {**base, "face_count": 5})["problems"])
    assert any("实体数" in p for p in imp.compare_metrics(base, {**base, "body_count": 2})["problems"])
    moved = {**base, "bbox_max_mm": [11.0, 10.0, 10.0]}
    assert any("包围盒" in p for p in imp.compare_metrics(base, moved)["problems"])


def test_read_body_metrics_converts_units_and_rejects_bad_reads():
    metrics = imp.read_body_metrics(FakeBody(2500.0, 7, (1, 2, 3, 4, 6, 8)))
    assert metrics["volume_mm3"] == pytest.approx(2500.0) and metrics["face_count"] == 7
    assert metrics["bbox_min_mm"] == pytest.approx([1, 2, 3]) and metrics["bbox_max_mm"] == pytest.approx([4, 6, 8])
    broken = FakeBody()
    broken.GetMassProperties = lambda d: []
    with pytest.raises(imp.ImportStepError):
        imp.read_body_metrics(broken)


def test_activate_skips_untitled_part_when_title_is_ambiguous():
    twin_a, twin_b = FakeDoc("Part1"), FakeDoc("Part1")
    sw = FakeSw([twin_a, twin_b])
    called = []
    from scripts import sw_documents as docs
    original = docs.activate_by_name
    docs.activate_by_name = lambda s, name: called.append(name)
    try:
        imp._activate(sw, twin_a)  # 标题重名：不按标题切，避免切错
        assert called == []
        imp._activate(sw, FakeDoc("Only", r"C:\x\Only.SLDPRT"))  # 有路径：按路径
        assert called == [r"C:\x\Only.SLDPRT"]
        sw.GetDocuments[:] = [FakeDoc("Solo")]
        imp._activate(sw, sw.GetDocuments[0])  # 标题唯一：按标题
        assert called[-1] == "Solo"
    finally:
        docs.activate_by_name = original


# ---- 工具层 -----------------------------------------------------------------

def test_policy_registers_tool_as_write_and_document_bound():
    name = "solidworks_import_step_into_active"
    assert policy.classify(name)[0] is policy.Effect.WRITE
    assert policy.needs_active_document_identity(name) and not policy.supports_document_identity(name)


def test_tool_input_validation(tmp_path):
    import server

    step = step_file(tmp_path)
    ok = server.SolidWorksImportStepIntoActiveInput(step_path=step)
    assert ok.merge_bodies is False and ok.use_3d_interconnect is False and ok.output_dir is None
    for bad in (str(tmp_path / "missing.step"), str(tmp_path)):
        with pytest.raises(ValueError):
            server.SolidWorksImportStepIntoActiveInput(step_path=bad)
    other = tmp_path / "a.sldprt"
    other.write_text("x")
    with pytest.raises(ValueError):
        server.SolidWorksImportStepIntoActiveInput(step_path=str(other))
    with pytest.raises(ValueError):  # 带镜像的旋转导入前就拒绝
        server.SolidWorksImportStepIntoActiveInput(step_path=step, rot3x3=[1, 0, 0, 0, 1, 0, 0, 0, -1])


def test_tool_passes_options_and_inserts_with_identity_rotation(monkeypatch, tmp_path):
    import server

    step = step_file(tmp_path)
    asm = FakeDoc("Asm1", "", 2)
    seen = {}

    def fake_import(sw, model, path, **kw):
        seen.update(kw, path=path)
        return {"status": "ok", "mode": "assembly", "component": kw["insert"]("C:/x/new.SLDPRT")}

    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, *a, **k: server.normalize_tool_payload(op()))
    monkeypatch.setattr(server, "_active_model_required", lambda: ("sw", asm))
    monkeypatch.setattr(server.sw_import_step, "import_step_into_active", fake_import)
    monkeypatch.setattr(server, "_model_summary", lambda m: {"title": m.GetTitle()})
    comp = object()
    placed = {}
    monkeypatch.setattr(server, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server, "assembly_create_math_transform", None, raising=False)
    monkeypatch.setattr(server, "assembly_add_component", lambda asm_, path, x, y, z, **k: placed.update(path=path, xyz=(x, y, z)) or comp, raising=False)
    monkeypatch.setattr(server, "resolve_component", lambda c: None, raising=False)
    monkeypatch.setattr(server, "_component_summary", lambda c: {"name": "new<1>"})
    monkeypatch.setattr(server, "get_components", lambda a: [comp], raising=False)
    monkeypatch.setattr(server.sw_component_state, "ComponentOps", lambda **k: "ops")

    def fake_place(sw, a, ops, component, xyz, rot, fix_after=False):
        placed.update(rot=rot, fix=fix_after)
        return {"fixed": fix_after}

    monkeypatch.setattr(server.sw_component_state, "place_inserted_component", fake_place)
    out = server.solidworks_import_step_into_active(server.SolidWorksImportStepIntoActiveInput(
        step_path=step, merge_bodies=True, output_dir=str(tmp_path), part_name="p", x_mm=5, fix_component=True))
    assert seen["merge"] is True and seen["use_3d_interconnect"] is False
    assert seen["output_dir"] == str(tmp_path) and seen["part_name"] == "p"
    assert placed["path"] == "C:/x/new.SLDPRT" and placed["xyz"] == pytest.approx((0.005, 0, 0))
    assert placed["rot"] == [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0] and placed["fix"] is True
    assert out["status"] == "ok" and out["component"]["fixed"] is True and out["document"] == {"title": "Asm1"}
