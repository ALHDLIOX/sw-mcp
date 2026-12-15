"""棱长不依赖 GetCurveParams2 的 t0/t1（#38）：假曲线参数空间整体偏移，长度仍应正确。"""
import math
import struct
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def _stub_sw_connect(monkeypatch):
    """sw_edge_select 顶部会导入 sw_connect（Mac 上会去装 pywin32），换成桩。"""
    stub = types.ModuleType("scripts.sw_connect")
    stub.get_com_member = _gm
    stub.create_empty_dispatch_variant = lambda: None
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", stub)
    monkeypatch.setattr(sys.modules["scripts"], "sw_connect", stub, raising=False)
    monkeypatch.delitem(sys.modules, "scripts.sw_edge_select", raising=False)


def _gm(obj, name, *args):
    value = getattr(obj, name)
    return value(*args) if callable(value) else value


def _edge_select():
    import scripts.sw_edge_select as module
    return module


OFFSET = 10.0  # 曲线参数空间相对 GetCurveParams2 区间的偏移


class ArcCurve:
    """半径 r、圆心在原点的圆弧，参数是弧长 + OFFSET（米）。"""

    def __init__(self, r, a0, a1, reverse_fails=False, circle=False, reverse_ok=True):
        self.r, self.a0, self.a1 = r, a0, a1
        self.reverse_fails, self.circle = reverse_fails, circle
        self.IsLine = False
        self.IsCircle = circle

    def _pt(self, ang):
        return (self.r * math.cos(ang), self.r * math.sin(ang), 0.0)

    def ReverseEvaluate(self, x, y, z):
        if self.reverse_fails:
            raise RuntimeError("fail")
        return OFFSET + self.r * (math.atan2(y, x) % (2 * math.pi))

    def GetLength3(self, a, b):
        return b - a

    def Evaluate2(self, t, n):
        return self._pt((t - OFFSET) / self.r)

    CircleParams = property(lambda self: [0, 0, 0, 0, 0, 1, self.r])

    def GetEndParams(self):
        return [OFFSET, OFFSET + 2 * math.pi * self.r, True, True]


class Vertex:
    def __init__(self, p):
        self.p = p

    def GetPoint(self):
        return list(self.p)


class Edge:
    def __init__(self, curve, start, end):
        self.curve, self.start, self.end = curve, start, end

    def GetCurve(self):
        return self.curve

    def GetStartVertex(self):
        return Vertex(self.start)

    def GetEndVertex(self):
        return Vertex(self.end)

    def GetCurveParams2(self):  # t0/t1 故意对不上曲线参数空间
        return [*self.start, *self.end, 0.0, 1.0, 0.0, 0.0, struct.unpack("<d", struct.pack("<ii", 0, 1))[0]]


def test_length_with_offset_parameter_space():
    r = 0.05
    c = ArcCurve(r, 0.0, math.pi / 2)
    e = Edge(c, c._pt(0.0), c._pt(math.pi / 2))
    d = _edge_select().describe_edge(e)
    assert d["length_mm"] == pytest.approx(r * math.pi / 2 * 1000, rel=1e-6)
    assert d["length_source"] == "reverse_evaluate"
    # 中点取曲线上的弧中点，而不是弦中点
    assert d["mid_point_mm"] == pytest.approx([r * math.cos(math.pi / 4) * 1000, r * math.sin(math.pi / 4) * 1000, 0.0], abs=1e-3)
    assert not d["errors"]


def test_closed_circle_uses_two_pi_r():
    c = ArcCurve(0.0033, 0, 0, circle=True)
    p = c._pt(0.0)
    d = _edge_select().describe_edge(Edge(c, p, p))
    assert d["length_mm"] == pytest.approx(2 * math.pi * 3.3, rel=1e-6)
    assert d["length_source"] == "circle"


def test_closed_non_circle_uses_curve_params():
    c = ArcCurve(0.02, 0, 0)  # 非圆标记，仍是整圈
    p = c._pt(0.0)
    d = _edge_select().describe_edge(Edge(c, p, p))
    assert d["length_mm"] == pytest.approx(2 * math.pi * 20, rel=1e-6)
    assert d["length_source"] == "curve_span"


def test_closed_non_circle_without_end_params_reports_error():
    c = ArcCurve(0.02, 0, 0)
    c.GetEndParams = lambda: (_ for _ in ()).throw(RuntimeError("Parameter not optional"))
    p = c._pt(0.0)
    d = _edge_select().describe_edge(Edge(c, p, p))
    assert d["length_mm"] is None and d["errors"]


def test_reverse_evaluate_failure_falls_back_to_chord():
    r = 0.05
    c = ArcCurve(r, 0.0, math.pi / 2, reverse_fails=True)
    a, b = c._pt(0.0), c._pt(math.pi / 2)
    d = _edge_select().describe_edge(Edge(c, a, b))
    assert d["length_mm"] == pytest.approx(math.dist(a, b) * 1000, rel=1e-6)
    assert d["length_source"] == "chord_fallback"
    assert d["mid_point_mm"] == pytest.approx([(a[i] + b[i]) * 500 for i in range(3)])


def test_implausible_length_falls_back_to_chord():
    """ReverseEvaluate 给出的区间比弦还短（参数落错）时退回弦长。"""
    c = ArcCurve(0.05, 0.0, math.pi / 2)
    c.GetLength3 = lambda a, b: 0.001
    a, b = c._pt(0.0), c._pt(math.pi / 2)
    d = _edge_select().describe_edge(Edge(c, a, b))
    assert d["length_source"] == "chord_fallback"


def test_implausible_midpoint_keeps_length_but_uses_chord_mid():
    c = ArcCurve(0.05, 0.0, math.pi / 2)
    c.Evaluate2 = lambda t, n: (5.0, 5.0, 5.0)  # 离端点远得离谱
    a, b = c._pt(0.0), c._pt(math.pi / 2)
    d = _edge_select().describe_edge(Edge(c, a, b))
    assert d["length_source"] == "reverse_evaluate"
    assert d["mid_point_mm"] == pytest.approx([(a[i] + b[i]) * 500 for i in range(3)])
