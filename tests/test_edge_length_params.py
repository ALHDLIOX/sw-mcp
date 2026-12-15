"""棱长不依赖 GetCurveParams2 的 t0/t1（#38）：假曲线参数空间整体偏移，长度仍应正确。"""
import math
import struct
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def _stub_sw_connect(monkeypatch):
    """sw_edge_select 顶部会导入 sw_connect（Mac 上会去装 pywin32），换成桩。"""
    import scripts  # noqa: F401  单独跑本文件时也要先把 scripts 包导入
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

    def GetClosestPointOn(self, x, y, z):
        """棱上离 (x,y,z) 最近的点：在 [a0, a1] 弧上投影，超出取端点。"""
        c = self.curve
        ang = math.atan2(y, x) % (2 * math.pi)
        a0, a1 = c.a0 % (2 * math.pi), c.a1 % (2 * math.pi)
        inside = (a0 <= ang <= a1) if a0 <= a1 else (ang >= a0 or ang <= a1)
        if inside:
            return list(c._pt(ang))
        return list(min((c._pt(a0), c._pt(a1)), key=lambda q: math.dist(q, (x, y, z))))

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
    c.GetEndParams = lambda: (_ for _ in ()).throw(RuntimeError("非周期曲线，取不到"))
    e0 = Edge(c, c._pt(0.0), c._pt(math.pi / 2))
    e0.GetClosestPointOn = lambda x, y, z: (_ for _ in ()).throw(RuntimeError("不可用"))
    a, b = c._pt(0.0), c._pt(math.pi / 2)
    d = _edge_select().describe_edge(e0)
    assert d["length_source"] == "reverse_evaluate"
    assert d["mid_point_mm"] == pytest.approx([(a[i] + b[i]) * 500 for i in range(3)])


def _seam_edge(a0, a1, r=0.05):
    c = ArcCurve(r, a0, a1)
    return c, Edge(c, c._pt(a0), c._pt(a1))


def test_arc_crossing_parameter_seam_uses_short_arc():
    """审查复现：r=50 mm、-45°→45° 的圆弧跨参数接缝，真长 78.54 mm，不能算成补弧 235.62。"""
    r = 0.05
    c, e = _seam_edge(-math.pi / 4, math.pi / 4, r)
    d = _edge_select().describe_edge(e)
    assert d["length_mm"] == pytest.approx(r * math.pi / 2 * 1000, rel=1e-6)
    assert d["length_source"] == "reverse_evaluate"
    assert d["mid_point_mm"] == pytest.approx([r * 1000, 0.0, 0.0], abs=1e-3)
    assert d["mid_point_source"] == "curve"
    assert not d["errors"]


def test_arc_ending_on_seam():
    """终点落在接缝上：ReverseEvaluate 返回 0 而不是整圈，仍取棱所在的那段。"""
    r = 0.05
    c, e = _seam_edge(math.pi * 1.5, 2 * math.pi, r)
    d = _edge_select().describe_edge(e)
    assert d["length_mm"] == pytest.approx(r * math.pi / 2 * 1000, rel=1e-6)
    assert d["mid_point_mm"] == pytest.approx(
        [r * math.cos(math.pi * 1.75) * 1000, r * math.sin(math.pi * 1.75) * 1000, 0.0], abs=1e-3)


def test_periodic_arc_without_on_edge_check_falls_back_and_warns():
    """周期曲线又无法确认中点在棱上：不猜，退回弦长并在 errors 里说明。"""
    c, e = _seam_edge(-math.pi / 4, math.pi / 4)
    e.GetClosestPointOn = lambda x, y, z: (_ for _ in ()).throw(RuntimeError("x"))
    d = _edge_select().describe_edge(e)
    assert d["length_source"] == "chord_fallback"
    assert any("chord_fallback" in err for err in d["errors"])


def test_chord_fallback_on_curve_is_reported_in_errors():
    c = ArcCurve(0.05, 0.0, math.pi / 2, reverse_fails=True)
    d = _edge_select().describe_edge(Edge(c, c._pt(0.0), c._pt(math.pi / 2)))
    assert d["length_source"] == "chord_fallback"
    assert d["mid_point_source"] == "chord"
    assert any("chord_fallback" in err for err in d["errors"])


def test_end_params_byref_layout_with_return_value():
    from scripts import sw_edge_select as m
    class C:
        GetEndParams = staticmethod(lambda: (True, 1.0, 5.0, False, True))
    assert m._curve_end_params(C()) == (1.0, 5.0, True)


# ---- 第二轮审查：两个 COM 前提不成立时不能静默给出补弧 ----

R = 0.05
TRUE_MM = R * math.pi / 2 * 1000  # 78.54 mm


def _circle_seam_edge(**kw):
    c = ArcCurve(R, -math.pi / 4, math.pi / 4, circle=True, **kw)
    return c, Edge(c, c._pt(-math.pi / 4), c._pt(math.pi / 4))


def _unavailable(*a):
    raise RuntimeError("不可用")


def test_circle_arc_does_not_need_get_end_params():
    """GetEndParams 读不到：圆照样用 2πr 和圆心对称点选对弧，不再静默给 235.62。"""
    c, e = _circle_seam_edge()
    c.GetEndParams = _unavailable
    d = _edge_select().describe_edge(e)
    assert d["length_mm"] == pytest.approx(TRUE_MM, rel=1e-6)
    assert d["mid_point_mm"] == pytest.approx([R * 1000, 0.0, 0.0], abs=1e-3)
    assert not d["errors"]


def test_non_circle_without_end_params_and_wrong_direct_arc_falls_back():
    """非圆、GetEndParams 读不到、直接段中点不在棱上：退回弦长并报错，不给补弧。"""
    c = ArcCurve(R, -math.pi / 4, math.pi / 4)
    c.GetEndParams = _unavailable
    e = Edge(c, c._pt(-math.pi / 4), c._pt(math.pi / 4))
    d = _edge_select().describe_edge(e)
    assert d["length_source"] == "chord_fallback"
    assert d["length_mm"] == pytest.approx(math.dist(e.start, e.end) * 1000)
    assert any("chord_fallback" in err for err in d["errors"])


def test_get_closest_point_on_projecting_to_whole_curve_does_not_pick_first():
    """GetClosestPointOn 投到整条圆而不是棱：两段都判在棱上，不取第一个（补弧），退回弦长并报错。"""
    c, e = _circle_seam_edge()
    e.GetClosestPointOn = lambda x, y, z: list(c._pt(math.atan2(y, x)))
    d = _edge_select().describe_edge(e)
    assert d["length_source"] == "chord_fallback"
    assert d["length_mm"] != pytest.approx(2 * math.pi * R * 1000 - TRUE_MM)
    assert any("chord_fallback" in err for err in d["errors"])


def test_edge_own_interval_selects_arc_when_closest_point_unavailable():
    """GetClosestPointOn 不可用：用棱自身参数区间的中点（Evaluate2）选弧。"""
    c, e = _circle_seam_edge()
    e.GetClosestPointOn = _unavailable
    # 棱自身区间在曲线参数里有序且跨过一个接缝：OFFSET + r*[-pi/4, pi/4]
    e.GetCurveParams2 = lambda: [*e.start, *e.end, OFFSET + R * -math.pi / 4, OFFSET + R * math.pi / 4,
                                 0.0, 0.0, 0.0]
    d = _edge_select().describe_edge(e)
    assert d["length_mm"] == pytest.approx(TRUE_MM, rel=1e-6)
    assert d["mid_point_mm"] == pytest.approx([R * 1000, 0.0, 0.0], abs=1e-3)


def test_nothing_can_decide_falls_back_with_error():
    c, e = _circle_seam_edge()
    e.GetClosestPointOn = _unavailable
    d = _edge_select().describe_edge(e)  # 区间是垃圾值 (0,1)，无结论
    assert d["length_source"] == "chord_fallback" and d["errors"]
