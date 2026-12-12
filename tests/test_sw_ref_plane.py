"""参考面与按坐标在平的面上起草图（issue #43）的离线测试：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import copy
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


class FakeOps(rp.PlaneOps):
    """假 COM：基准面在 z=0，一个平面在 z=0.020，一个侧面（x=0.05），一个圆柱面。"""

    def __init__(self, base_origin=(0.0, 0.0, 0.0), base_normal=Z_UP, *, planes=None, insert_returns=True,
                 drift_m=0.0, flip_sign=False, tilt=False, rename_ok=True):
        self.base = rp.PlaneGeometry(base_origin, base_normal)
        self.faces = {
            (0.01, 0.01, 0.02): ("plane", rp.PlaneGeometry((0.0, 0.0, 0.02), Z_UP)),
            (0.05, 0.0, 0.01): ("plane", rp.PlaneGeometry((0.05, 0.0, 0.0), (1.0, 0.0, 0.0))),
            (0.0, 0.01, 0.01): ("cylinder", None),
        }
        self.planes = planes or {"Front Plane": self.base}
        self.insert_returns = insert_returns
        self.drift_m, self.flip_sign, self.tilt, self.rename_ok = drift_m, flip_sign, tilt, rename_ok
        self.inserted = []
        self.created = None

    def select_face_at(self, model, point_m):
        # 就近吸附：整数点在字典里没有就找不到；点坐标在容差外则吸附到最近的面
        key = tuple(round(v, 6) for v in point_m)
        if key in self.faces:
            return self.faces[key]
        for known, face in self.faces.items():
            if all(abs(a - b) < 0.0011 for a, b in zip(known, key)):
                return face
        return None

    def face_geometry(self, face):
        return face[1]

    def select_plane(self, model, name):
        return name if name in self.planes else None

    def plane_geometry(self, model, name):
        return self.planes[name]

    def insert_offset_plane(self, model, signed_distance_m):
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
    face, geometry = rp.resolve_planar_face(FakeModel(), (50.0, 0.0, 10.0), FakeOps())
    assert geometry.normal_m == (1.0, 0.0, 0.0)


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
    assert calls == [("select", (0.01, 0.01, 0.02)), ("insert",)]


def test_start_sketch_on_face_fails_when_no_sketch_started(monkeypatch, sw_part_mod):
    monkeypatch.setattr(rp, "select_face_for_sketch", lambda model, point: rp.PlaneGeometry(point, Z_UP))
    manager = types.SimpleNamespace(ActiveSketch=None, InsertSketch=lambda _u: None)
    model = types.SimpleNamespace(ClearSelection2=lambda _all: None, SketchManager=manager)
    with pytest.raises(ValueError, match="在面上起草图失败"):
        sw_part_mod.start_sketch(model, rp.FaceSketchTarget((0.0, 0.0, 0.0)))


def test_start_sketch_on_face_propagates_not_found(monkeypatch, sw_part_mod):
    model = types.SimpleNamespace(ClearSelection2=lambda _all: None, SketchManager=types.SimpleNamespace(ActiveSketch=None))
    monkeypatch.setattr(rp.PlaneOps, "select_face_at", lambda self, model, point: None)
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


def test_sketch_and_extrude_on_face_passes_target_and_returns_frame(server_mod, monkeypatch):
    from contextlib import contextmanager
    seen = {}

    @contextmanager
    def fake_sketch(model, plane):
        seen["plane"] = plane
        yield types.SimpleNamespace(sketch="SK", __str__=lambda self: "草图1")

    monkeypatch.setattr(server_mod, "sketch", fake_sketch, raising=False)
    monkeypatch.setattr(server_mod, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server_mod, "sketch_circle", lambda *a: seen.setdefault("circle", a), raising=False)
    monkeypatch.setattr(server_mod, "extrude_cut", lambda *a, **k: types.SimpleNamespace(Name="切除-拉伸1"), raising=False)
    monkeypatch.setattr(server_mod, "get_com_member", gm, raising=False)
    monkeypatch.setattr(server_mod, "list_feature_dimensions", lambda model, name: [], raising=False)
    monkeypatch.setattr(rp, "read_sketch_frame", lambda sk, point: {"point_in_sketch_mm": [1.0, 2.0], "sketch": sk})
    params = server_mod.SolidWorksSketchOnPlaneInput(
        shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True, face_point_mm=(10.0, 10.0, 20.0))
    payload = server_mod.solidworks_sketch_and_extrude(params)
    assert payload["status"] == "ok" and payload["feature_name"] == "切除-拉伸1"
    assert isinstance(seen["plane"], rp.FaceSketchTarget)
    assert payload["sketch_plane"]["face_point_mm"] == [10.0, 10.0, 20.0]
    assert payload["sketch_plane"]["frame"]["point_in_sketch_mm"] == [1.0, 2.0]
    # 不给 face_point_mm 时返回值不变
    plain = server_mod.solidworks_sketch_and_extrude(
        server_mod.SolidWorksSketchOnPlaneInput(shape="circle", radius_mm=5.0, depth_mm=3.0, cut=True))
    assert "sketch_plane" not in plain and seen["plane"] == "Front Plane"
