"""把 STEP 导入当前零件或装配体（issue #44）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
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


class RetitleDoc(FakeDoc):
    """支持 SetTitle2 的临时文档（318 实测：从没保存过的文档能改标题）。"""

    def SetTitle2(self, title):
        self.title = title
        return True


class FakeSw:
    def __init__(self, docs=()):
        self.GetDocuments = list(docs)
        self.ActiveDoc = docs[0] if docs else None
        self.prefs = {691: True, 900: False, 901: 7}  # 3D Interconnect 开、按零件导入关、中性装配映射 7
        self.closed_by = []
        self.pref_log = []


class Rig:
    """把 ImportOps 的每个 COM 调用接到假对象上，并记录调用。"""

    def __init__(self, sw, step_bodies, *, temp_path="", fuse=None, resolve=None, reuse=False,
                 create_fails_at=None, create_scale=1.0, load_error=None, close_removes_all=False,
                 temp_type=1, state_path=None, at_end=True, save_as_fails=False, save_fails=False,
                 keep_active=False, partial_file=False, retitle=False):
        self.sw, self.step_bodies = sw, step_bodies
        self.temp_path, self.reuse, self.temp_type = temp_path, reuse, temp_type
        self.create_fails_at, self.create_scale, self.load_error = create_fails_at, create_scale, load_error
        self.close_removes_all = close_removes_all
        self.saved_as, self.saved, self.activated, self.deleted, self.rebuilt = [], [], [], [], 0
        self.during_load = None
        self.temp = None
        self.removed_dirs, self.removed_files = [], []
        self.new_part_doc = None
        self.save_as_fails, self.save_fails, self.keep_active = save_as_fails, save_fails, keep_active
        self.partial_file = partial_file
        self.retitle = retitle
        self.state_path = state_path or str(Path(tempfile.mkdtemp()) / "state.json")
        self.state_during_load = None
        ids = {"swMultiCAD_Enable3DInterconnect": 691, "swImportMultBodyAsPartData": 900,
               "swImportNeutralAssemblyStructureMapping": 901}
        self.ops = imp.ImportOps(
            resolve_option=resolve or (lambda name, fb: ids.get(name, fb)),
            get_toggle=lambda sw, i: sw.prefs[i], set_toggle=self._set, get_int=lambda sw, i: sw.prefs[i],
            set_int=self._set, load_step=self._load, new_part=self._new_part, save_as=self._save_as,
            save=self._save, close_by_name=self._close,
            activate=self._activate, active_doc=lambda sw: sw.ActiveDoc,
            rollback_at_end=lambda m: at_end, state_path=lambda: self.state_path,
            lock=contextlib.nullcontext,
            copy_body=lambda b: b.Copy(),
            fuse=fuse or (lambda a, b: ([], 1)), create_feature=self._create, rebuild=self._rebuild,
            delete_feature=self._delete, feature_names=lambda m: [f.Name for f in m.features],
            remove_file=self.removed_files.append,
        )

    def _activate(self, sw, model):
        self.activated.append(model)
        if not self.keep_active:
            sw.ActiveDoc = model

    def _save(self, model):
        self.saved.append(model)
        return not self.save_fails

    def _set(self, sw, option_id, value):
        sw.pref_log.append((option_id, value))
        sw.prefs[option_id] = value

    def _load(self, sw, path):
        self.during_load = dict(sw.prefs)
        if Path(self.state_path).exists():
            self.state_during_load = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        if self.load_error:
            raise self.load_error
        if self.reuse:
            self.temp = sw.GetDocuments[0]
            return self.temp
        # 318 实测：LoadFile4 读进来的 STEP 文档标题是“<STEP 文件名>.SLDPRT”
        cls = RetitleDoc if self.retitle else FakeDoc
        self.temp = cls(f"{Path(path).stem}.SLDPRT", self.temp_path, self.temp_type, self.step_bodies)
        sw.GetDocuments.append(self.temp)
        return self.temp

    def _new_part(self, sw):
        self.new_part_doc = FakeDoc("Part1")
        sw.GetDocuments.append(self.new_part_doc)
        return self.new_part_doc

    def _save_as(self, model, path):
        # 和真机一样：SolidWorks 不允许内存里同时有两个同名文档
        stem = Path(path).stem.lower()
        if any(d is not model and Path(d.title).stem.lower() == stem for d in self.sw.GetDocuments):
            return False
        if self.save_as_fails:
            if self.partial_file:
                Path(path).write_text("半截", encoding="utf-8")
            return False
        Path(path).write_text("sldprt")
        model.path = path
        model.title = Path(path).stem
        self.saved_as.append(path)
        return True

    def _close(self, sw, name):
        """和真机一样：按标题或完整路径关第一个匹配的文档；没路径的 STEP 文档按完整路径关不掉。"""
        sw.closed_by.append(name)
        if self.close_removes_all:
            sw.GetDocuments[:] = []
            return
        for doc in sw.GetDocuments:
            if name == doc.title or (doc.path and name == doc.path):
                sw.GetDocuments.remove(doc)
                break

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
    return [FakeBody(1000, 6, (0, 0, 0, 10, 10, 10)), FakeBody(500, 8, (10, 0, 0, 25, 10, 10))]


def step_file(tmp_path):
    path = tmp_path / "model.step"
    path.write_text("ISO-10303-21;")
    return str(path)


def part_with_body():
    part = FakeDoc("Part9", "", 1, [FakeBody(77, 6, (0, 0, 0, 1, 1, 1))])
    part.features = [FakeFeature("Boss1", part.bodies[0])]
    return part


def run(rig, active, step, **kw):
    rig.sw.ActiveDoc = active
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


def test_unsaved_part_is_fine_and_pathless_temp_closed_by_unique_title(tmp_path):
    part = part_with_body()  # 没有路径
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    # 318 实测：LoadFile4 的 STEP 文档没有路径、按路径关不掉；标题唯一且与目标不同名才按标题关
    assert sw.closed_by == ["model.SLDPRT"] and sw.GetDocuments == [part]
    assert rig.saved_as == []  # 不再为了拿路径把临时文档另存


def test_same_name_step_and_part_never_closed_by_title(tmp_path):
    part = FakeDoc("model", r"C:\w\model.SLDPRT", 1, [])  # 零件和 STEP 同名：临时文档标题是 model.SLDPRT
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is False
    assert "model.SLDPRT" not in sw.closed_by and sw.closed_by == [str(tmp_path / "model.step")]  # 只试 STEP 路径，关不掉
    assert part in sw.GetDocuments  # 零件没被关
    assert any("没有关掉" in w for w in result["warnings"])


def test_close_that_also_closes_the_part_is_reported(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), close_removes_all=True)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is False
    assert any("零件也被关掉" in w for w in result["warnings"])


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
    rig = Rig(sw, two_bodies(), fuse=lambda a, b: ([fused], 0))
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok"
    assert result["merge"] == {"requested": True, "pieces_before": 2, "pieces_after": 1, "fallback_reason": None,
                               "fuse_errors": 0, "volume_lost_to_overlap_mm3": 100.0}
    assert result["imported"]["body_count"] == 1 and result["imported"]["volume_mm3"] == 1400.0
    assert result["step"]["volume_mm3"] == 1500.0  # STEP 本身的数字照样返回
    assert result["part_body_count"] == {"before": 1, "after": 2}


def test_merge_keeps_disjoint_bodies_separate(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    a, b = two_bodies()
    rig = Rig(sw, [a, b], fuse=lambda x, y: ([x, y], 0))  # 不相连：结果还是两个
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok" and result["merge"]["pieces_after"] == 2
    assert result["imported"]["body_count"] == 2


def cells(*names):
    return frozenset(names)


def union_fuse(x, y):
    """假的布尔并：有共同格子才算相连，相连返回并集一个块，不相连返回两个。"""
    return ([x | y], 0) if x & y else ([x, y], 0)


def test_merge_pieces_unit():
    a, b, c = "a", "b", "c"
    copy = lambda x: x  # noqa: E731
    assert imp.merge_pieces([a], lambda x, y: (["boom"], 0), copy) == ["a"]
    assert imp.merge_pieces([a, b, c], lambda x, y: ([x + y], 0), copy) == ["abc"]
    assert imp.merge_pieces([a, b, c], lambda x, y: ([], 0), copy) == ["a", "b", "c"]  # 没结果：保持独立
    assert imp.merge_pieces([a, b, c], lambda x, y: ([x, y], 0), copy) == ["a", "b", "c"]  # 不相连：保持独立
    assert imp.merge_pieces([a, b], lambda x, y: ([x + y], 5), copy) == ["a", "b"]  # errorCode 非 0：当失败
    assert imp.merge_pieces([a, b], lambda x, y: 1 / 0, copy) == ["a", "b"]  # 抛异常：当失败


def test_merge_pieces_is_independent_of_order():
    A, B, C = cells(1), cells(2, 3), cells(3, 4)  # A 孤立，B 与 C 相连
    for order in ([A, B, C], [A, C, B], [B, A, C], [C, B, A]):
        blocks = imp.merge_pieces(order, union_fuse, lambda x: x)
        assert sorted(map(sorted, blocks)) == [[1], [2, 3, 4]]


def test_merge_pieces_chains_through_a_bridge():
    # 先来的两块不相连，后来的一块把它们连起来：要一路并成一个
    blocks = imp.merge_pieces([cells(1), cells(3), cells(1, 2, 3)], union_fuse, lambda x: x)
    assert [sorted(b) for b in blocks] == [[1, 2, 3]]


def test_merge_pieces_attempts_on_copies_and_skips_far_pairs():
    seen = []

    def fuse(x, y):
        seen.append((x, y))
        return ([x | y], 0)

    copies = []

    def copy(x):
        copies.append(x)
        return x

    imp.merge_pieces([cells(1), cells(2)], fuse, copy, may_touch=lambda a, b: False)
    assert seen == [] and copies == []  # 包围盒不相交：不做布尔
    imp.merge_pieces([cells(1), cells(2)], fuse, copy)
    assert seen and len(copies) == 2  # 布尔只在副本上做


def test_merge_check_failure_falls_back_to_unmerged(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    wrong = FakeBody(1400, 10, (0, 0, 0, 30, 10, 10))  # 合并后总包围盒比 STEP 的大
    rig = Rig(sw, two_bodies(), fuse=lambda a, b: ([wrong], 0))
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok" and result["merge"]["pieces_after"] == 2
    assert "包围盒" in result["merge"]["fallback_reason"] and result["imported"]["body_count"] == 2
    assert result["imported"]["volume_mm3"] == 1500.0


def test_merge_check_rejects_volume_outside_bounds():
    step = imp.aggregate_metrics([imp.read_body_metrics(b) for b in two_bodies()])
    ok = {**step, "volume_mm3": 1400.0}
    assert imp.check_merge(step, [1000.0, 500.0], ok) == []
    assert any("更大" in p or "还大" in p for p in imp.check_merge(step, [1000.0, 500.0], {**step, "volume_mm3": 1600.0}))
    assert any("最大的单个" in p for p in imp.check_merge(step, [1000.0, 500.0], {**step, "volume_mm3": 900.0}))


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
    rig = Rig(sw, two_bodies(), resolve=lambda name, fb: fb if name == "swMultiCAD_Enable3DInterconnect" else None)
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
    assert result["status"] == "ok" and result["options"]["failed"] == ["3D Interconnect（原值 True，现在 False）"]
    assert any("没恢复" in w and "原值 True" in w for w in result["warnings"])
    assert Path(rig.state_path).exists()  # 没恢复干净：状态文件留着，下次调用再试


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
    # 新零件已存好、内容与磁盘一致：不回滚，特征还在，也没关
    assert result["rolled_back"] is None and rig.deleted == []
    assert len(rig.new_part_doc.features) == 2 and len(rig.new_part_doc.bodies) == 2
    assert rig.new_part_doc in sw.GetDocuments and "完好" in result["recovery"] and "组件" in result["recovery"]


def assembly_rig(tmp_path, **kw):
    asm = FakeDoc("Asm1", "", 2)
    sw = FakeSw([asm])
    rig = Rig(sw, two_bodies(), **kw)
    out_dir = tmp_path / "o"
    out_dir.mkdir()
    return asm, sw, rig, out_dir


def test_assembly_save_failure_discards_the_empty_shell_file(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path, save_fails=True)
    new_path = str(out_dir / "model.SLDPRT")
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "save"
    assert result["new_part_removed"] is True and rig.removed_files == [new_path]
    assert sw.GetDocuments == [asm] and "new_part_path" not in result and "没有被改动" in result["recovery"]


def test_assembly_save_as_failure_closes_the_untitled_new_part(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path, save_as_fails=True)
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "new_part"
    assert result["new_part_removed"] is True and sw.GetDocuments == [asm]
    assert "Part1" in sw.closed_by  # 没路径的新零件才按（唯一的）标题关
    assert rig.removed_files == []  # 没存出过文件，也就不删任何文件


def test_assembly_save_as_failure_with_ambiguous_title_says_so(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path, save_as_fails=True)
    sw.GetDocuments.append(FakeDoc("Part1", r"C:\other\Part1.SLDPRT"))  # 已有同标题文档：不敢按标题关
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["new_part_removed"] is False
    assert "Part1" in result["recovery"] and "手动关闭" in result["recovery"]
    assert "Part1" not in sw.closed_by


def test_assembly_refuses_name_of_an_already_open_document(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    sw.GetDocuments.append(FakeDoc("model", r"D:\elsewhere\MODEL.sldprt"))
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: {})
    assert result["status"] == "error" and result["stage"] == "resolve" and "part_name" in result["message"]
    assert rig.during_load is None


def test_assembly_rechecks_existing_file_right_before_save_as(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    target = out_dir / "model.SLDPRT"
    real = rig.ops.new_part

    def new_part_then_file_appears(s):
        doc = real(s)
        target.write_text("别人刚存的", encoding="utf-8")  # LoadFile4 期间文件冒出来
        return doc

    rig.ops.new_part = new_part_then_file_appears
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: {})
    assert result["status"] == "error" and result["stage"] == "new_part" and "不覆盖" in result["message"]
    assert target.read_text(encoding="utf-8") == "别人刚存的" and rig.removed_files == []  # 不是自己存的，绝不删
    assert all("step_" in p for p in rig.saved_as)  # 没往目标路径另存


def test_assembly_returns_to_assembly_before_insert_and_at_the_end(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    seen = []
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir),
                 insert=lambda p: seen.append(sw.ActiveDoc) or {"component": {}})
    assert seen == [asm] and sw.ActiveDoc is asm  # 插入时活动文档是装配体，结束时也是
    assert result["active_document"] == {"title": "Asm1", "is_target": True}


def test_assembly_insert_is_blocked_when_assembly_cannot_be_activated(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    real_new = rig.ops.new_part

    def new_part_becomes_active(s):
        doc = real_new(s)
        s.ActiveDoc = doc
        return doc

    rig.ops.new_part = new_part_becomes_active
    rig.ops.activate = lambda s, m: None  # 切不回去
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "insert" and "前台" in result["message"]
    assert result["new_part_path"].endswith("model.SLDPRT") and rig.deleted == []


def test_part_branch_checks_active_document_at_the_end(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    assert run(rig, part, step_file(tmp_path))["active_document"]["is_target"] is True
    target = part_with_body()
    other = FakeDoc("Other", r"C:\x\Other.SLDPRT")
    sw2 = FakeSw([target, other])
    rig2 = Rig(sw2, two_bodies(), keep_active=True)
    sw2.ActiveDoc = other
    result = imp.import_step_into_active(sw2, target, step_file(tmp_path), ops=rig2.ops)
    assert result["status"] == "ok" and result["active_document"]["is_target"] is False
    assert any("活动文档不是目标" in w for w in result["warnings"])


def test_reused_document_that_is_the_target_is_refused(tmp_path):
    imported_part = FakeDoc("model", r"C:\w\model.SLDPRT", 1, two_bodies())  # 用户先把 STEP 打开成了零件
    sw = FakeSw([imported_part])
    rig = Rig(sw, [], reuse=True)
    result = run(rig, imported_part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "load_step" and "自己" in result["message"]
    assert imported_part.features == [] and len(imported_part.bodies) == 2


def test_rollback_bar_not_at_end_is_refused_and_unknown_is_noted(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), at_end=False)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "resolve" and "回退控制棒" in result["message"]
    assert rig.during_load is None and part.features[0].Name == "Boss1"
    rig2 = Rig(FakeSw([part]), two_bodies(), at_end=None)
    ok = run(rig2, part, step_file(tmp_path))
    assert ok["status"] == "ok" and any("回退控制棒" in w for w in ok["warnings"])


# ---- 选项状态文件和失败路径报告 -----------------------------------------------

def test_original_values_are_written_before_changing_and_removed_after(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies())
    assert run(rig, part, step_file(tmp_path))["status"] == "ok"
    saved = {i["label"]: i["original"] for i in rig.state_during_load["saved"]}
    assert saved == {"3D Interconnect": True, "按零件导入多实体": False, "中性装配结构映射": 7}
    assert not Path(rig.state_path).exists()


def test_leftover_state_from_a_killed_run_is_restored_first(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    sw.prefs.update({691: False, 900: True, 901: 2})  # 上次崩在导入中间：选项停在导入时的值
    rig = Rig(sw, two_bodies())
    Path(rig.state_path).write_text(json.dumps({"saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False},
        {"label": "按零件导入多实体", "id": 900, "kind": "toggle", "original": False, "set": True},
        {"label": "中性装配结构映射", "id": 901, "kind": "int", "original": 7, "set": 2},
    ]}), encoding="utf-8")
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok"
    assert set(result["options"]["leftover"]["restored"]) == {"3D Interconnect", "按零件导入多实体", "中性装配结构映射"}
    # 这次导入读到的“原值”已经是恢复后的用户值，结束后也是它
    assert sw.prefs == {691: True, 900: False, 901: 7} and not Path(rig.state_path).exists()
    assert any("已按状态文件恢复" in w for w in result["warnings"])


def test_leftover_restore_leaves_values_the_user_changed_since(tmp_path):
    sw = FakeSw([part_with_body()])
    sw.prefs.update({691: True, 900: True, 901: 7})
    rig = Rig(sw, two_bodies())
    Path(rig.state_path).write_text(json.dumps({"saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False},
        {"label": "中性装配结构映射", "id": 901, "kind": "int", "original": 3, "set": 2},
    ], "written_at": 1000.0}), encoding="utf-8")
    rig.ops.now = lambda: 1060.0
    report = imp.recover_leftover_options(sw, rig.ops)
    assert report == {"restored": [], "failed": []} and sw.prefs[901] == 7  # 用户现在的 7 不是导入时的 2：不动


def test_unreadable_state_file_is_reported_and_shelved(tmp_path):
    sw = FakeSw([part_with_body()])
    rig = Rig(sw, two_bodies())
    Path(rig.state_path).write_text("not json", encoding="utf-8")
    report = imp.recover_leftover_options(sw, rig.ops)
    assert report["stale"] and Path(report["stale_backup"]).exists() and not Path(rig.state_path).exists()


def test_stale_leftover_does_not_block_an_import_and_is_reported(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    sw.prefs.update({691: False, 900: False, 901: 7})
    rig = Rig(sw, two_bodies())
    rig.ops.now = lambda: 10 * 24 * 3600.0
    Path(rig.state_path).write_text(json.dumps({"written_at": 1.0, "saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False}]}), encoding="utf-8")
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok"
    assert any("没有自动恢复" in w and "原值 True" in w and ".stale-" in w for w in result["warnings"])


def test_early_close_failure_then_final_success_leaves_no_contradicting_warning(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    other = FakeDoc("model.SLDASM", r"C:\x\model.SLDASM", 2)  # 提前关时标题不唯一
    sw.GetDocuments.append(other)
    real_save = rig.ops.save

    def save_then_other_goes_away(model):  # 提前关失败之后、最后关之前，占标题的文档没了
        if other in sw.GetDocuments:
            sw.GetDocuments.remove(other)
        return real_save(model)

    rig.ops.save = save_then_other_goes_away
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), part_name="bracket", insert=lambda p: {})
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    assert not any("没有关掉" in w for w in result["warnings"])
    assert any("提前关闭失败，结束时已关掉" in w for w in result["warnings"])


def test_failure_path_reports_options_that_did_not_come_back(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), load_error=RuntimeError("LoadFile4 挂了"))
    real = rig.ops.set_toggle
    calls = {"n": 0}

    def sticky(s, option_id, value):
        calls["n"] += 1
        if option_id == 691 and calls["n"] > 2:
            return
        real(s, option_id, value)

    rig.ops.set_toggle = sticky
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "error" and result["stage"] == "load_step"
    assert any("3D Interconnect" in w and "原值 True" in w for w in result["warnings"])
    assert "原值 True" in result["recovery"] and Path(rig.state_path).exists()


def test_assembly_default_name_closes_temp_document_before_the_new_part_is_saved(tmp_path):
    # 默认新零件名 = STEP 文件名，与临时文档标题“<STEP 名>.SLDPRT”同名：必须在新零件另存之前关掉临时文档
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    order = []
    real_close, real_save_as = rig.ops.close_by_name, rig.ops.save_as
    rig.ops.close_by_name = lambda s_, n: order.append(("close", n)) or real_close(s_, n)
    rig.ops.save_as = lambda m, p: order.append(("save_as", Path(p).name)) or real_save_as(m, p)
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: {"component": {}})
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    assert order == [("close", "model.SLDPRT"), ("save_as", "model.SLDPRT")]
    assert result["warnings"] == [] and result["part_path"].endswith("model.SLDPRT")
    assert sw.GetDocuments == [asm, rig.new_part_doc]  # 没有留下同名的未保存临时文档


def test_assembly_stops_when_temp_document_cannot_be_closed_and_names_clash(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    sw.GetDocuments.append(FakeDoc("model.SLDASM", r"C:\x\model.SLDASM", 2))  # 标题（去扩展名）不唯一：不敢按标题关
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "close_temp" and "同名" in result["message"]
    assert rig.new_part_doc is None and rig.saved_as == []  # 新零件还没建，更没另存
    assert "没有被改动" in result["recovery"]


def test_assembly_with_other_part_name_tolerates_a_temp_document_that_cannot_be_closed(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    sw.GetDocuments.append(FakeDoc("model.SLDASM", r"C:\x\model.SLDASM", 2))
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), part_name="bracket", insert=lambda p: {})
    assert result["status"] == "ok" and result["temp_document_closed"] is False
    assert any("没有关掉" in w for w in result["warnings"])


def test_save_as_that_fails_after_writing_a_file_still_cleans_it_up(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path, save_as_fails=True, partial_file=True)
    new_path = str(out_dir / "model.SLDPRT")
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "new_part"
    assert result["new_part_removed"] is True and rig.removed_files == [new_path]  # SW 写出了半截文件：本次创建的，要清


def test_fuse_passes_plain_zero_and_unpacks_the_tuple():
    # 318 实测：传 VARIANT 会在 InvokeTypes 里 TypeError；要传 0，返回 (实体元组, errorCode)
    import types

    body = FakeBody()
    calls = []

    def ops2(op, tool, err):
        calls.append((op, err))
        return ((body,), 0)

    assert imp._fuse(types.SimpleNamespace(Operations2=ops2), body) == ([body], 0)
    assert calls == [(imp.SW_BODY_ADD, 0)]
    apart = types.SimpleNamespace(Operations2=lambda op, tool, err: ((body, body), 0))  # 不相连：2 个实体
    assert imp._fuse(apart, body) == ([body, body], 0)
    failed = types.SimpleNamespace(Operations2=lambda op, tool, err: (None, 3))
    assert imp._fuse(failed, body) == ([], 3)
    plain = types.SimpleNamespace(Operations2=lambda op, tool, err: [body, body])  # 长度 2 的实体数组不能被当成元组
    assert imp._fuse(plain, body) == ([body, body], 0)


def test_fuse_wraps_bare_dispatch_results(monkeypatch):
    import types

    class PyIDispatch:  # 动态绑定下结果里是裸 PyIDispatch
        pass

    raw = PyIDispatch()
    fake_client = types.SimpleNamespace(Dispatch=lambda o: ("wrapped", o))
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=fake_client))
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    main = types.SimpleNamespace(Operations2=lambda op, tool, err: ((raw,), 0))
    assert imp._fuse(main, raw) == ([("wrapped", raw)], 0)


def test_fuse_errors_are_reported_not_silently_ignored(tmp_path):
    part = part_with_body()
    sw = FakeSw([part])

    def broken(a, b):
        raise TypeError("int() argument must be ... not 'VARIANT'")

    rig = Rig(sw, two_bodies(), fuse=broken)
    result = run(rig, part, step_file(tmp_path), merge=True)
    assert result["status"] == "ok" and result["merge"]["pieces_after"] == 2
    assert result["merge"]["fuse_errors"] == 1
    assert any("布尔运算出错" in w and "VARIANT" in w for w in result["warnings"])


def test_same_title_temp_is_retitled_and_closed(tmp_path):
    # 318 实测（#63）：没路径的临时文档 SetTitle2 改成唯一标题后能按它关掉；与零件同名也不会关错
    part = FakeDoc("model", r"C:\w\model.SLDPRT", 1, [])
    sw = FakeSw([part])
    rig = Rig(sw, two_bodies(), retitle=True)
    result = run(rig, part, step_file(tmp_path))
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    assert sw.GetDocuments == [part] and len(sw.closed_by) == 1
    assert sw.closed_by[0].startswith("swmcp_step_")
    assert not any("没有关掉" in w for w in result["warnings"])


def test_assembly_with_same_named_component_open_closes_retitled_temp(tmp_path):
    # 装配体里已有上次导入的 model.SLDPRT，再用别的 part_name 导入同一份 STEP：临时文档标题不唯一
    asm, sw, rig, out_dir = assembly_rig(tmp_path, retitle=True)
    sw.GetDocuments.append(FakeDoc("model.SLDPRT", r"C:\w\model.SLDPRT", 1, []))
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), part_name="model_b",
                 insert=lambda p: {"name": "model_b-1"})
    assert result["status"] == "ok" and result["temp_document_closed"] is True
    assert sum(1 for d in sw.GetDocuments if d.title == "model.SLDPRT") == 1  # 留下的只有原来那个组件


def test_box_reads_are_cached_and_unreadable_box_means_maybe_touching():
    reads = []

    class Counting(FakeBody):
        def GetBodyBox(self):
            reads.append(1)
            return super().GetBodyBox()

    a, b, c = Counting(), Counting(), Counting()
    cache = {}
    imp._boxes_touch(a, b, cache)
    imp._boxes_touch(a, c, cache)
    imp._boxes_touch(b, c, cache)
    assert len(reads) == 3  # 每个实体只读一次
    broken = FakeBody()
    broken.GetMassProperties = lambda d: []
    assert imp._boxes_touch(broken, a, {}) is True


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
    with pytest.raises(imp.sb.StepBodiesError):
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


def test_assembly_refused_at_resolve_says_the_assembly_is_untouched(tmp_path):
    asm, sw, rig, out_dir = assembly_rig(tmp_path)
    (out_dir / "model.SLDPRT").write_text("old")
    result = run(rig, asm, step_file(tmp_path), output_dir=str(out_dir), insert=lambda p: pytest.fail("不该插入"))
    assert result["status"] == "error" and result["stage"] == "resolve"
    assert result["recovery"] == "装配体没有被改动。"
