"""参考面与按坐标在平的面上起草图（issue #43）的离线测试：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import copy
import json
import dataclasses
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def gm(obj, name, *args):
    value = getattr(obj, name)
    return value(*args) if args or callable(value) else value


@pytest.fixture(autouse=True)
def _stub_sw_connect(monkeypatch):
    """sw_ref_plane 延迟导入 sw_connect（缺 pywin32 时会去装），测试里换成桩。"""
    stub = types.ModuleType("scripts.sw_connect")
    stub.get_com_member = gm
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", stub)
    monkeypatch.setattr(sys.modules["scripts"], "sw_connect", stub, raising=False)


from scripts import sw_ref_plane as rp  # noqa: E402

Z_UP = (0.0, 0.0, 1.0)


class FakeModel:
    def __init__(self):
        self.selection_cleared = 0

    def ClearSelection2(self, _all):
        self.selection_cleared += 1


class FakeFeature:
    def __init__(self, name, geometry):
        self.Name = name
        self.geometry = geometry


TOP = ("plane", rp.PlaneGeometry((0.0, 0.0, 0.02), Z_UP))
SIDE = ("plane", rp.PlaneGeometry((0.05, 0.0, 0.0), (1.0, 0.0, 0.0)))
CYL = ("cylinder", None)
BOTTOM_OF_UPPER = ("plane", rp.PlaneGeometry((0.0, 0.0, 0.02), (0.0, 0.0, -1.0)))
# 顶面 z=20mm 上的草图：X 轴 = 模型 +Y，Y 轴 = 模型 -X，原点 (5, 0, 20) mm。M 的列 = 草图轴，t = -原点·M
TOP_FRAME = [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.005, -0.02, 1.0]


class FakeOps(rp.PlaneOps):
    """假 COM：基准面在 z=0；顶面 z=0.020、侧面 x=0.05、一个圆柱面，按点给出“点到各面的距离”。"""

    def __init__(self, base_origin=(0.0, 0.0, 0.0), base_normal=Z_UP, *, planes=None, insert_returns=True,
                 drift_m=0.0, flip_sign=False, tilt=False, rename_ok=True, select_ok=True):
        self.base = rp.PlaneGeometry(base_origin, base_normal)
        self.near = {
            (0.01, 0.01, 0.02): [(0.0, TOP)],
            (0.05, 0.0, 0.01): [(0.0, SIDE)],
            (0.0, 0.01, 0.01): [(0.0, CYL), (0.0015, TOP)],
            (0.01, 0.01, 0.021): [(0.001, TOP)],
            (0.05, 0.01, 0.02): [(0.0, TOP), (0.0, SIDE)],                    # 顶面与侧面的交棱
            (0.02, 0.01, 0.02): [(0.0, CYL), (0.0, TOP)],                     # 孔口：圆柱面与顶面
            (0.03, 0.01, 0.02): [(0.0, TOP), (0.0, ("plane", TOP[1]))],       # 两块共面的面
            (0.04, 0.01, 0.02): [(0.0, TOP), (0.0, BOTTOM_OF_UPPER)],         # 两块实体贴面：法向相反
        }
        self.planes = planes or {"Front Plane": self.base}
        self.insert_returns = insert_returns
        self.drift_m, self.flip_sign, self.tilt, self.rename_ok = drift_m, flip_sign, tilt, rename_ok
        self.select_ok = select_ok
        self.selected = []
        self.inserted = []
        self.created = None

    def faces_near(self, model, point_m, margin_m=rp.NEAR_MARGIN_M):
        return list(self.near.get(tuple(round(v, 6) for v in point_m), []))

    def select_face(self, model, face):
        self.selected.append(face)
        return self.select_ok

    def face_geometry(self, face):
        return face[1]

    def select_plane(self, model, name):
        return name if name in self.planes else None

    def plane_geometry(self, model, name):
        return self.planes[name]

    def insert_offset_plane(self, model, distance_m, flip=False):
        signed_distance_m = -distance_m if flip else distance_m
        self.inserted.append(signed_distance_m)
        if not self.insert_returns:
            return None
        n = self.base.normal_m
        shift = -signed_distance_m if self.flip_sign else signed_distance_m
        shift += self.drift_m
        origin = tuple(o + n[i] * shift for i, o in enumerate(self.base.origin_m))
        normal = (0.0, 0.0, 1.0) if not self.tilt else (0.0, 0.6, 0.8)
        self.created = FakeFeature("基准面1", rp.PlaneGeometry(origin, normal))
        return self.created

    def feature_geometry(self, feature):
        return feature.geometry

    def feature_name(self, feature):
        return feature.Name

    def rename(self, feature, name):
        if not self.rename_ok:
            raise RuntimeError("rename failed")
        feature.Name = name

    frame_data = TOP_FRAME

    def sketch_transform_data(self, sketch):
        return list(self.frame_data)

    def feature_cylinders(self, feature):
        return list(getattr(feature, "cylinders", []))


# ---- 建参考面 ----

def test_offset_forward_from_standard_plane():
    ops = FakeOps()
    result = rp.create_offset_ref_plane(FakeModel(), 20.0, base_plane_name="Front Plane", ops=ops)
    assert ops.inserted == [pytest.approx(0.020)]
    assert result["plane_name"] == "基准面1"
    assert result["measured_offset_mm"] == pytest.approx(20.0)
    assert result["origin_mm"] == pytest.approx([0.0, 0.0, 20.0])
    assert result["normal"] == pytest.approx([0.0, 0.0, 1.0])
    assert result["reverse"] is False


def test_offset_reverse_goes_against_normal():
    ops = FakeOps()
    result = rp.create_offset_ref_plane(FakeModel(), 15.0, base_plane_name="Front Plane", reverse=True, ops=ops)
    assert ops.inserted == [pytest.approx(-0.015)]
    assert result["measured_offset_mm"] == pytest.approx(-15.0)
    assert result["origin_mm"][2] == pytest.approx(-15.0)
    assert result["reverse"] is True


def test_offset_from_planar_face_by_point_and_rename():
    ops = FakeOps(base_origin=(0.0, 0.0, 0.02))
    model = FakeModel()
    result = rp.create_offset_ref_plane(model, 5.0, face_point_mm=(10.0, 10.0, 20.0), feature_name="法兰上方", ops=ops)
    assert result["plane_name"] == "法兰上方"
    assert result["measured_offset_mm"] == pytest.approx(5.0)
    assert result["origin_mm"][2] == pytest.approx(25.0)
    assert result["base_geometry"]["origin_mm"] == pytest.approx([0.0, 0.0, 20.0])
    assert model.selection_cleared >= 1


def test_rename_failure_keeps_default_name():
    ops = FakeOps(rename_ok=False)
    result = rp.create_offset_ref_plane(FakeModel(), 5.0, base_plane_name="Front Plane", feature_name="x", ops=ops)
    assert result["plane_name"] == "基准面1"
    # 改名失败要提示：调用方拿自己给的名字当 plane_name 会画到别的面上
    assert any("基准面1" in w and "x" in w for w in result["warnings"])
    assert "warnings" not in rp.create_offset_ref_plane(
        FakeModel(), 5.0, base_plane_name="Front Plane", feature_name="RP_a", ops=FakeOps())


def test_readback_failure_names_new_plane_for_deletion():
    ops = FakeOps()
    ops.feature_geometry = lambda feature: (_ for _ in ()).throw(RuntimeError("Transform 读不到"))
    with pytest.raises(rp.RefPlaneError, match="基准面1.*solidworks_delete_feature"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, base_plane_name="Front Plane", ops=ops)


def test_base_must_be_exactly_one():
    with pytest.raises(rp.RefPlaneError, match="二选一"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, ops=FakeOps())
    with pytest.raises(rp.RefPlaneError, match="二选一"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, base_plane_name="Front Plane", face_point_mm=(0, 0, 0), ops=FakeOps())


@pytest.mark.parametrize("offset", [0.0, -3.0, float("nan"), float("inf")])
def test_offset_must_be_positive_finite(offset):
    with pytest.raises(rp.RefPlaneError, match="offset_mm"):
        rp.create_offset_ref_plane(FakeModel(), offset, base_plane_name="Front Plane", ops=FakeOps())


def test_unknown_base_plane_errors():
    with pytest.raises(rp.RefPlaneError, match="找不到基准面: Nope"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, base_plane_name="Nope", ops=FakeOps())


def test_insert_returning_none_errors():
    ops = FakeOps(insert_returns=False)
    with pytest.raises(rp.RefPlaneError, match="未返回参考面"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, base_plane_name="Front Plane", ops=ops)


def test_readback_offset_mismatch_errors():
    with pytest.raises(rp.RefPlaneError, match="基准面1 回读偏置 20.5000 mm，期望 20.0000 mm"):
        rp.create_offset_ref_plane(FakeModel(), 20.0, base_plane_name="Front Plane", ops=FakeOps(drift_m=0.0005))


def test_readback_wrong_direction_errors():
    with pytest.raises(rp.RefPlaneError, match="回读偏置 -20.0000 mm，期望 20.0000 mm"):
        rp.create_offset_ref_plane(FakeModel(), 20.0, base_plane_name="Front Plane", ops=FakeOps(flip_sign=True))


def test_readback_not_parallel_errors():
    with pytest.raises(rp.RefPlaneError, match="不平行"):
        rp.create_offset_ref_plane(FakeModel(), 20.0, base_plane_name="Front Plane", ops=FakeOps(tilt=True))


# ---- 按坐标找面 ----

def test_face_point_not_found_errors():
    with pytest.raises(rp.RefPlaneError, match=r"坐标 \(500, 500, 500\) mm 处找不到面"):
        rp.resolve_planar_face(FakeModel(), (500, 500, 500), FakeOps())


def test_face_point_on_cylinder_errors():
    with pytest.raises(rp.RefPlaneError, match="不是平面"):
        rp.resolve_planar_face(FakeModel(), (0.0, 10.0, 10.0), FakeOps())
    with pytest.raises(rp.RefPlaneError, match="不是平面"):
        rp.create_offset_ref_plane(FakeModel(), 5.0, face_point_mm=(0.0, 10.0, 10.0), ops=FakeOps())


def test_face_point_snapped_off_the_face_errors():
    # 点离面 1 mm，被就近吸附到面上；点不在面上必须报错，不能悄悄选到别的面
    with pytest.raises(rp.RefPlaneError, match="不在面上，偏离 1.000 mm"):
        rp.resolve_planar_face(FakeModel(), (10.0, 10.0, 21.0), FakeOps())


def test_face_point_on_face_returns_outward_geometry():
    ops = FakeOps()
    face, geometry = rp.resolve_planar_face(FakeModel(), (50.0, 0.0, 10.0), ops)
    assert geometry.normal_m == (1.0, 0.0, 0.0)
    assert ops.selected == [SIDE]


def test_face_point_on_hole_rim_picks_the_plane():
    ops = FakeOps()
    face, geometry = rp.resolve_planar_face(FakeModel(), (20.0, 10.0, 20.0), ops)
    assert face is TOP and ops.selected == [TOP]


def test_face_point_on_coplanar_faces_is_fine():
    face, geometry = rp.resolve_planar_face(FakeModel(), (30.0, 10.0, 20.0), FakeOps())
    assert face is TOP


def test_face_point_where_two_bodies_touch_errors():
    # 同一平面、法向相反的两个面：外法向随枚举顺序变，不能静默取一个
    with pytest.raises(rp.RefPlaneError, match="交界"):
        rp.resolve_planar_face(FakeModel(), (40.0, 10.0, 20.0), FakeOps())


def test_face_point_on_edge_between_planes_errors():
    ops = FakeOps()
    with pytest.raises(rp.RefPlaneError, match="交界"):
        rp.resolve_planar_face(FakeModel(), (50.0, 10.0, 20.0), ops)
    assert ops.selected == []


def test_face_point_select_failure_errors():
    with pytest.raises(rp.RefPlaneError, match="选不中"):
        rp.resolve_planar_face(FakeModel(), (10.0, 10.0, 20.0), FakeOps(select_ok=False))


class _Face:
    def __init__(self, closest):
        self.closest = closest

    def GetClosestPointOn(self, x, y, z):
        return list(self.closest) + [0.0, 0.0]


class _Body:
    def __init__(self, box, faces):
        self.box, self.faces = box, faces

    def GetBodyBox(self):
        return self.box

    def GetFaces(self):
        return self.faces


def test_default_faces_near_sorts_by_distance_and_skips_far_bodies():
    near_face, far_face, other = _Face((0.0, 0.0, 0.02)), _Face((0.0, 0.0, 0.0)), _Face((0.5, 0.5, 0.5))
    bodies = [_Body([-0.05, -0.05, 0.0, 0.05, 0.05, 0.02], [far_face, near_face]),
              _Body([0.4, 0.4, 0.4, 0.6, 0.6, 0.6], [other])]
    model = types.SimpleNamespace(GetBodies2=lambda kind, visible: bodies)
    found = rp.PlaneOps().faces_near(model, (0.0, 0.0, 0.021))
    assert [face for _d, face in found] == [near_face, far_face]
    assert found[0][0] == pytest.approx(0.001)
    assert rp.PlaneOps().faces_near(model, (0.0, 0.0, 0.03)) == []


def test_default_insert_offset_plane_flips_with_256():
    calls = []
    model = types.SimpleNamespace(FeatureManager=types.SimpleNamespace(InsertRefPlane=lambda *a: calls.append(a) or "P"))
    rp.PlaneOps().insert_offset_plane(model, 0.015)
    rp.PlaneOps().insert_offset_plane(model, 0.015, True)
    assert calls[0][:2] == (8, 0.015)
    assert calls[1][:2] == (8 | 256, 0.015)


def test_default_face_geometry_applies_face_sense():
    surface = types.SimpleNamespace(IsPlane=True, PlaneParams=[0, 0, 1, 0.1, 0.2, 0.3])
    face = types.SimpleNamespace(GetSurface=lambda: surface, FaceInSurfaceSense=True)
    geometry = rp.PlaneOps().face_geometry(face)
    assert geometry.normal_m == (0.0, 0.0, -1.0)
    assert geometry.origin_m == (0.1, 0.2, 0.3)
    face.FaceInSurfaceSense = False
    assert rp.PlaneOps().face_geometry(face).normal_m == (0.0, 0.0, 1.0)
    surface.IsPlane = False
    assert rp.PlaneOps().face_geometry(face) is None


def test_default_feature_geometry_reads_transform_rows():
    data = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0.0, 0.0, 0.03, 1.0, 0, 0, 0]
    plane = types.SimpleNamespace(Transform=types.SimpleNamespace(ArrayData=data))
    feature = types.SimpleNamespace(GetSpecificFeature2=lambda: plane)
    geometry = rp.PlaneOps().feature_geometry(feature)
    assert geometry.origin_m == (0.0, 0.0, 0.03)
    assert geometry.normal_m == (0.0, 0.0, 1.0)


# ---- 起草图接入 ----

def test_face_sketch_target_survives_copy_and_asdict():
    target = rp.FaceSketchTarget((0.01, 0.02, 0.03))
    assert isinstance(target, str) and target.startswith("face@(")
    assert copy.deepcopy(target).point_m == (0.01, 0.02, 0.03)

    @dataclasses.dataclass
    class Evidence:
        plane_name: str

    assert dataclasses.asdict(Evidence(target))["plane_name"] == str(target)


def test_start_sketch_on_face_selects_face_then_inserts_sketch(monkeypatch, sw_part_mod):
    calls = []
    monkeypatch.setattr(rp, "select_face_for_sketch",
                        lambda model, point: calls.append(("select", point)) or rp.PlaneGeometry(point, Z_UP))
    manager = types.SimpleNamespace(ActiveSketch=None)

    def insert(_update):
        calls.append(("insert",))
        manager.ActiveSketch = object()

    manager.InsertSketch = insert
    model = types.SimpleNamespace(ClearSelection2=lambda _all: None, SketchManager=manager)
    target = rp.FaceSketchTarget((0.01, 0.01, 0.02))
    assert sw_part_mod.start_sketch(model, target) == str(target)
    # 传的是目标本身（带 point_m 和解析后记下的 plane），不是裸坐标
    assert calls == [("select", target), ("insert",)]


def test_start_sketch_on_face_fails_when_no_sketch_started(monkeypatch, sw_part_mod):
    monkeypatch.setattr(rp, "select_face_for_sketch", lambda model, point: rp.PlaneGeometry(point, Z_UP))
    manager = types.SimpleNamespace(ActiveSketch=None, InsertSketch=lambda _u: None)
    model = types.SimpleNamespace(ClearSelection2=lambda _all: None, SketchManager=manager)
    with pytest.raises(ValueError, match="在面上起草图失败"):
        sw_part_mod.start_sketch(model, rp.FaceSketchTarget((0.0, 0.0, 0.0)))


def test_start_sketch_on_face_propagates_not_found(monkeypatch, sw_part_mod):
    model = types.SimpleNamespace(ClearSelection2=lambda _all: None, SketchManager=types.SimpleNamespace(ActiveSketch=None))
    monkeypatch.setattr(rp.PlaneOps, "faces_near", lambda self, model, point, margin_m=rp.NEAR_MARGIN_M: [])
    with pytest.raises(rp.RefPlaneError, match="找不到面"):
        sw_part_mod.start_sketch(model, rp.FaceSketchTarget((0.5, 0.5, 0.5)))


@pytest.fixture
def sw_part_mod(monkeypatch):
    """以 scripts.sw_part 导入（和生产同一路径），顶部的 pywin32 依赖换成桩。"""
    preflight = types.ModuleType("scripts.sw_preflight")
    preflight.import_com_dependencies = lambda: (types.SimpleNamespace(VT_DISPATCH=9), types.SimpleNamespace(), object)
    monkeypatch.setitem(sys.modules, "scripts.sw_preflight", preflight)
    monkeypatch.setattr(sys.modules["scripts"], "sw_preflight", preflight, raising=False)
    monkeypatch.delitem(sys.modules, "scripts.sw_part", raising=False)
    import importlib
    module = importlib.import_module("scripts.sw_part")
    yield module
    sys.modules.pop("scripts.sw_part", None)


# ---- 草图坐标系回读 ----

def test_read_sketch_frame_maps_point_into_sketch_coords():
    # 草图在 z=20mm 的面上，X 轴 = 模型 Y，Y 轴 = 模型 X：M 的列 = 草图轴，p_s = p_m·M + t
    m = [0, 1, 0, 1, 0, 0, 0, 0, 1]
    t = [0.0, 0.0, -0.020]
    ops = FakeOps()
    ops.sketch_transform_data = lambda sketch: m + t + [1.0]
    frame = rp.read_sketch_frame(object(), (10.0, 30.0, 20.0), ops)
    assert frame["origin_mm"] == pytest.approx([0.0, 0.0, 20.0])
    assert frame["x_axis"] == pytest.approx([0.0, 1.0, 0.0])
    assert frame["y_axis"] == pytest.approx([1.0, 0.0, 0.0])
    assert frame["point_in_sketch_mm"] == pytest.approx([30.0, 10.0])


def test_read_sketch_frame_returns_none_on_failure():
    class Boom(FakeOps):
        def sketch_transform_data(self, sketch):
            raise RuntimeError("no transform")

    assert rp.read_sketch_frame(object(), None, Boom()) is None


# ---- MCP 工具接入 ----

MCP_SERVER = ROOT / "mcp-server"
if str(MCP_SERVER) not in sys.path:
    sys.path.insert(0, str(MCP_SERVER))


@pytest.fixture
def server_mod(monkeypatch):
    import server
    # 不连 SolidWorks、不加载 COM 模块：直接执行 op
    monkeypatch.setattr(server, "_run_locked", lambda op, response_format, **kw: op())
    monkeypatch.setattr(server, "_active_part_required", lambda: (object(), FakeModel()))
    monkeypatch.setattr(server, "_host_version_blocked", lambda sw, cap: None)
    monkeypatch.setattr(server, "_model_summary", lambda model: {"title": "Part1"})
    return server


def test_create_ref_plane_tool_registered_and_graded():
    import policy
    import server
    assert "solidworks_create_ref_plane" in server.mcp._tool_manager._tools
    effect, _ = policy.classify("solidworks_create_ref_plane")
    assert effect is policy.Effect.WRITE
    assert policy.needs_active_document_identity("solidworks_create_ref_plane")


def test_create_ref_plane_tool_returns_readback(server_mod, monkeypatch):
    ops = FakeOps()
    monkeypatch.setattr(rp, "PlaneOps", lambda: ops)
    params = server_mod.SolidWorksRefPlaneInput(base_plane_name="Front Plane", offset_mm=12.5, reverse=True)
    payload = server_mod.solidworks_create_ref_plane(params)
    assert payload["status"] == "ok"
    assert payload["plane_name"] == "基准面1"
    assert payload["measured_offset_mm"] == pytest.approx(-12.5)
    assert payload["origin_mm"] == pytest.approx([0.0, 0.0, -12.5])
    assert payload["document"] == {"title": "Part1"}


def test_create_ref_plane_tool_requires_one_base(server_mod):
    with pytest.raises(rp.RefPlaneError, match="二选一"):
        server_mod.solidworks_create_ref_plane(server_mod.SolidWorksRefPlaneInput(offset_mm=5.0))


def test_sketch_plane_arg_prefers_face_point_and_rejects_both(server_mod):
    plain = server_mod.SolidWorksSketchOnPlaneInput(depth_mm=5.0, plane_name="Top Plane")
    assert server_mod._sketch_plane_arg(plain) == "Top Plane"
    on_face = server_mod.SolidWorksSketchOnPlaneInput(depth_mm=5.0, face_point_mm=(10.0, 20.0, 30.0))
    target = server_mod._sketch_plane_arg(on_face)
    assert isinstance(target, rp.FaceSketchTarget)
    assert target.point_m == pytest.approx((0.01, 0.02, 0.03))
    both = server_mod.SolidWorksSketchOnPlaneInput(depth_mm=5.0, face_point_mm=(1, 2, 3), plane_name="Front Plane")
    with pytest.raises(ValueError, match="二选一"):
        server_mod._sketch_plane_arg(both)


def test_countersink_rejects_custom_plane_and_face_point(server_mod):
    kinds = server_mod.HoleFeatureKind
    for extra in ({"plane_name": "基准面1"}, {"face_point_mm": (1.0, 2.0, 3.0)}):
        params = server_mod.SolidWorksHoleFeatureInput(
            feature_kind=kinds.COUNTERSINK, diameter_mm=5.0, secondary_diameter_mm=9.0, **extra)
        with pytest.raises(ValueError, match="倒锥孔"):
            server_mod.solidworks_create_hole_feature(params)


def _fake_sketch_pipeline(server_mod, monkeypatch, ops, seen):
    from contextlib import contextmanager

    @contextmanager
    def fake_sketch(model, plane):
        seen["plane"] = plane
        yield types.SimpleNamespace(sketch="SK", __str__=lambda self: "草图1")

    def feature(name, **kw):
        return types.SimpleNamespace(Name=name, cylinders=seen.get("cylinders", []))

    monkeypatch.setattr(rp, "PlaneOps", lambda: ops)
    monkeypatch.setattr(server_mod, "sketch", fake_sketch, raising=False)
    monkeypatch.setattr(server_mod, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server_mod, "sketch_circle", lambda *a: seen.setdefault("circle", []).append(a[1:]), raising=False)
    monkeypatch.setattr(server_mod, "sketch_slot", lambda *a: seen.setdefault("slot", []).append(a[1:]), raising=False)
    monkeypatch.setattr(server_mod, "extrude_cut",
                        lambda *a, **k: seen.setdefault("cut_kw", []).append(k) or feature("切除-拉伸1"), raising=False)
    monkeypatch.setattr(server_mod, "extrude_boss",
                        lambda *a, **k: seen.setdefault("boss_kw", []).append(k) or feature("凸台-拉伸1"), raising=False)
    monkeypatch.setattr(server_mod, "get_com_member", gm, raising=False)
    monkeypatch.setattr(server_mod, "list_feature_dimensions", lambda model, name: [], raising=False)


def test_sketch_and_extrude_on_face_centers_on_point_and_returns_frame(server_mod, monkeypatch):
    seen = {"cylinders": [((0.01, 0.01, 0.0), (0.0, 0.0, 1.0), 0.005)]}
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), seen)
    params = server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True, face_point_mm=(10.0, 10.0, 20.0))
    payload = server_mod.solidworks_sketch_and_extrude(params)
    assert payload["status"] == "ok" and payload["feature_name"] == "切除-拉伸1"
    assert isinstance(seen["plane"], rp.FaceSketchTarget)
    # 没给圆心：圆心取面上那一点，换算到草图坐标（X=模型 +Y，Y=模型 -X，原点 (5,0,20)）
    assert seen["circle"][0] == pytest.approx((0.010, -0.005, 0.005))
    plane = payload["sketch_plane"]
    assert plane["face_point_mm"] == [10.0, 10.0, 20.0]
    assert plane["sketch_frame"] == {"origin_mm": pytest.approx([5.0, 0.0, 20.0]), "x_axis": pytest.approx([0, 1, 0]),
                                     "y_axis": pytest.approx([-1, 0, 0]), "normal": pytest.approx([0, 0, 1])}
    assert plane["points"][0]["given"] == "model"
    assert plane["points"][0]["sketch_mm"] == pytest.approx([10.0, -5.0])
    assert plane["points"][0]["model_mm"] == pytest.approx([10.0, 10.0, 20.0])
    assert plane["axis_check"][0]["axis_offset_mm"] == pytest.approx(0.0)
    # 不给 face_point_mm、在标准面上按草图坐标画：返回值不变
    plain = server_mod.solidworks_sketch_and_extrude(
        server_mod.SolidWorksSketchOnPlaneInput(shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True))
    assert "sketch_plane" not in plain and seen["plane"] == "Front Plane"
    assert seen["circle"][1] == pytest.approx((0.0, 0.0, 0.005))
    # 面上草图：没给 direction 时切除、凸台都取 False（向里切、向外长）；显式给了照用；基准面不变
    assert [k["direction"] for k in seen["cut_kw"]] == [False, True]
    server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, face_point_mm=(10.0, 10.0, 20.0)))
    server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, face_point_mm=(10.0, 10.0, 20.0), direction=True))
    server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, plane_name="Top Plane"))
    assert [k["direction"] for k in seen["boss_kw"]] == [False, True, True]


def test_sketch_and_extrude_renames_feature_and_reports_actual_name(server_mod, monkeypatch):
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), {})
    params = dict(shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True)
    # 改名成功：返回新名字，没有 warnings
    ok = server_mod.solidworks_sketch_and_extrude(
        server_mod.SolidWorksSketchOnPlaneInput(feature_name="T4b_slot", **params))
    assert ok["feature_name"] == "T4b_slot" and "warnings" not in ok
    # 没传 feature_name：保持默认名，行为不变
    plain = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(**params))
    assert plain["feature_name"] == "切除-拉伸1" and "warnings" not in plain
    # boss（cut=False）分支同样改名
    boss = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, cut=False, feature_name="Boss_A"))
    assert boss["operation"] == "boss" and boss["feature_name"] == "Boss_A" and "warnings" not in boss


def test_sketch_and_extrude_rename_failure_goes_to_warnings(server_mod, monkeypatch):
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), {})

    class RefusesRename:
        """重名时 SolidWorks 拒绝改名：赋值抛错，名字保持原样。"""
        cylinders = []
        _name = "切除-拉伸1"

        @property
        def Name(self):
            return self._name

        @Name.setter
        def Name(self, value):
            raise RuntimeError("duplicate name")

    monkeypatch.setattr(server_mod, "extrude_cut", lambda *a, **k: RefusesRename(), raising=False)
    payload = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True, feature_name="Dup"))
    assert payload["status"] == "ok" and payload["feature_name"] == "切除-拉伸1"
    assert len(payload["warnings"]) == 1 and "Dup" in payload["warnings"][0] and "切除-拉伸1" in payload["warnings"][0]


def test_sketch_and_extrude_on_ref_plane_takes_model_points(server_mod, monkeypatch):
    # 参考面 RP1（草图坐标系同顶面）；槽两端按模型坐标给，点在面下 20mm，沿法向投影
    seen = {"cylinders": [((0.02, 0.01, 0.0), (0.0, 0.0, -1.0), 0.003), ((0.04, 0.01, 0.0), (0.0, 0.0, 1.0), 0.003)]}
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), seen)
    payload = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        plane_name="RP1", shape="slot", radius_mm=3.0, depth_mm=2.0, cut=True,
        center_model_mm=(20.0, 10.0, 0.0), slot_end_model_mm=(40.0, 10.0, 0.0)))
    assert seen["slot"][0] == pytest.approx((0.010, -0.015, 0.010, -0.035, 0.003))
    points = payload["sketch_plane"]["points"]
    assert [p["offset_from_plane_mm"] for p in points] == pytest.approx([-20.0, -20.0])
    assert [p["model_mm"] for p in points] == [pytest.approx([20.0, 10.0, 20.0]), pytest.approx([40.0, 10.0, 20.0])]
    assert len(payload["sketch_plane"]["axis_check"]) == 2
    # 参考面上按草图坐标画：照画，但也返回草图坐标系和对应的模型坐标
    payload = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        plane_name="RP1", shape="circle", radius_mm=3.0, depth_mm=2.0, center_x_mm=10.0, center_y_mm=-15.0))
    assert seen["circle"][0] == pytest.approx((0.010, -0.015, 0.003))
    assert payload["sketch_plane"]["points"][0] == {"given": "sketch", "model_mm": pytest.approx([20.0, 10.0, 20.0]),
                                                     "sketch_mm": pytest.approx([10.0, -15.0])}
    assert "axis_check" not in payload["sketch_plane"]


def test_sketch_and_extrude_model_point_axis_mismatch_errors(server_mod, monkeypatch):
    seen = {"cylinders": [((0.0105, 0.01, 0.0), (0.0, 0.0, 1.0), 0.005)]}
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), seen)
    with pytest.raises(rp.RefPlaneError, match="凸台-拉伸1.*偏离给定点 0.5000 mm"):
        server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
            shape="circle", radius_mm=5.0, depth_mm=3.0, face_point_mm=(10.0, 10.0, 20.0)))
    seen["cylinders"] = []
    with pytest.raises(rp.RefPlaneError, match="回读不到半径 5 mm"):
        server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
            shape="circle", radius_mm=5.0, depth_mm=3.0, face_point_mm=(10.0, 10.0, 20.0)))


def test_model_and_sketch_coordinates_are_exclusive(server_mod):
    both = server_mod.SolidWorksHoleFeatureInput(
        feature_kind=server_mod.HoleFeatureKind.THROUGH, center_x_mm=1.0, center_model_mm=(1.0, 2.0, 3.0))
    with pytest.raises(ValueError, match="二选一"):
        server_mod.solidworks_create_hole_feature(both)


def test_hole_center_resolution(server_mod, monkeypatch):
    seen = []
    monkeypatch.setattr(server_mod, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server_mod, "get_com_member", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(server_mod, "create_through_hole",
                        lambda model, center, diameter, **kw: seen.append(center) or {"kind": "through"}, raising=False)
    kinds = server_mod.HoleFeatureKind
    for extra in ({"face_point_mm": (1.0, 2.0, 3.0)},
                  {"face_point_mm": (1.0, 2.0, 3.0), "center_model_mm": (4.0, 5.0, 6.0)},
                  {"face_point_mm": (1.0, 2.0, 3.0), "center_x_mm": 7.0},
                  {"plane_name": "RP1", "center_model_mm": (4.0, 5.0, 6.0)},
                  {}):
        server_mod.solidworks_create_hole_feature(
            server_mod.SolidWorksHoleFeatureInput(feature_kind=kinds.THROUGH, diameter_mm=5.0, **extra))
    assert [type(c) for c in seen] == [rp.ModelPoint, rp.ModelPoint, tuple, rp.ModelPoint, tuple]
    assert seen[0] == pytest.approx((0.001, 0.002, 0.003))
    assert seen[1] == pytest.approx((0.004, 0.005, 0.006))
    assert seen[2] == pytest.approx((0.007, 0.0))
    assert seen[4] == pytest.approx((0.0, 0.0))


def test_countersink_rejects_model_center(server_mod):
    params = server_mod.SolidWorksHoleFeatureInput(
        feature_kind=server_mod.HoleFeatureKind.COUNTERSINK, diameter_mm=5.0, secondary_diameter_mm=9.0,
        center_model_mm=(1.0, 2.0, 3.0))
    with pytest.raises(ValueError, match="倒锥孔"):
        server_mod.solidworks_create_hole_feature(params)


def test_hole_on_face_cuts_into_material_by_default(server_mod, monkeypatch):
    seen = []
    monkeypatch.setattr(server_mod, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server_mod, "get_com_member", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(server_mod, "create_through_hole",
                        lambda model, center, diameter, **kw: seen.append(kw) or {"kind": "through"}, raising=False)
    kinds = server_mod.HoleFeatureKind
    for extra in ({"face_point_mm": (1.0, 2.0, 3.0)}, {"face_point_mm": (1.0, 2.0, 3.0), "reverse_direction": False},
                  {"plane_name": "基准面1"}):
        server_mod.solidworks_create_hole_feature(
            server_mod.SolidWorksHoleFeatureInput(feature_kind=kinds.THROUGH, diameter_mm=5.0, **extra))
    assert [kw["reverse_direction"] for kw in seen] == [True, False, False]


# ---- 模型坐标换算、面复用、孔模块 ----

def test_sketch_frame_round_trip():
    frame = rp.sketch_frame(object(), FakeOps())
    x, y, off = frame.to_sketch((0.01, 0.01, 0.025))
    assert (x, y, off) == pytest.approx((0.010, -0.005, 0.005))
    assert frame.to_model(x, y) == pytest.approx((0.01, 0.01, 0.02))


def test_place_points_keeps_standard_plane_sketch_coords():
    pts, placement = rp.place_points(None, [(0.001, 0.002)], "Front Plane", FakeOps())
    assert pts == [(0.001, 0.002)] and placement is None


def test_place_points_model_point_needs_frame():
    ops = FakeOps()
    ops.sketch_transform_data = lambda sketch: (_ for _ in ()).throw(RuntimeError("no"))
    with pytest.raises(rp.RefPlaneError, match="读不到草图坐标系"):
        rp.place_points(object(), [rp.ModelPoint((0.0, 0.0, 0.0))], "Front Plane", ops)
    # 只给草图坐标时读不到坐标系不算错，只是不返回坐标系
    assert rp.place_points(object(), [(0.0, 0.0)], "RP1", ops) == ([(0.0, 0.0)], {"sketch_frame": None})


def test_check_feature_axes_rejects_tilted_or_wrong_radius_cylinders():
    ops = FakeOps()
    _pts, placement = rp.place_points(object(), [rp.ModelPoint((0.01, 0.01, 0.02))], "RP1", ops)
    feature = types.SimpleNamespace(cylinders=[((0.01, 0.01, 0.0), (1.0, 0.0, 0.0), 0.002),   # 轴不沿法向
                                               ((0.01, 0.01, 0.0), (0.0, 0.0, 1.0), 0.0021)])  # 半径不对
    with pytest.raises(rp.RefPlaneError, match="回读不到"):
        rp.check_feature_axes(feature, placement, 0.002, "孔1", ops)
    feature.cylinders.append(((0.01, 0.01, 0.5), (0.0, 0.0, -1.0), 0.002))
    assert rp.check_feature_axes(feature, placement, 0.002, "孔1", ops) == [
        {"model_mm": pytest.approx([10.0, 10.0, 20.0]), "axis_offset_mm": pytest.approx(0.0)}]


def test_face_target_resolves_once_then_reuses_plane():
    """第二次起草图不按点重新找面：点已被第一刀切掉时，在原平面上、reuse 半径内找外法向相同的面。"""
    ops = FakeOps()
    point = (0.02, 0.01, 0.02)
    ops.near[point] = [(0.0, TOP)]
    target = rp.FaceSketchTarget(point)
    assert rp.select_face_for_sketch(FakeModel(), target, ops) == TOP[1]
    assert target.plane == TOP[1]
    # 第一刀切出 Ø6 的孔：点处只剩孔壁（圆柱面）和 3mm 外的环形面；贴面的反向面、别的平面都不能选
    ops.near[point] = [(0.0, CYL), (0.0, BOTTOM_OF_UPPER), (0.0025, SIDE), (0.003, TOP)]
    ops.selected.clear()
    with pytest.raises(rp.RefPlaneError, match="找不到原来那个平面"):
        rp.select_face_for_sketch(FakeModel(), target, ops)   # 默认 reuse 半径 2mm
    target.reuse_radius_m = 0.003 + rp.NEAR_MARGIN_M
    assert rp.select_face_for_sketch(FakeModel(), target, ops) == TOP[1]
    assert ops.selected == [TOP]


@pytest.fixture
def holes_mod(sw_part_mod, monkeypatch):
    monkeypatch.delitem(sys.modules, "scripts.sw_hole_features", raising=False)
    import importlib
    module = importlib.import_module("scripts.sw_hole_features")
    yield module
    sys.modules.pop("scripts.sw_hole_features", None)


def _fake_hole_pipeline(holes_mod, monkeypatch, ops, cut_results):
    """sketch() 走真的 select_face_for_sketch（FakeOps），每刀按 cut_results 依次返回特征或 None。"""
    from contextlib import contextmanager
    log = {"circles": [], "cuts": []}

    @contextmanager
    def fake_sketch(model, plane):
        if getattr(plane, "point_m", None) is not None:
            rp.select_face_for_sketch(model, plane, ops)
        yield types.SimpleNamespace(sketch="SK", name="草图9")

    def fake_cut(model, sketch_ref, depth, direction=True):
        log["cuts"].append((depth, direction))
        result = cut_results.pop(0)
        return result(log) if callable(result) else result

    monkeypatch.setattr(rp, "PlaneOps", lambda: ops)
    monkeypatch.setattr(holes_mod, "sketch", fake_sketch)
    monkeypatch.setattr(holes_mod, "sketch_circle", lambda model, x, y, r: log["circles"].append((x, y, r)) or object())
    monkeypatch.setattr(holes_mod, "extrude_cut", fake_cut)
    monkeypatch.setattr(holes_mod, "_failed_cut_diagnostics", lambda *a, **k: {})
    return log


def test_counterbore_on_face_reuses_plane_for_second_cut(holes_mod, monkeypatch):
    ops = FakeOps()
    point = (0.02, 0.01, 0.02)
    ops.near[point] = [(0.0, TOP)]
    axis = ((0.02, 0.01, 0.0), (0.0, 0.0, 1.0))

    def first(log):
        ops.near[point] = [(0.0, CYL), (0.003, TOP)]   # 点落进了刚切的 Ø6 通孔
        return types.SimpleNamespace(Name="", cylinders=[axis + (0.003,)])

    second = types.SimpleNamespace(Name="", cylinders=[axis + (0.005,)])
    log = _fake_hole_pipeline(holes_mod, monkeypatch, ops, [first, second])
    target = rp.FaceSketchTarget(point)
    evidence = holes_mod.create_counterbore_hole(
        FakeModel(), rp.ModelPoint(point), 0.006, 0.010, 0.004, plane_name=target, name="沉孔", reverse_direction=True)
    assert list(evidence["feature_names"]) == ["沉孔_通孔", "沉孔_沉孔"]
    # 两刀都画在点换算出的同一草图坐标上，都向里切
    assert log["circles"] == [pytest.approx((0.010, -0.015, 0.003)), pytest.approx((0.010, -0.015, 0.005))]
    assert log["cuts"] == [(0.0, False), (0.004, False)]
    assert evidence["center_mm"] == pytest.approx([10.0, -15.0])
    assert [c["axis_offset_mm"] for c in evidence["placement"]["axis_check"]] == pytest.approx([0.0, 0.0])
    assert evidence["placement"]["sketch_frame"]["normal"] == pytest.approx([0, 0, 1])


def test_counterbore_second_cut_failure_names_half_built_feature(holes_mod, monkeypatch):
    ops = FakeOps()
    point = (0.02, 0.01, 0.02)
    ops.near[point] = [(0.0, TOP)]

    def first(log):
        ops.near[point] = [(0.0, CYL)]   # 第二刀找不到原平面
        return types.SimpleNamespace(Name="", cylinders=[((0.02, 0.01, 0.0), (0.0, 0.0, 1.0), 0.003)])

    _fake_hole_pipeline(holes_mod, monkeypatch, ops, [first])
    with pytest.raises(rp.RefPlaneError, match="找不到原来那个平面.*沉孔第二刀没建出来，已建的 沉孔_通孔 只有通孔"):
        holes_mod.create_counterbore_hole(FakeModel(), rp.ModelPoint(point), 0.006, 0.010, 0.004,
                                          plane_name=rp.FaceSketchTarget(point), name="沉孔")


def test_hole_on_standard_plane_with_sketch_coords_is_unchanged(holes_mod, monkeypatch):
    ops = FakeOps()
    _fake_hole_pipeline(holes_mod, monkeypatch, ops, [types.SimpleNamespace(Name="")])
    evidence = holes_mod.create_through_hole(FakeModel(), (0.001, 0.002), 0.005, plane_name="Top Plane", name="孔")
    assert "placement" not in evidence and evidence["center_mm"] == [1.0, 2.0]


def test_hole_axis_mismatch_errors_after_build(holes_mod, monkeypatch):
    ops = FakeOps()
    _fake_hole_pipeline(holes_mod, monkeypatch, ops,
                        [types.SimpleNamespace(Name="", cylinders=[((0.0, 0.0, 0.0), (0.0, 0.0, 1.0), 0.0025)])])
    with pytest.raises(rp.RefPlaneError, match="孔.*偏离给定点"):
        holes_mod.create_through_hole(FakeModel(), rp.ModelPoint((0.01, 0.01, 0.02)), 0.005, plane_name="RP1", name="孔")


@pytest.fixture
def deleted_sketches(monkeypatch):
    """sw_edit.delete_feature 换成桩，记下删除的草图名。"""
    deleted = []
    stub = types.ModuleType("scripts.sw_edit")
    stub.delete_feature = lambda model, name, allow_sketch=True: deleted.append(name) or {"success": True}
    monkeypatch.setitem(sys.modules, "scripts.sw_edit", stub)
    return deleted


def test_counterbore_second_cut_not_built_keeps_error_contract(holes_mod, monkeypatch, server_mod):
    # 标准面上：通孔切到了材料，沉孔定深切除够不着，FeatureCut4 返回空
    _fake_hole_pipeline(holes_mod, monkeypatch, FakeOps(), [types.SimpleNamespace(Name=""), None])
    with pytest.raises(holes_mod.HoleFeatureCreationError) as caught:
        holes_mod.create_counterbore_hole(FakeModel(), (0.0, 0.0), 0.006, 0.010, 0.004, plane_name="Front Plane", name="沉孔")
    error = caught.value
    assert error.code == "SW_HOLE_NOT_CREATED"
    assert error.diagnostics["already_built"] == ["沉孔_通孔"]
    assert "沉孔第二刀没建出来，已建的 沉孔_通孔 只有通孔" in str(error)
    payload = json.loads(server_mod._tool_error(error))
    assert payload["error_code"] == "SW_HOLE_NOT_CREATED" and payload["retryable"] is False
    assert payload["diagnostics"]["already_built"] == ["沉孔_通孔"]


def test_counterbore_second_cut_axis_mismatch_says_both_built(holes_mod, monkeypatch, server_mod):
    ops = FakeOps()
    axis = ((0.01, 0.01, 0.0), (0.0, 0.0, 1.0))
    good = types.SimpleNamespace(Name="", cylinders=[axis + (0.003,)])
    off = types.SimpleNamespace(Name="", cylinders=[((0.0115, 0.01, 0.0), (0.0, 0.0, 1.0), 0.005)])
    _fake_hole_pipeline(holes_mod, monkeypatch, ops, [good, off])
    with pytest.raises(rp.FeatureAxisError, match="偏离给定点 1.5000 mm.*沉孔_通孔 和 沉孔_沉孔 两个特征都在") as caught:
        holes_mod.create_counterbore_hole(FakeModel(), rp.ModelPoint((0.01, 0.01, 0.02)), 0.006, 0.010, 0.004,
                                          plane_name="RP1", name="沉孔")
    payload = json.loads(server_mod._tool_error(caught.value))
    assert payload["error_code"] == "SW_FEATURE_POSITION_MISMATCH" and payload["retryable"] is False
    assert "solidworks_delete_feature" in payload["suggestion"]


def test_hole_placement_failure_deletes_empty_sketch(holes_mod, monkeypatch, deleted_sketches):
    ops = FakeOps()
    ops.sketch_transform_data = lambda sketch: (_ for _ in ()).throw(RuntimeError("no"))
    log = _fake_hole_pipeline(holes_mod, monkeypatch, ops, [])
    with pytest.raises(rp.RefPlaneError, match="读不到草图坐标系.*已删除留下的空草图 草图9"):
        holes_mod.create_through_hole(FakeModel(), rp.ModelPoint((0.01, 0.01, 0.02)), 0.005, plane_name="RP1", name="孔")
    assert deleted_sketches == ["草图9"] and log["cuts"] == []
    # 槽两端投影后重合：同样删掉空草图
    ops.sketch_transform_data = lambda sketch: list(TOP_FRAME)
    with pytest.raises(ValueError, match="投影到草图平面后重合.*已删除留下的空草图"):
        holes_mod.create_semicircular_slot(FakeModel(), rp.ModelPoint((0.01, 0.01, 0.0)), rp.ModelPoint((0.01, 0.01, 0.02)),
                                           0.004, plane_name="RP1", name="槽")
    assert deleted_sketches == ["草图9", "草图9"]


def test_hole_face_not_found_creates_no_sketch_to_delete(holes_mod, monkeypatch, deleted_sketches):
    ops = FakeOps()
    _fake_hole_pipeline(holes_mod, monkeypatch, ops, [])
    with pytest.raises(rp.RefPlaneError, match="找不到面"):
        holes_mod.create_through_hole(FakeModel(), (0.0, 0.0), 0.005, plane_name=rp.FaceSketchTarget((0.9, 0.9, 0.9)))
    assert deleted_sketches == []


def test_sketch_and_extrude_placement_failure_deletes_empty_sketch(server_mod, monkeypatch, deleted_sketches):
    from contextlib import contextmanager
    ops = FakeOps()
    ops.sketch_transform_data = lambda sketch: (_ for _ in ()).throw(RuntimeError("no"))
    seen = {}
    _fake_sketch_pipeline(server_mod, monkeypatch, ops, seen)

    @contextmanager
    def fake_sketch(model, plane):
        yield types.SimpleNamespace(sketch="SK", name="草图3")

    monkeypatch.setattr(server_mod, "sketch", fake_sketch, raising=False)
    with pytest.raises(rp.RefPlaneError, match="已删除留下的空草图 草图3"):
        server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
            plane_name="RP1", shape="circle", radius_mm=3.0, depth_mm=2.0, center_model_mm=(1.0, 2.0, 3.0)))
    assert deleted_sketches == ["草图3"] and "cut_kw" not in seen and "boss_kw" not in seen


def test_discard_sketch_reports_when_delete_fails(monkeypatch):
    stub = types.ModuleType("scripts.sw_edit")
    stub.delete_feature = lambda model, name, allow_sketch=True: (_ for _ in ()).throw(RuntimeError("选不中"))
    monkeypatch.setitem(sys.modules, "scripts.sw_edit", stub)
    error = ValueError("坏了")
    rp.discard_sketch_after_error(FakeModel(), types.SimpleNamespace(name="草图5"), error)
    assert str(error) == "坏了；留下的空草图 草图5 没删掉，请手动删除"


def test_discard_sketch_missing_from_tree_is_not_a_leftover(monkeypatch):
    # 318 实测：空草图退出后 SolidWorks 不保留，delete_feature 报找不到特征；不应叫人手动删
    stub = types.ModuleType("scripts.sw_edit")
    stub.delete_feature = lambda model, name, allow_sketch=True: (_ for _ in ()).throw(LookupError(f"找不到特征: {name}"))
    monkeypatch.setitem(sys.modules, "scripts.sw_edit", stub)
    error = ValueError("坏了")
    rp.discard_sketch_after_error(FakeModel(), types.SimpleNamespace(name="草图5"), error)
    assert str(error) == "坏了；没有留下空草图（草图5 未进特征树）"


def test_sketch_slot_passes_full_width_to_create_sketch_slot() -> None:
    """CreateSketchSlot 第 3 个参数是全宽；sketch_slot 收的是半宽（318 实测槽只有一半宽）。"""
    from scripts import sw_part

    calls = []

    class FakeSketchManager:
        def CreateSketchSlot(self, *args):
            calls.append(args)
            return object()

    class Model:
        SketchManager = FakeSketchManager()

    sw_part.sketch_slot(Model(), 0.0, 0.03, 0.02, 0.03, 0.003)

    (args,) = calls
    assert args[0] == 0          # Straight
    assert args[1] == 0          # CenterCenter
    assert args[2] == pytest.approx(0.006)
    assert args[3:9] == (0.0, 0.03, 0, 0.02, 0.03, 0)


# ---- issue #52：凸台建好后核对体积 ----

def _volume_pipeline(server_mod, monkeypatch, volumes, deleted):
    """volumes：依次返回的体积（mm³），None 代表读不到；deleted 收集被删的特征名。"""
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), {})
    seq = iter(volumes)
    monkeypatch.setattr(server_mod, "read_volume_mm3", lambda model: next(seq), raising=False)
    monkeypatch.setattr(server_mod, "delete_feature",
                        lambda model, name, **kw: deleted.append(name) or {"success": True}, raising=False)


def _boss(server_mod, **kw):
    return server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, **kw))


def test_boss_volume_unchanged_returns_warning_with_delta(server_mod, monkeypatch):
    deleted = []
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.0], deleted)
    payload = _boss(server_mod)
    assert payload["status"] == "warning" and payload["feature_created"] is True
    assert payload["volume_delta_mm3"] == 0.0 and payload["volume_check"] == "no_change"
    assert any("direction" in w for w in payload["warnings"]) and deleted == []


def test_boss_volume_grows_returns_ok_with_delta(server_mod, monkeypatch):
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.0 + 3.141592653589793 * 25 * 3], [])
    payload = _boss(server_mod)
    assert payload["status"] == "ok" and payload["volume_check"] == "ok"
    assert payload["volume_delta_mm3"] == pytest.approx(235.619449, abs=1e-3)
    assert "warnings" not in payload


def test_boss_volume_small_fraction_of_theory_is_flagged(server_mod, monkeypatch):
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.5], [])  # 理论 235.6，只增 0.5 < 1%
    assert _boss(server_mod)["status"] == "warning"


def test_boss_fail_on_no_volume_change_errors_and_deletes_feature(server_mod, monkeypatch):
    deleted = []
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.0], deleted)
    payload = _boss(server_mod, fail_on_no_volume_change=True)
    assert payload["status"] == "error" and payload["feature_deleted"] is True
    assert payload["feature_created"] is False and deleted == ["凸台-拉伸1"]
    assert payload["volume_delta_mm3"] == 0.0


def test_boss_volume_unreadable_is_unavailable_and_keeps_ok(server_mod, monkeypatch):
    deleted = []
    _volume_pipeline(server_mod, monkeypatch, [None, None], deleted)
    payload = _boss(server_mod, fail_on_no_volume_change=True)
    assert payload["status"] == "ok" and payload["volume_check"] == "unavailable"
    assert "volume_delta_mm3" not in payload and deleted == []


def test_cut_skips_volume_check(server_mod, monkeypatch):
    _volume_pipeline(server_mod, monkeypatch, [], [])  # 一旦读体积就 StopIteration
    payload = _boss(server_mod, cut=True)
    assert payload["status"] == "ok" and "volume_check" not in payload


def test_extrude_sketch_boss_warns_when_volume_unchanged(server_mod, monkeypatch):
    seq = iter([500.0, 500.0])
    monkeypatch.setattr(server_mod, "read_volume_mm3", lambda model: next(seq), raising=False)
    monkeypatch.setattr(server_mod, "_active_edit_model", lambda component: (None, object(), "part"), raising=False)
    monkeypatch.setattr(server_mod, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server_mod, "get_com_member", gm, raising=False)
    monkeypatch.setattr(server_mod, "extrude_boss",
                        lambda *a, **k: types.SimpleNamespace(Name="凸台-拉伸2"), raising=False)
    monkeypatch.setattr(server_mod, "list_feature_dimensions", lambda model, name: [], raising=False)
    monkeypatch.setattr(server_mod, "_model_summary", lambda model: {}, raising=False)
    payload = server_mod.solidworks_extrude_sketch(
        server_mod.SolidWorksExtrudeSketchInput(sketch_name="草图2", depth_mm=3.0))
    assert payload["status"] == "warning" and payload["volume_delta_mm3"] == 0.0


def test_boss_fail_delete_returns_success_false_reports_not_deleted(server_mod, monkeypatch):
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.0], [])
    monkeypatch.setattr(server_mod, "delete_feature",
                        lambda model, name, **kw: {"success": False, "message": "EditDelete 未生效"}, raising=False)
    payload = _boss(server_mod, fail_on_no_volume_change=True)
    assert payload["status"] == "error" and payload["feature_deleted"] is False
    assert payload["feature_created"] is True
    assert "EditDelete 未生效" in payload["errors"][0]


def test_boss_fail_delete_raises_reports_not_deleted(server_mod, monkeypatch):
    _volume_pipeline(server_mod, monkeypatch, [1000.0, 1000.0], [])

    def boom(model, name, **kw):
        raise LookupError("找不到特征")
    monkeypatch.setattr(server_mod, "delete_feature", boom, raising=False)
    payload = _boss(server_mod, fail_on_no_volume_change=True)
    assert payload["feature_deleted"] is False and "找不到特征" in payload["errors"][0]


def test_read_volume_mm3_branches():
    from scripts import sw_measure

    def model_with(mass_property):
        ext = types.SimpleNamespace(CreateMassProperty=lambda: mass_property)
        return types.SimpleNamespace(Extension=ext)

    assert sw_measure.read_volume_mm3(model_with(types.SimpleNamespace(Volume=2e-6))) == pytest.approx(2000.0)
    assert sw_measure.read_volume_mm3(model_with(types.SimpleNamespace(Volume=lambda: 1e-6))) == pytest.approx(1000.0)
    assert sw_measure.read_volume_mm3(model_with(None)) is None
    assert sw_measure.read_volume_mm3(object()) is None


# ---- #14 named_dimensions ----

def test_named_dimensions_validated_before_drawing(server_mod):
    check = server_mod._check_named_dimensions
    assert check("rectangle", None) == {}
    assert check("corner_rectangle", {"Width": " W ", "depth": "T"}) == {"width": "W", "depth": "T"}
    with pytest.raises(ValueError, match="不适用于"):
        check("circle", {"width": "W"})
    with pytest.raises(ValueError, match="不适用于"):
        check("slot", {"diameter": "D"})
    with pytest.raises(ValueError, match="@"):
        check("circle", {"diameter": "D@草图1"})
    with pytest.raises(ValueError, match="重复"):
        check("rectangle", {"width": "W", "height": "w"})
    # 键只差大小写：报错，不静默覆盖
    with pytest.raises(ValueError, match="不分大小写"):
        check("rectangle", {"Width": "A", "width": "B"})


def test_sketch_and_extrude_adds_named_dimensions(server_mod, monkeypatch):
    seen = {}
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), seen)
    monkeypatch.setattr(server_mod, "sketch_corner_rectangle", lambda *a: ("seg",), raising=False)
    events = []
    from contextlib import contextmanager

    @contextmanager
    def prompt_off(sw, original=None):
        events.append(("off", original))
        yield True
        events.append("restore")

    def add_profile(model, shape, segments, names, center=None, radius=None):
        events.append(("add", shape, segments, dict(names)))
        return {"width": {"name": "W", "full_name": "W@草图1", "value_mm": 40.0, "driving": True, "renamed": True},
                "height": {"name": "H", "full_name": "H@草图1", "value_mm": 20.0, "driving": False, "renamed": True}}

    fake = types.ModuleType("scripts.sw_part")
    fake.dimension_prompt_off = prompt_off
    fake.add_profile_named_dimensions = add_profile
    fake.name_feature_dimension = lambda model, feature, name: events.append(("depth", feature, name)) or {
        "name": name, "full_name": f"{name}@{feature}", "value_mm": 10.0, "driving": True, "renamed": True}
    fake.check_dimension_name = lambda name: str(name).strip()
    fake.read_dimension_prompt = lambda sw: events.append("read") or True
    monkeypatch.setitem(sys.modules, "scripts.sw_part", fake)
    monkeypatch.setattr(sys.modules["scripts"], "sw_part", fake, raising=False)
    monkeypatch.setattr(server_mod, "_boss_volume_check", lambda *a, **k: ({}, None))
    monkeypatch.setattr(server_mod, "_safe_volume_mm3", lambda model: 0.0)

    payload = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="corner_rectangle", center_x_mm=-20, center_y_mm=-10, corner_x2_mm=20, corner_y2_mm=10,
        depth_mm=10.0, feature_name="Body", named_dimensions={"width": "W", "height": "H", "depth": "T"}))
    assert events == ["read", ("off", True), ("add", "corner_rectangle", ("seg",), {"width": "W", "height": "H"}), "restore",
                      ("depth", "Body", "T")]
    named = payload["named_dimensions"]
    assert named["width"]["full_name"] == "W@草图1" and named["depth"]["full_name"] == "T@Body"
    # 高被判成从动：status 降为 warning 并说明
    assert payload["status"] == "warning"
    assert any("从动" in w and "H@草图1" in w for w in payload["warnings"])

    # 不传 named_dimensions：不碰选项，不加尺寸，返回里没有 named_dimensions
    events.clear()
    plain = server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
        shape="corner_rectangle", corner_x2_mm=20, corner_y2_mm=10, depth_mm=10.0))
    assert events == [] and "named_dimensions" not in plain and plain["status"] == "ok"


def test_named_dimensions_prompt_read_failure_leaves_no_sketch(server_mod, monkeypatch):
    """读“创建尺寸时输入值”失败时在画草图之前报错，不留下没有特征的草图。"""
    seen = {}
    _fake_sketch_pipeline(server_mod, monkeypatch, FakeOps(), seen)
    drawn = []
    monkeypatch.setattr(server_mod, "sketch_corner_rectangle", lambda *a: drawn.append(a) or ("seg",), raising=False)

    def read_fails(sw):
        raise RuntimeError("GetUserPreferenceToggle 失败")

    fake = types.ModuleType("scripts.sw_part")
    fake.read_dimension_prompt = read_fails
    fake.check_dimension_name = lambda name: str(name).strip()
    monkeypatch.setitem(sys.modules, "scripts.sw_part", fake)
    monkeypatch.setattr(sys.modules["scripts"], "sw_part", fake, raising=False)
    with pytest.raises(RuntimeError, match="GetUserPreferenceToggle"):
        server_mod.solidworks_sketch_and_extrude(server_mod.SolidWorksSketchOnPlaneInput(
            shape="corner_rectangle", corner_x2_mm=20, corner_y2_mm=10, depth_mm=10.0,
            named_dimensions={"width": "W"}))
    assert "plane" not in seen and drawn == []
