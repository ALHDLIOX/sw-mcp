"""list_model_edges（分页、超时、bbox/face 过滤、汇总）离线测试，用假 COM。"""
from pathlib import Path
import importlib.util
import math
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.sw_edge_select as ses  # noqa: E402

_spec = importlib.util.spec_from_file_location("_edge_fakes", ROOT / "tests" / "test_sw_edge_select.py")
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)
FakeEdge, FakeModel, plate_edges = _fakes.FakeEdge, _fakes.FakeModel, _fakes.plate_edges


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class SlowEdge(FakeEdge):
    """每次读取起点都让假时钟前进 step 秒，模拟很慢的边。"""

    def __init__(self, clock, step, *a, **k):
        super().__init__(*a, **k)
        self._clock, self._step = clock, step

    def GetStartVertex(self):
        self._clock.now += self._step
        return super().GetStartVertex()


def line_edges(n):
    return [FakeEdge((i * 0.01, 0, 0), (i * 0.01 + 0.005, 0, 0)) for i in range(n)]


def test_default_output_keeps_old_keys():
    out = ses.list_model_edges(FakeModel(plate_edges()), include_convexity=False)
    assert out["status"] == "ok" and out["total_edge_count"] == 12 == out["total_edges"]
    assert out["matched_count"] == out["returned_count"] == out["returned"] == 12
    assert out["truncated"] is False and out["next_offset"] is None and out["partial"] is False
    assert out["filter"] == {"axis": "all"}


def test_timeout_returns_partial():
    clock = Clock()
    edges = [SlowEdge(clock, 10.0, (i * 0.01, 0, 0), (i * 0.01 + 0.005, 0, 0)) for i in range(50)]
    out = ses.list_model_edges(FakeModel(edges), timeout_s=35, clock=clock, include_convexity=False)
    assert out["partial"] is True
    assert 0 < out["scanned_edges"] < 50 and out["total_edges"] == 50
    assert out["returned"] == out["scanned_edges"] and "hint" in out


def test_pagination_collects_everything():
    model = FakeModel(line_edges(25))
    seen, offset = [], 0
    while offset is not None:
        out = ses.list_model_edges(model, limit=10, offset=offset, include_convexity=False)
        seen += [e["index"] for e in out["edges"]]
        offset = out["next_offset"]
    assert seen == list(range(25))


def test_bbox_filter():
    # 板料 100x60x6 mm：框住 x<=1mm 的角落，只和 x=0 处的边相交
    out = ses.list_model_edges(FakeModel(plate_edges()), bbox_mm=[-1, -1, -1, 1, 1, 10], include_convexity=False)
    # 与 x、y∈[-1,1] 相交的边：竖直边 0，沿 X 的 4、6，沿 Y 的 8、10
    assert sorted(e["index"] for e in out["edges"]) == [0, 4, 6, 8, 10]
    assert out["filter"]["bbox_mm"] == [-1, -1, -1, 1, 1, 10]


def test_long_edge_crossing_box_is_kept():
    # 两端点都在框外、中段穿过框的长直边
    edges = [FakeEdge((0, 0, 0), (0.2, 0, 0)), FakeEdge((0, 0.1, 0), (0.2, 0.1, 0))]
    out = ses.list_model_edges(FakeModel(edges), bbox_mm=[90, -1, -1, 110, 1, 1], include_convexity=False)
    assert [e["index"] for e in out["edges"]] == [0]


class _ArcCurve:
    """半圆弧：t∈[0,2π] 从 (0,0) 经顶点 (50,50) 到 (100,0)（mm）。"""

    def __init__(self, edge):
        self.edge = edge

    def IsLine(self):
        return False

    def IsCircle(self):
        return True

    def GetLength3(self, a, b):
        return 0.157

    CircleParams = [0.05, 0, 0, 0, 0, 1, 0.05]

    def Evaluate2(self, t, order):
        u = t / (2 * math.pi)
        return [0.05 - 0.05 * math.cos(math.pi * u), 0.05 * math.sin(math.pi * u), 0.0]


class ArcEdge(FakeEdge):
    def GetCurve(self):
        return _ArcCurve(self)


def test_arc_body_crossing_box_is_kept():
    arc = ArcEdge((0, 0, 0), (0.1, 0, 0), is_circle=True, diameter_m=0.1)
    far = FakeEdge((0, 0.3, 0), (0.1, 0.3, 0))
    # 端点和弦中点 (50,0,0) 都在框外，弧顶 (50,50,0) 在框内
    out = ses.list_model_edges(FakeModel([arc, far]), bbox_mm=[40, 40, -1, 60, 60, 1], include_convexity=False)
    assert [e["index"] for e in out["edges"]] == [0]


def test_partial_has_no_next_offset_and_resumes_by_scan_from():
    clock = Clock()
    edges = [SlowEdge(clock, 10.0, (i * 0.01, 0, 0), (i * 0.01 + 0.005, 0, 0)) for i in range(12)]
    model = FakeModel(edges)
    seen, scan_from, rounds = [], 0, 0
    while scan_from is not None and rounds < 20:
        clock.now = 0.0
        out = ses.list_model_edges(model, timeout_s=35, clock=clock, include_convexity=False,
                                   scan_from=scan_from, limit=100)
        assert out["next_offset"] is None
        seen += [e["index"] for e in out["edges"]]
        scan_from = out["next_scan_from"]
        rounds += 1
    assert seen == list(range(12))  # 不重复、不漏


def test_early_stop_marks_lower_bound_and_scan_from_pages():
    model = FakeModel(line_edges(25))
    out = ses.list_model_edges(model, limit=10, include_convexity=False)
    assert out["matched_count"] == 11 and out["matched_count_is_lower_bound"] is True
    assert out["next_offset"] == 10 and out["next_scan_from"] == 10
    nxt = ses.list_model_edges(model, limit=10, scan_from=out["next_scan_from"], include_convexity=False)
    assert [e["index"] for e in nxt["edges"]] == list(range(10, 20))


def test_bbox_invalid():
    with pytest.raises(ValueError):
        ses.list_model_edges(FakeModel(plate_edges()), bbox_mm=[1, 0, 0, 0, 1, 1])


def test_many_edges_unfiltered_returns_summary_only():
    out = ses.list_model_edges(FakeModel(line_edges(30)), max_unfiltered_edges=10)
    assert out["summary_only"] is True and out["edges"] == [] and out["total_edges"] == 30
    assert out["bodies"][0]["edge_count"] == 30 and "hint" in out


def test_many_edges_with_filter_is_listed():
    out = ses.list_model_edges(FakeModel(line_edges(30)), axis="x", max_unfiltered_edges=10, limit=5,
                               include_convexity=False)
    assert "summary_only" not in out and out["returned"] == 5 and out["next_offset"] == 5


class Surface:
    def __init__(self, kind):
        self.kind = kind

    def IsPlane(self):
        return self.kind == "planar"

    def IsCylinder(self):
        return self.kind == "cylindrical"


class Face:
    def __init__(self, kind):
        self._s = Surface(kind)

    def GetSurface(self):
        return self._s


def test_face_filter():
    edges = line_edges(4)
    for i, e in enumerate(edges):
        kind = "cylindrical" if i % 2 else "planar"
        e.GetTwoAdjacentFaces2 = (lambda k=kind: [Face(k), Face("planar")])
    out = ses.list_model_edges(FakeModel(edges), face_type="cylindrical", include_convexity=False)
    assert [e["index"] for e in out["edges"]] == [1, 3]


def test_face_filter_unknown_type():
    with pytest.raises(ValueError):
        ses.list_model_edges(FakeModel(plate_edges()), face_type="nurbs")


class _ReversedLineCurve:
    """SW 2024 真机现象：Sense 为 True，参数区间却是取反的 [-L, 0]，Evaluate2(t) = 起点 + t·方向。"""

    def __init__(self, edge):
        self.edge = edge

    def IsLine(self):
        return True

    def IsCircle(self):
        return False

    def Evaluate2(self, t, order):
        a, b = self.edge._start, self.edge._end
        length = math.dist(a, b)
        return [a[i] + t * (b[i] - a[i]) / length for i in range(3)]


class ReversedParamEdge(FakeEdge):
    def GetCurve(self):
        return _ReversedLineCurve(self)

    def GetCurveParams2(self):
        params = super().GetCurveParams2()
        params[6:8] = [-math.dist(self._start, self._end), 0.0]
        return params


def test_long_edge_with_negated_param_range_is_kept():
    # 真机 b86：y=200 的上边线 (300,200)→(-300,200)，参数 [-0.6, 0]；框住它的中段应选中
    edge = ReversedParamEdge((0.3, 0.2, 0), (-0.3, 0.2, 0))
    far = ReversedParamEdge((0.3, -0.2, 0), (-0.3, -0.2, 0))
    out = ses.list_model_edges(FakeModel([edge, far]), bbox_mm=[-5, 195, -1, 5, 205, 1], include_convexity=False)
    assert [e["index"] for e in out["edges"]] == [0]
    bounds = ses._edge_bounds_mm(edge)
    assert bounds[0] < -299 and bounds[3] > 299 and bounds[1] > 190 and bounds[4] < 210


def test_list_output_carries_length_and_mid_sources():
    # #83：list_edges 的每条边要带 length_source / mid_point_source，调用方才能分出弦长近似
    out = ses.list_model_edges(FakeModel(plate_edges()), include_convexity=False)
    for edge in out["edges"]:
        assert "length_source" in edge and "mid_point_source" in edge
    assert out["edges"][0]["mid_point_source"] in ("curve", "chord")
