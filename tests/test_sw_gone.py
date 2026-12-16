"""逐项读取中途 SolidWorks 没了要整体报错（issue #98），用假 COM。"""
from pathlib import Path
import importlib.util
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.sw_edge_select as ses  # noqa: E402
from scripts import sw_com_errors, sw_feature_tree  # noqa: E402

_spec = importlib.util.spec_from_file_location("_edge_fakes", ROOT / "tests" / "test_sw_edge_select.py")
_fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fakes)
FakeEdge, FakeModel = _fakes.FakeEdge, _fakes.FakeModel
# 按 sw_edge_select 实际用的那个类断言（导入方式不同时类对象不是同一个）
SwGoneError = ses.ReadGuard.failed.__globals__["SwGoneError"]


class ComError(Exception):
    def __init__(self, hresult):
        super().__init__(hresult)
        self.hresult = hresult


class Model(FakeModel):
    """dead=True 之后读实体抛 AttributeError，和真机上进程被杀后的表现一样。"""

    dead = False

    def GetBodies2(self, *args):
        if self.dead:
            raise AttributeError("GetBodies2")
        return super().GetBodies2(*args)


def edges_failing(n, bad, model_holder=None, error=None):
    """n 条直边，序号在 bad 里的边读相邻面时抛 error；给了 model_holder 就顺便让模型死掉。"""
    out = []
    for i in range(n):
        edge = FakeEdge((i * 0.01, 0, 0), (i * 0.01 + 0.005, 0, 0))

        def faces(i=i):
            if i in bad:
                if model_holder:
                    model_holder[0].dead = True
                raise error or AttributeError("GetEdges.GetTwoAdjacentFaces2")
            return []

        edge.GetTwoAdjacentFaces2 = faces
        out.append(edge)
    return out


def run(model):
    return ses.list_model_edges(model, face_type="cylindrical", include_convexity=False)


@pytest.mark.parametrize("hresult", [-2147023174, -2147023170, -2147417848])  # 0x800706BA / BE / 0x80010108
def test_rpc_error_stops_scan(hresult):
    with pytest.raises(SwGoneError) as info:
        run(Model(edges_failing(50, {5}, error=ComError(hresult))))
    assert info.value.code == "SW_PROCESS_GONE" and info.value.details["scanned"] == 6
    assert info.value.details["error"].startswith("ComError")
    assert f"hresult 0x{hresult & 0xFFFFFFFF:08X}" in info.value.details["error"]


@pytest.mark.parametrize("dies_at", [5, 49])  # 49：最后一条才死
def test_process_gone_without_hresult(dies_at):
    holder = []
    model = Model(edges_failing(50, set(range(dies_at, 50)), holder))
    holder.append(model)
    with pytest.raises(SwGoneError) as info:
        run(model)
    assert info.value.details["scanned"] == dies_at + 1
    # 读项和探测各自的异常都带出来，便于在真机上看进程被杀后的报错形态
    assert info.value.details["error"] == "AttributeError: GetEdges.GetTwoAdjacentFaces2"
    assert info.value.details["probe_error"] == "AttributeError: GetBodies2"


def test_consecutive_failures_stop_scan():
    limit = sw_com_errors.MAX_CONSECUTIVE_FAILURES
    with pytest.raises(SwGoneError):
        run(Model(edges_failing(50, set(range(3, 3 + limit)))))


def test_occasional_failures_still_ok():
    out = run(Model(edges_failing(50, set(range(0, 50, 2)))))
    assert out["status"] == "ok" and out["errors"]


def test_describe_edge_failures_after_death():
    holder = []

    class DeadEdge(FakeEdge):
        def GetCurve(self):
            holder[0].dead = True
            raise AttributeError("GetCurve")

    model = Model([DeadEdge((0, 0, 0), (0.01, 0, 0))])
    holder.append(model)
    with pytest.raises(SwGoneError):
        ses.list_model_edges(model, include_convexity=False)


def test_feature_tree_death_is_not_end_of_tree():
    class Feature:
        Name = "f"

        def GetTypeName2(self):
            return "Extrusion"

    class Tree:
        reads = 0

        @property
        def FirstFeature(self):
            self.reads += 1
            if self.reads > 1:
                raise AttributeError("FirstFeature")
            return Feature()  # 没有 GetNextFeature，相当于进程没了读不到下一个

    with pytest.raises(sw_feature_tree.ReadGuard.check.__globals__["SwGoneError"]):
        sw_feature_tree.read_features_and_sketches(Tree(), ["features"], 10, sw_feature_tree.FeatureTreeOps())
