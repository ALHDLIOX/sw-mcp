"""list_model_edges（分页、超时、bbox/face 过滤、汇总）离线测试，用假 COM。"""
from pathlib import Path
import importlib.util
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
    # 板料 100x60x6 mm：只框住 x<=1mm 的角落
    out = ses.list_model_edges(FakeModel(plate_edges()), bbox_mm=[-1, -1, -1, 1, 1, 10], include_convexity=False)
    # 含 (0,0) 角上的 3 条边的端点，及落在 x=0 面上的其他边的端点
    assert 0 < out["returned"] < 12
    for e in out["edges"]:
        assert e["mid_point_mm"][0] <= 50.5  # 都在靠近原点一侧
    assert out["filter"]["bbox_mm"] == [-1, -1, -1, 1, 1, 10]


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
