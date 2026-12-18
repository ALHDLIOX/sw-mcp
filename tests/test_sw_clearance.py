"""最短距离测量（issue #31）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_clearance as cl  # noqa: E402
from scripts import sw_component_state as cs  # noqa: E402
import policy  # noqa: E402

IDENTITY = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]


class FakeTransform:
    def __init__(self, data):
        self.ArrayData = list(data)


class FakeBody:
    def __init__(self, name, x_m):
        self.Name = name
        self.x_m = x_m  # 假的“几何”：沿 X 轴的位置（米）


class FakeComp:
    def __init__(self, name, xyz_mm=(0.0, 0.0, 0.0), fixed=False, suppressed=False, bodies=("B1",)):
        self.Name2 = name
        self.IsSuppressed = suppressed
        self.fixed = fixed
        self.Transform2 = FakeTransform(IDENTITY + [v / 1000.0 for v in xyz_mm] + [1.0])
        self.bodies = [FakeBody(b, 0.0) for b in bodies]


class FakeAsm:
    def __init__(self, comps):
        self.comps = comps

    def GetComponents(self, top_only):
        return self.comps


def build(poses_x_mm=None):
    a = FakeComp("A-1", xyz_mm=(0, 0, 0))
    b = FakeComp("B-1", xyz_mm=(100, 0, 0))
    return a, b, FakeAsm([a, b])


def comp_ops(log=None, fail_on_apply=None):
    log = log if log is not None else []
    calls = {"n": 0}

    def apply(comp, transform):
        calls["n"] += 1
        if fail_on_apply is not None and calls["n"] == fail_on_apply:
            raise RuntimeError("boom")
        comp.Transform2 = FakeTransform(transform.ArrayData)
        log.append(("apply", list(transform.ArrayData[9:12])))

    def set_fixed(asm, comp, fixed):
        log.append(("fixed", fixed))
        comp.fixed = fixed

    return cs.ComponentOps(
        is_fixed=lambda c: c.fixed, set_fixed=set_fixed,
        make_transform=lambda sw, arr: FakeTransform(arr), apply_transform=apply,
        rebuild=lambda asm: None), log


def measure_ops(comps_by_body, methods=None):
    """测距：用组件的 X 平移（米）之差当距离，最近点取两个组件原点。"""
    owner = {}

    def get_bodies(comp):
        for b in comp.bodies:
            owner[id(b)] = comp
        return comp.bodies

    def closest(model, ea, eb):
        ca, cb = owner[id(ea)], owner[id(eb)]
        xa, xb = ca.Transform2.ArrayData[9], cb.Transform2.ArrayData[9]
        return abs(xb - xa), [xa, 0.0, 0.0], [xb, 0.0, 0.0]

    return cl.ClearanceOps(get_bodies=get_bodies, methods=methods or (("ClosestDistance", closest),))


def test_single_measure_units_and_points():
    a, b, asm = build()
    cops, _ = comp_ops()
    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], ops=measure_ops(None))
    assert out["distance_mm"] == pytest.approx(100.0)
    assert out["point_a_mm"] == [0.0, 0.0, 0.0]
    assert out["point_b_mm"] == [100.0, 0.0, 0.0]
    assert out["pair"]["component_a"] == "A-1" and out["pair"]["component_b"] == "B-1"
    assert out["unit"] == "mm"


def test_method_fallback_to_measure():
    a, b, asm = build()
    cops, _ = comp_ops()

    def bad(model, ea, eb):
        raise RuntimeError("no such method")

    def ok(model, ea, eb):
        return 0.05, None, None

    ops = measure_ops(None, methods=(("ClosestDistance", bad), ("IMeasure", ok)))
    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], ops=ops)
    assert out["method"] == "IMeasure" and out["distance_mm"] == pytest.approx(50.0)
    assert out["point_a_mm"] is None


def test_all_methods_fail_message():
    a, b, asm = build()
    cops, _ = comp_ops()

    def bad(model, ea, eb):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError, match="测距失败"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"],
                             ops=measure_ops(None, methods=(("m1", bad),)))


def test_min_over_pairs_and_body_filter():
    a = FakeComp("A-1", (0, 0, 0))
    b1 = FakeComp("B-1", (100, 0, 0), bodies=("S1", "S2"))
    b2 = FakeComp("B-2", (30, 0, 0))
    asm = FakeAsm([a, b1, b2])
    cops, _ = comp_ops()
    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1", "B-2"], ops=measure_ops(None))
    assert out["distance_mm"] == pytest.approx(30.0) and out["pair"]["component_b"] == "B-2"
    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1", "B-2"], bodies_b=["S2"], ops=measure_ops(None))
    assert out["pair"]["component_b"] == "B-1" and out["pair"]["body_b"] == "S2"
    with pytest.raises(RuntimeError, match="没有可测的实体"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], bodies_b=["nope"], ops=measure_ops(None))


def test_poses_batch_and_restore():
    a, b, asm = build()
    cops, log = comp_ops()
    poses = [{"xyz_mm": [10, 0, 0]}, {"xyz_mm": [40, 0, 0]}, {"xyz_mm": [90.0, 0, 0]}]
    before = list(a.Transform2.ArrayData)
    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1", poses=poses,
                               ops=measure_ops(None))
    assert [r["distance_mm"] for r in out["results"]] == pytest.approx([90.0, 60.0, 10.0])
    assert out["min_distance_mm"] == pytest.approx(10.0)
    assert a.Transform2.ArrayData == before
    assert out["restore"]["restored"] is True
    assert out["restore"]["max_translation_dev_mm"] <= 1e-6


def test_poses_restore_when_midway_error_and_fixed_restored():
    a, b, asm = build()
    a.fixed = True
    cops, log = comp_ops(fail_on_apply=2)  # 第 2 次 apply（第 2 个位姿）抛错
    before = list(a.Transform2.ArrayData)
    poses = [{"xyz_mm": [10, 0, 0]}, {"xyz_mm": [40, 0, 0]}, {"xyz_mm": [90, 0, 0]}]
    with pytest.raises(RuntimeError, match="第 1 个位姿失败.*已恢复"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1", poses=poses,
                             ops=measure_ops(None))
    assert a.Transform2.ArrayData == before
    assert a.fixed is True
    assert log[0] == ("fixed", False) and log[-1] == ("fixed", True)


def test_measure_error_midway_restores():
    a, b, asm = build()
    cops, _ = comp_ops()
    before = list(a.Transform2.ArrayData)
    n = {"c": 0}

    def flaky(model, ea, eb):
        n["c"] += 1
        if n["c"] == 2:
            raise RuntimeError("measure broke")
        return 0.01, None, None

    with pytest.raises(RuntimeError, match="measure broke"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1",
                             poses=[{"xyz_mm": [1, 0, 0]}, {"xyz_mm": [2, 0, 0]}],
                             ops=cl.ClearanceOps(get_bodies=lambda c: c.bodies, methods=(("f", flaky),)))
    assert a.Transform2.ArrayData == before


def test_restore_failure_is_reported():
    a, b, asm = build()
    cops, _ = comp_ops()
    real = cops.apply_transform
    state = {"n": 0}

    def apply(comp, tr):
        state["n"] += 1
        if state["n"] == 2:  # 恢复那一次不生效
            return
        real(comp, tr)

    cops.apply_transform = apply
    with pytest.raises(RuntimeError, match="恢复后回读与原变换不符"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1",
                             poses=[{"xyz_mm": [10, 0, 0]}], ops=measure_ops(None))


def test_nested_pose_component_rejected_before_touching_sw():
    sub = FakeComp("SUB-1/K-1<1>")
    b = FakeComp("B-1")
    asm = FakeAsm([sub, b])
    cops, log = comp_ops()
    with pytest.raises(RuntimeError, match="子装配体"):
        cl.measure_clearance(None, asm, cops, ["SUB-1/K-1<1>"], ["B-1"], pose_component="SUB-1/K-1<1>",
                             poses=[{"xyz_mm": [1, 0, 0]}], ops=measure_ops(None))
    assert log == []


def test_pose_component_must_be_in_group_a():
    a, b, asm = build()
    cops, log = comp_ops()
    with pytest.raises(ValueError, match="group_a"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="B-1",
                             poses=[{"xyz_mm": [1, 0, 0]}], ops=measure_ops(None))
    assert log == []


def test_pose_limit_and_bad_pose_rejected_before_touching_sw():
    a, b, asm = build()
    cops, log = comp_ops()
    with pytest.raises(ValueError, match="上限"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1",
                             poses=[{"xyz_mm": [0, 0, 0]}] * (cl.MAX_POSES + 1), ops=measure_ops(None))
    with pytest.raises(ValueError, match="位姿 1"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1",
                             poses=[{"xyz_mm": [0, 0, 0]}, {"xyz_mm": [0, 0, 0], "rot3x3": [1, 0, 0, 0, 1, 0, 0, 0, 2]}],
                             ops=measure_ops(None))
    assert log == []


def test_matrix4x4_is_transposed_to_row_convention():
    # 绕 Z 转 90°（列向量 R = [[0,-1,0],[1,0,0],[0,0,1]]），平移 (5,6,7) mm
    pose = cl.parse_pose({"matrix4x4": [[0, -1, 0, 5], [1, 0, 0, 6], [0, 0, 1, 7], [0, 0, 0, 1]]}, 0)
    assert pose["xyz_mm"] == [5, 6, 7]
    assert pose["rot3x3"] == [0, 1, 0, -1, 0, 0, 0, 0, 1]
    with pytest.raises(ValueError, match="二选一"):
        cl.parse_pose({"xyz_mm": [0, 0, 0], "matrix4x4": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]}, 0)


def test_component_not_found_lists_candidates():
    a, b, asm = build()
    cops, _ = comp_ops()
    with pytest.raises(RuntimeError, match=r"group_b.*未找到组件.*候选.*B-1"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-"], ops=measure_ops(None))


def test_suppressed_and_overlap_rejected():
    a = FakeComp("A-1", suppressed=True)
    b = FakeComp("B-1")
    asm = FakeAsm([a, b])
    cops, _ = comp_ops()
    with pytest.raises(RuntimeError, match="压缩"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], ops=measure_ops(None))
    with pytest.raises(ValueError, match="同一个组件"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["A-1"], ops=measure_ops(None))


def test_parse_closest_result():
    assert cl.parse_closest_result([0.1, 1, 2, 3, 4, 5, 6]) == (0.1, [1.0, 2.0, 3.0], [4.0, 5.0, 6.0])
    assert cl.parse_closest_result(0.2) == (0.2, None, None)
    with pytest.raises(RuntimeError):
        cl.parse_closest_result(None)


def test_policy_registered_and_poses_need_approval():
    assert policy.classify("solidworks_measure_clearance", {"params": {"group_a": ["A"]}})[0] is policy.Effect.READ
    eff, _ = policy.classify("solidworks_measure_clearance", {"params": {"poses": [{"xyz_mm": [0, 0, 0]}]}})
    assert eff is policy.Effect.WRITE
    assert "solidworks_measure_clearance" in policy.registered_names()


# ---- 审查意见修复

def test_negative_sentinel_distance_is_failure_and_falls_back():
    a, b, asm = build()
    cops, _ = comp_ops()

    def sentinel(model, ea, eb):
        return -1.0, None, None

    def ok(model, ea, eb):
        return 0.02, [0, 0, 0], [0.02, 0, 0]

    out = cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"],
                               ops=measure_ops(None, methods=(("IMeasure", sentinel), ("Other", ok))))
    assert out["method"] == "Other" and out["distance_mm"] == pytest.approx(20.0)
    with pytest.raises(RuntimeError, match="无效距离"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], ops=measure_ops(None, methods=(("IMeasure", sentinel),)))
    nan = lambda m, x, y: (float("nan"), None, None)  # noqa: E731
    with pytest.raises(RuntimeError, match="无效距离"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], ops=measure_ops(None, methods=(("n", nan),)))


def test_negative_sentinel_via_real_measure_function():
    class Measure:
        Distance = -1.0
        ArcOption = 0

        def Calculate(self, ents):
            return True

    class Ext:
        def CreateMeasure(self):
            return Measure()

    class Model:
        Extension = Ext()

    dist, _, _ = cl._closest_via_measure(Model(), object(), object())
    assert dist == -1.0  # 函数本身如实返回，由 _measure_pair 判无效
    with pytest.raises(RuntimeError, match="无效距离"):
        cl._measure_pair(Model(), object(), object(), cl.ClearanceOps(methods=(("IMeasure", cl._closest_via_measure),)))


def test_measure_sets_arc_option_minimum():
    holder = {}

    class Measure:
        Distance = 0.01
        ArcOption = 0

        def Calculate(self, ents):
            holder["arc"] = self.ArcOption
            return True

    class Ext:
        def CreateMeasure(self):
            return Measure()

    class Model:
        Extension = Ext()

    cl._closest_via_measure(Model(), object(), object())
    assert holder["arc"] == cl.SW_MEASURE_ARC_MINIMUM == 1


def test_parse_closest_result_nested_shape():
    assert cl.parse_closest_result((0.1, (1, 2, 3), (4, 5, 6))) == (0.1, [1.0, 2.0, 3.0], [4.0, 5.0, 6.0])


def test_restore_failure_message_contains_original_transform():
    a, b, asm = build()
    a.Transform2 = FakeTransform(IDENTITY + [0.012, 0.0, 0.0, 1.0])
    cops, _ = comp_ops()
    real = cops.apply_transform
    state = {"n": 0}

    def apply(comp, tr):
        state["n"] += 1
        if state["n"] == 2:
            return
        real(comp, tr)

    cops.apply_transform = apply
    with pytest.raises(RuntimeError, match=r"xyz_mm=\[12\.0, 0\.0, 0\.0\], rot3x3=\[1\.0, 0\.0, 0\.0, 0\.0, 1\.0"):
        cl.measure_clearance(None, asm, cops, ["A-1"], ["B-1"], pose_component="A-1",
                             poses=[{"xyz_mm": [10, 0, 0]}], ops=measure_ops(None))


def _fake_pywin32(monkeypatch):
    import types

    pc = types.SimpleNamespace(VT_BYREF=0x4000, VT_VARIANT=12, VT_ARRAY=0x2000, VT_DISPATCH=9)

    class VARIANT:
        def __init__(self, vt, value):
            self.varianttype, self.value = vt, value

    monkeypatch.setattr(cl, "_pywin32", lambda: (pc, VARIANT))
    return pc, VARIANT


def test_closest_distance_uses_byref_out_points(monkeypatch):
    """318 真机：ClosestDistance 的两个 out 点要传 VT_BYREF|VT_VARIANT，SW 写回装配体坐标（米）。"""
    pc, _ = _fake_pywin32(monkeypatch)
    flagged = []

    class Model:
        def _FlagAsMethod(self, name):
            flagged.append(name)

        def ClosestDistance(self, a, b, p1, p2):
            assert p1.varianttype == p2.varianttype == pc.VT_BYREF | pc.VT_VARIANT
            p1.value, p2.value = (0.01, 0.0, 0.0), (0.04, 0.0, 0.0)
            return 0.03

    dist, pa, pb = cl._closest_via_model(Model(), object(), object())
    assert flagged == ["ClosestDistance"]
    assert dist == pytest.approx(0.03) and pa == [0.01, 0.0, 0.0] and pb == [0.04, 0.0, 0.0]


def test_measure_calculate_flagged_and_gets_dispatch_array(monkeypatch):
    """318 真机：Calculate 不先标成方法会被读成 bool；实体要包成 VT_ARRAY|VT_DISPATCH。"""
    pc, _ = _fake_pywin32(monkeypatch)
    seen = {}

    class Measure:
        Distance = 0.03
        ArcOption = 0

        def _FlagAsMethod(self, name):
            seen["flag"] = name

        def Calculate(self, ents):
            seen["vt"] = ents.varianttype
            return True

    class Ext:
        def CreateMeasure(self):
            return Measure()

    class Model:
        Extension = Ext()

    dist, _, _ = cl._closest_via_measure(Model(), object(), object())
    assert dist == pytest.approx(0.03)
    assert seen == {"flag": "Calculate", "vt": pc.VT_ARRAY | pc.VT_DISPATCH}


def test_nested_subassembly_skips_suppressed_branches_and_deduplicates():
    sub = FakeComp("SUB", bodies=())
    leaf = FakeComp("SUB/N/P", (80, 0, 0))
    asm = FakeAsm([leaf, FakeComp("SUB/N"), sub, FakeComp("SUB/Q"),
                   FakeComp("SUB/S", suppressed=True), FakeComp("SUB/S/P", (100, 0, 0)),
                   FakeComp("SUB/R", (99, 0, 0), suppressed=True), FakeComp("B", (100, 0, 0))])
    ops = measure_ops(None)
    get = ops.get_bodies
    seen = []

    def record(comp):
        seen.append(comp.Name2)
        return get(comp)

    ops.get_bodies = record
    out = cl.measure_clearance(None, asm, comp_ops()[0], ["SUB", "SUB/N/P"], ["B"], ops=ops)
    assert seen == ["SUB/N/P", "SUB/Q", "B"]
    assert out["pair"]["component_a"] == "SUB/N/P"
    assert out["distance_mm"] == pytest.approx(20)


def test_suppressed_subassembly_and_leaf_overlap():
    sub = FakeComp("SUB", suppressed=True)
    asm = FakeAsm([sub, FakeComp("SUB/P")])
    args = (None, asm, comp_ops()[0], ["SUB"], ["SUB/P"])
    with pytest.raises(RuntimeError, match="SUB.*压缩"):
        cl.measure_clearance(*args, ops=measure_ops(None))
    sub.IsSuppressed = False
    with pytest.raises(ValueError, match="重合.*SUB/P"):
        cl.measure_clearance(*args, ops=measure_ops(None))


@pytest.mark.parametrize("side", ["a", "b"])
def test_pose_moves_original_subassembly(side):
    sub = FakeComp("SUB", fixed=True, bodies=())
    leaf = FakeComp("SUB/P")
    sub.GetChildren = lambda: [leaf]
    asm = FakeAsm([sub, FakeComp("B", (100, 0, 0))])
    cops, _ = comp_ops()
    apply = cops.apply_transform

    def move(comp, transform):
        assert comp is sub
        apply(comp, transform)
        leaf.Transform2 = comp.Transform2

    cops.apply_transform = move
    groups = (["SUB"], ["B"]) if side == "a" else (["B"], ["SUB"])
    out = cl.measure_clearance(None, asm, cops, *groups, pose_component="SUB",
                               poses=[{"xyz_mm": [x, 0, 0]} for x in (10, 40)], ops=measure_ops(None))
    assert [r["distance_mm"] for r in out["results"]] == pytest.approx([90, 60])
    assert sub.fixed and sub.Transform2.ArrayData[9] == 0


@pytest.mark.parametrize("suppressed", [True, False])
def test_empty_subassembly_identified_even_in_mixed_group(suppressed):
    a, b, asm = build()
    asm.comps.extend([FakeComp("SUB"), FakeComp("SUB/P", suppressed=suppressed, bodies=())])
    with pytest.raises(RuntimeError, match="SUB.*没有可测的实体"):
        cl.measure_clearance(None, asm, comp_ops()[0], ["A-1", "SUB"], ["B-1"], ops=measure_ops(None))


def test_empty_subassembly_detected_by_document_type():
    sub = FakeComp("SUB")
    sub.GetModelDoc2 = lambda: type("Doc", (), {"GetType": lambda self: 2})()
    with pytest.raises(RuntimeError, match="SUB.*没有可测的实体"):
        cl.measure_clearance(None, FakeAsm([sub, FakeComp("B")]), comp_ops()[0],
                             ["SUB"], ["B"], ops=measure_ops(None))


def test_mixed_group_body_filter_can_exclude_entire_subassembly():
    asm = FakeAsm([FakeComp("A", bodies=("shaft",)), FakeComp("SUB"), FakeComp("SUB/P"), FakeComp("B")])
    args = (None, asm, comp_ops()[0], ["A", "SUB"], ["B"])
    out = cl.measure_clearance(*args, bodies_a=["shaft"], ops=measure_ops(None))
    assert out["pair"]["component_a"] == "A"
    with pytest.raises(RuntimeError, match="A 组没有可测的实体"):
        cl.measure_clearance(*args, bodies_a=["missing"], ops=measure_ops(None))


@pytest.mark.parametrize("reverse", [False, True])
def test_equal_distance_prefers_root_order_then_full_leaf_name(reverse):
    comps = [FakeComp(name) for name in ("SUB", "SUB/N", "SUB/N/P", "SUB/N-1", "A", "B")]
    asm = FakeAsm(comps[::-1] if reverse else comps)
    out = cl.measure_clearance(None, asm, comp_ops()[0], ["SUB", "A"], ["B"], ops=measure_ops(None))
    assert out["pair"]["component_a"] == "SUB/N-1"
