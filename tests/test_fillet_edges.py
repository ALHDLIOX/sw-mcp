import struct

import pytest

from scripts.fillet_edges import (FilletRollbackError, _volume, enumerate_intersection_edges,
                                  fillet_edge_groups, fillet_selected, select_edges)


@pytest.fixture(autouse=True)
def _stub_sw_connect(monkeypatch):
    """sw_edge_select 顶部会导入 sw_connect（缺 pywin32 时会尝试安装），测试里换成桩，用真实的 _curve_span。"""
    import sys
    import types
    stub = types.ModuleType("scripts.sw_connect")
    stub.get_com_member = gm
    stub.create_empty_dispatch_variant = lambda: None
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", stub)
    monkeypatch.setattr(sys.modules["scripts"], "sw_connect", stub, raising=False)
    monkeypatch.delitem(sys.modules, "scripts.sw_edge_select", raising=False)


def gm(obj, name, *args):
    v = getattr(obj, name)
    return v(*args) if callable(v) else v


class Curve:
    def __init__(self, mid):
        self.mid = mid

    def Evaluate(self, t):
        return tuple(v / 1000 for v in self.mid)


class Surface:
    def __init__(self, d, axis):
        self.IsCylinder = True
        self.CylinderParams = (0, 0, 0) + axis + (d / 2000,)


class Face:
    def __init__(self, d, axis, plane=False):
        self.surface = Surface(d, axis)
        if plane:
            self.surface.IsCylinder = False
        self.edges = []

    def GetSurface(self):
        return self.surface

    def GetEdges(self):
        return list(self.edges)


class Edge:
    def __init__(self, mid, f1, f2):
        self.mid, self.faces = mid, (f1, f2)
        f1.edges.append(self)
        f2.edges.append(self)

    def GetTwoAdjacentFaces2(self):
        return self.faces

    def GetCurveParams2(self):
        """起点、终点（m）、参数区间、3 个打包值；起终点关于 mid 对称，弦中点就是 mid。"""
        sense = struct.unpack("<d", struct.pack("<ii", 0, 1))[0]
        start = tuple((v - 0.5) / 1000 for v in self.mid)
        end = tuple((v + 0.5) / 1000 for v in self.mid)
        return start + end + (0.0, 1.0, 0.0, 0.0, sense)

    def GetCurve(self):
        return Curve(self.mid)

    def Select4(self, append, data):
        self.part.selected.append(self.mid)


class Body:
    def __init__(self, faces):
        self.faces = faces

    def GetFaces(self):
        return self.faces

    def GetEdges(self):
        out = []
        for f in self.faces:
            out += [e for e in f.edges if e not in out]
        return out


class Part:
    def __init__(self, bodies):
        self.bodies = bodies
        self.selected = []
        self.FeatureManager = type("FM", (), {"EnableFeatureTree": True})()

    def GetBodies2(self, a, b):
        return self.bodies


def build(diam_pairs):
    """diam_pairs: [(mid, d1, axis1, d2, axis2)]，每条棱一对面。"""
    faces, edges = [], []
    for mid, d1, a1, d2, a2 in diam_pairs:
        f1, f2 = Face(d1, a1), Face(d2, a2)
        faces += [f1, f2]
        edges.append(Edge(mid, f1, f2))
    return Part([Body(faces)]), edges


X, Y, Z = (1, 0, 0), (0, 1, 0), (0, 0, 1)


def test_enumerate_dedup_and_filters():
    part, edges = build([
        ((1.0, 2.0, 3.0), 19, X, 15.748, Y),      # 两个面各取一次，只算一条
        ((4.0, 5.0, 6.0), 19, X, 19, X),          # 同向：不算
        ((7.0, 8.0, 9.0), 19, X, 25, Y),          # 另一侧非目标直径：不算
        ((1.3, 2.0, 3.0), 39.878, Z, 19, Y),
    ])
    out = enumerate_intersection_edges(part, (15.748, 19, 39.878), get_member=gm)
    keys = [k for _e, k in out]
    assert len(keys) == len(set(keys)) == 2
    assert (1.0, 2.0, 3.0) in keys and (4.0, 5.0, 6.0) not in keys and (7.0, 8.0, 9.0) not in keys


def test_enumerate_matches_all_edges_scan_and_keeps_colliding_mids():
    """12-11 真机：42 条相贯棱只有 28 个不同的“中点”，按中点去重会把不同的棱并掉。
    现在按 GetCurveParams2（端点、参数区间）认棱，和遍历全部棱的旧判据结果一致。"""
    from scripts.fillet_edges import enumerate_by_all_edges
    part, edges = build([
        ((1.0, 2.0, 3.0), 19, X, 15.748, Y),
        ((4.0, 5.0, 6.0), 19, X, 19, X),          # 同向：不算
        ((7.0, 8.0, 9.0), 19, X, 25, Y),          # 另一侧非目标直径：不算
    ])
    f1, f2 = Face(19, X), Face(19, Z)
    part.bodies[0].faces += [f1, f2]
    e1, e2 = Edge((10.0, 0.0, 0.0), f1, f2), Edge((20.0, 0.0, 0.0), f1, f2)
    e2.GetCurveParams2 = lambda: (0.01, 0, 0.001, 0.01, 0, -0.001, 0.0, 1.0, 0.0, 0.0, 0.0)
    e1.GetCurveParams2 = lambda: (0.01, 0.001, 0, 0.01, -0.001, 0, 0.0, 1.0, 0.0, 0.0, 0.0)   # 弦中点相同
    seam = Edge((30.0, 0.0, 0.0), f1, f1)                    # 同一个面上的缝线：不算
    new = enumerate_intersection_edges(part, (15.748, 19, 39.878), get_member=gm)
    old = enumerate_by_all_edges(part, (15.748, 19, 39.878), get_member=gm)
    assert {id(e) for e, _k in new} == {id(edges[0]), id(e1), id(e2)}
    assert {id(e) for e, _k in old} == {id(e) for e, _k in new}
    assert seam not in [e for e, _k in new]


def test_enumerate_identical_params_falls_back_to_adjacent_faces():
    """少见：两条不同的棱 GetCurveParams2 完全相同、配不了对：逐条按相邻两面判断，两条都要，key 不撞。"""
    f1, f2 = Face(19, X), Face(19, Y)
    a, b = Edge((1.0, 0.0, 0.0), f1, f2), Edge((2.0, 0.0, 0.0), f1, f2)
    b.GetCurveParams2 = a.GetCurveParams2
    out = enumerate_intersection_edges(Part([Body([f1, f2])]), (19,), get_member=gm, with_mid=True)
    assert {id(e) for e, _k, _m in out} == {id(a), id(b)}
    assert len({k for _e, k, _m in out}) == 2


def test_edge_ref_point_is_chord_mid_from_curve_params():
    """参考点取 GetCurveParams2 的起终点连线中点，不调 GetCurve（真机上曲线参数对不上）。"""
    from scripts.fillet_edges import _edge_mid_mm
    f1, f2 = Face(19, X), Face(19, Y)
    e = Edge((1.0, 2.0, 3.0), f1, f2)
    e.GetCurve = None                                      # 调了就报错
    assert _edge_mid_mm(e, gm) == pytest.approx((1.0, 2.0, 3.0))


class Feat:
    Name = ""


def run(part, keys, bad, **kw):
    """bad: 含这些 key 之一的组倒角失败。select_fn 返回 len(keys)。"""
    cur = {}
    log = []

    def select_fn(p, ks, edges=None, **kw):
        cur["ks"] = list(ks)
        return len(ks)

    def fillet_fn(p, r):
        log.append(list(cur["ks"]))
        return None if set(cur["ks"]) & set(bad) else Feat()

    res = fillet_edge_groups(part, keys, kw.pop("radii", (2.0,)), fillet_fn=fillet_fn,
                             select_fn=select_fn, say=lambda *a: None, **kw)
    return res, log


def test_bisect_records_single_failures():
    keys = [(float(i), 0.0, 0.0) for i in range(42)]
    part = Part([])
    # 倒成功后棱“消失”：枚举返回尚未倒掉的
    done = set()
    res, log = run(part, keys, bad=[keys[5]], enumerate_fn=lambda p: [(object(), k) for k in keys if k != keys[5] and k not in done] + [(object(), keys[5])])
    assert res["failed"][2.0] == [keys[5]]
    assert log[0] == keys                       # 先整组试
    assert res["features"] >= 2
    assert [keys[5]] in log                     # 拆到单条


def test_selection_count_mismatch_re_enumerates():
    keys = [(1.0, 0, 0), (2.0, 0, 0)]
    part = Part([])
    calls = {"enum": 0, "obj": 0}
    edge_objs = {k: object() for k in keys}

    feats = []

    def enum(p):
        calls["enum"] += 1
        return [] if feats else [(edge_objs[k], k) for k in keys]   # 倒成功后棱就没了

    def select_fn(p, ks, edges=None, **kw):
        if edges is None:
            return 0                            # 按坐标选不中
        calls["obj"] += 1
        return len(ks)

    def fillet_fn(p, r):
        feats.append(Feat())
        return feats[-1]

    res = fillet_edge_groups(part, keys, (2.0,), enumerate_fn=enum, select_fn=select_fn,
                             fillet_fn=fillet_fn, say=lambda *a: None, rounds=1)
    assert calls["obj"] == 1 and res["features"] == 1 and res["remaining"] == 0
    assert calls["enum"] >= 1


def test_feature_tree_restored_on_exception():
    part = Part([])

    def boom(p, ks, edges=None, **kw):
        raise RuntimeError("x")

    try:
        fillet_edge_groups(part, [(1.0, 0, 0)], (2.0,), enumerate_fn=lambda p: [],
                           select_fn=boom, fillet_fn=lambda p, r: None, say=lambda *a: None)
    except RuntimeError:
        pass
    assert part.FeatureManager.EnableFeatureTree is True


def test_feature_name_and_tree_off_during():
    part = Part([])
    seen = []
    feats = []

    def fillet_fn(p, r):
        seen.append(p.FeatureManager.EnableFeatureTree)
        f = Feat()
        feats.append(f)
        return f

    res = fillet_edge_groups(part, [(1.0, 0, 0)], (2.0,), enumerate_fn=lambda p: [],
                             edges={(1.0, 0, 0): object()}, alive_fn=lambda e, m: True,
                             select_fn=lambda p, ks, edges=None, **kw: len(ks), fillet_fn=fillet_fn,
                             say=lambda *a: None)
    assert seen == [False] and feats[0].Name == "圆角_相贯棱_R2_01"
    assert res["remaining"] == 0


def test_small_volume_change_still_succeeds():
    vols = iter([1.0e-3, 1.0e-3 - 0.05e-9])      # m³，只变 0.05 mm³

    class FM:
        def FeatureFillet(self, *a):
            return Feat()

    part = Part([object()])
    part.FeatureManager = FM()
    assert fillet_selected(part, 2.0, volume_fn=lambda p: next(vols), get_member=gm) is not None


def test_tree_originally_off_stays_off():
    part = Part([])
    part.FeatureManager.EnableFeatureTree = False
    fillet_edge_groups(part, [(1.0, 0, 0)], (2.0,), enumerate_fn=lambda p: [],
                       select_fn=lambda p, ks, edges=None, **kw: len(ks),
                       fillet_fn=lambda p, r: Feat(), say=lambda *a: None)
    assert part.FeatureManager.EnableFeatureTree is False


class SelMgr:
    def __init__(self, picked):
        self.picked = picked

    def GetSelectedObjectCount2(self, mark):
        return len(self.picked)

    def GetSelectedObject6(self, i, mark):
        return self.picked[i - 1]


class SelPart(Part):
    def __init__(self, picked):
        super().__init__([])
        self.SelectionManager = SelMgr(picked)
        self.Extension = type("E", (), {"SelectByID2": lambda *a: True})()

    def ClearSelection2(self, x):
        pass


def test_equal_count_wrong_edge_detected():
    f1, f2 = Face(19, X), Face(19, Y)
    wrong = Edge((9.0, 9.0, 9.0), f1, f2)
    part = SelPart([wrong])
    n = select_edges(part, [(1.0, 2.0, 3.0)], mids={(1.0, 2.0, 3.0): (1.02, 2.0, 3.0)},
                     nodisp=lambda: None, get_member=gm)
    assert n == -1
    right = Edge((1.02, 2.0, 3.0), f1, f2)
    part = SelPart([right])
    assert select_edges(part, [(1.0, 2.0, 3.0)], mids={(1.0, 2.0, 3.0): (1.02, 2.0, 3.0)},
                        nodisp=lambda: None, get_member=gm) == 1


class FF(Feat):
    def __init__(self, sel_ok=True):
        self.sel_ok = sel_ok

    def Select2(self, a, b):
        return self.sel_ok


class FPart(Part):
    def __init__(self, bodies, feat, delete_ok=True):
        super().__init__(bodies)
        self.deleted = False
        feature = feat
        self.FeatureManager = type("FM", (), {"EnableFeatureTree": True,
                                              "FeatureFillet": lambda *a: feature})()
        part = self

        class Ext:
            def DeleteSelection2(self, o):
                part.deleted = True
                return delete_ok
        self.Extension = Ext()

    def ClearSelection2(self, x):
        pass


def test_rollback_failure_stops():
    for feat, delete_ok in ((FF(sel_ok=False), True), (FF(), False)):
        part = FPart([object()], feat, delete_ok)
        with pytest.raises(FilletRollbackError):
            fillet_selected(part, 2.0, volume_fn=lambda p: 1.0, get_member=gm)
    # 经 fillet_edge_groups 时也不继续二分
    calls = []
    part = FPart([object()], FF(), delete_ok=False)

    def fn(p, r):
        calls.append(1)
        return fillet_selected(p, r, volume_fn=lambda q: 1.0, get_member=gm)

    with pytest.raises(FilletRollbackError):
        fillet_edge_groups(part, [(1.0, 0, 0), (2.0, 0, 0)], (2.0,), enumerate_fn=lambda p: [],
                           edges={(1.0, 0, 0): object(), (2.0, 0, 0): object()}, alive_fn=lambda e, m: True,
                           select_fn=lambda p, ks, edges=None, **kw: len(ks), fillet_fn=fn,
                           say=lambda *a: None)
    assert len(calls) == 1 and part.FeatureManager.EnableFeatureTree is True


def test_multi_body_part_keeps_valid_feature():
    vols = iter([1.0, 0.9])
    part = FPart([object(), object()], FF())
    f = fillet_selected(part, 2.0, volume_fn=lambda p: next(vols), get_member=gm)
    assert f is not None and not part.deleted


def test_same_cell_wrong_edge_detected():
    f1, f2 = Face(19, X), Face(19, Y)
    key = (1.0, 2.0, 3.0)
    part = SelPart([Edge((1.04, 2.0, 3.0), f1, f2)])      # 同一 0.1 格，但差 0.03 mm
    assert select_edges(part, [key], mids={key: (1.01, 2.0, 3.0)}, nodisp=lambda: None,
                        get_member=gm) == -1


def test_tree_setter_raises_still_restored():
    class FM:
        _v = True

        @property
        def EnableFeatureTree(self):
            return self._v

        @EnableFeatureTree.setter
        def EnableFeatureTree(self, v):
            if v is False:
                self._v = False
                raise RuntimeError("setter")
            self._v = v

    part = Part([])
    part.FeatureManager = FM()
    fillet_edge_groups(part, [(1.0, 0, 0)], (2.0,), enumerate_fn=lambda p: [],
                       select_fn=lambda p, ks, edges=None, **kw: len(ks),
                       fillet_fn=lambda p, r: Feat(), say=lambda *a: None)
    assert part.FeatureManager.EnableFeatureTree is True


def test_rollback_call_raises_wrapped():
    part = FPart([object()], FF())

    def boom(o):
        raise OSError("com")
    part.Extension.DeleteSelection2 = boom
    with pytest.raises(FilletRollbackError) as ei:
        fillet_selected(part, 2.0, volume_fn=lambda p: 1.0, get_member=gm)
    assert isinstance(ei.value.__cause__, OSError)


def test_volume_reads_property_form_mass_property():
    """pywin32 动态绑定下 CreateMassProperty 是属性（不可调用），直接 () 会 Member not found。"""
    class Ext:
        CreateMassProperty = type("MP", (), {"Volume": 2.5e-6})()      # 属性：不可调用

    class P:
        Extension = Ext()

    assert _volume(P(), gm) == 2.5e-6
    assert _volume(P()) == 2.5e-6                                      # 默认取 get_com_member

    class Ext2:
        def CreateMassProperty(self):                                  # 方法形态也要能用
            return type("MP", (), {"Volume": 1.0e-6})()

    class P2:
        Extension = Ext2()

    assert _volume(P2(), gm) == 1.0e-6


def test_cached_edges_reused_without_enumeration():
    keys = {(1.0, 0, 0): (1.0, 0, 0), (2.0, 0, 0): (2.0, 0, 0)}
    objs = {k: object() for k in keys}
    enum_calls, selected = [], []

    def select_fn(p, ks, edges=None, **kw):
        selected.append((list(ks), edges))
        return len(ks)

    part = Part([])
    res = fillet_edge_groups(part, keys, (2.0,), edges=objs, alive_fn=lambda e, m: True,
                             enumerate_fn=lambda p: enum_calls.append(1) or [],
                             select_fn=select_fn, fillet_fn=lambda p, r: Feat(), say=lambda *a: None, rounds=1)
    assert res["features"] == 1 and selected[0][1] is not None      # 按对象选，不是坐标
    # 整组成功后下一轮前有一次刷新（拓扑变了）；成功前不枚举
    assert selected[0][0] == list(keys)


def test_dead_or_moved_edge_triggers_one_enumeration():
    k1, k2 = (1.0, 0, 0), (2.0, 0, 0)
    old = {k1: "old1", k2: "old2"}
    new = {k1: "new1", k2: "new2"}
    enum_calls, picked = [], []

    def enum(p):
        enum_calls.append(1)
        return [(new[k], k, k) for k in (k1, k2)] if len(enum_calls) == 1 else []   # 末尾核对时都倒完了

    def select_fn(p, ks, edges=None, **kw):
        picked.append(([edges[k] for k in ks], len(enum_calls)))
        return len(ks)

    part = Part([])
    fails = iter([False, True, True])      # 整组失败后拆成两条，单条成功

    fillet_edge_groups(part, {k1: k1, k2: k2}, (2.0,), edges=old,
                       alive_fn=lambda e, m: not str(e).startswith("old"),   # 旧对象全部失效
                       enumerate_fn=enum, select_fn=select_fn,
                       fillet_fn=lambda p, r: Feat() if next(fails) else None, say=lambda *a: None, rounds=1)
    assert picked[0] == (["new1", "new2"], 1)      # 选之前只枚举了一次（旧对象失效），选的是新对象
    assert all(n == 1 for _p, n in picked[:3])      # 拆分重试时新对象仍有效，不再枚举


def test_edge_alive_checks_midpoint_and_exceptions():
    from scripts.fillet_edges import _edge_alive
    f1, f2 = Face(19, X), Face(19, Y)
    e = Edge((1.0, 2.0, 3.0), f1, f2)
    assert _edge_alive(e, (1.0, 2.0, 3.0), gm)
    assert not _edge_alive(e, (1.5, 2.0, 3.0), gm)       # 被裁短，中点移动
    assert _edge_alive(e, None, gm)                       # 不知道原中点，只看读得出

    class Dead:
        def GetCurveParams2(self):
            raise OSError("invalid")
    assert not _edge_alive(Dead(), (1.0, 2.0, 3.0), gm)


def test_persist_reference_resolves_after_rollback_without_enumeration():
    """失败回滚后旧 IEdge 失效，但持久引用能解析回新对象：不重新枚举。"""
    k1, k2 = (1.0, 0, 0), (2.0, 0, 0)
    gen = {"n": 0}
    enum_calls, picked = [], []

    def resolve_fn(p, pid):
        gen["n"] += 1
        return "res-%s-%d" % (pid, gen["n"])         # 每次解析得到新对象

    def select_fn(p, ks, edges=None, **kw):
        picked.append(dict(edges))
        return len(ks)

    fails = iter([False, True, True])               # 整组失败 → 拆成两条各自成功
    fillet_edge_groups(Part([]), {k1: k1, k2: k2}, (2.0,),
                       edges={k1: "old1", k2: "old2"},
                       persist_fn=lambda p, e: "pid-" + e, resolve_fn=resolve_fn,
                       alive_fn=lambda e, m: e.startswith("res-"),   # 旧对象一律视为失效
                       enumerate_fn=lambda p: enum_calls.append(1) or [],
                       select_fn=select_fn, fillet_fn=lambda p, r: Feat() if next(fails) else None,
                       say=lambda *a: None, rounds=1)
    assert [list(d) for d in picked[:3]] == [[k1, k2], [k1], [k2]]
    assert all(v.startswith("res-pid-old") for d in picked[:3] for v in d.values())
    assert len(enum_calls) <= 1                     # 只有最后一轮后的刷新，试倒期间没有枚举


def test_persist_reference_gone_dropped_without_enumeration():
    """引用解析不到 = 棱已被倒掉或合并：直接从组里去掉，试倒期间不枚举。"""
    k1, k2 = (1.0, 0, 0), (2.0, 0, 0)
    enum_calls, picked = [], []
    fillet_edge_groups(Part([]), {k1: k1, k2: k2}, (2.0,), edges={k1: "e1", k2: "e2"},
                       persist_fn=lambda p, e: "pid-" + e,
                       resolve_fn=lambda p, pid: None if pid == "pid-e1" else "res-" + pid,
                       alive_fn=lambda e, m: False,              # 有引用时不看 alive_fn
                       enumerate_fn=lambda p: enum_calls.append(1) or [],
                       select_fn=lambda p, ks, edges=None, **kw: picked.append(dict(edges)) or len(ks),
                       fillet_fn=lambda p, r: Feat(), say=lambda *a: None, rounds=1)
    assert picked == [{k2: "res-pid-e2"}]
    assert enum_calls == [1]                         # 只有本轮倒成功后的那次刷新


def test_trimmed_neighbor_not_re_enumerated():
    """邻棱倒成功后，解析回来的棱中点变了（被裁短）也照用，不重新枚举（12-09 版每次约 40 s）。"""
    keys = {(float(i), 0, 0): (float(i), 0, 0) for i in range(4)}
    enum_calls, groups = [], []
    fails = iter([False, True, True])               # 整组失败 → 两半各自成功
    res = fillet_edge_groups(Part([]), keys, (2.0,), edges={k: "e%d" % i for i, k in enumerate(keys)},
                             persist_fn=lambda p, e: "pid-" + e, resolve_fn=lambda p, pid: "moved-" + pid,
                             enumerate_fn=lambda p: enum_calls.append(1) or [],
                             select_fn=lambda p, ks, edges=None, **kw: groups.append(list(ks)) or len(ks),
                             fillet_fn=lambda p, r: Feat() if next(fails) else None,
                             say=lambda *a: None, rounds=1)
    assert [len(g) for g in groups] == [4, 2, 2]
    assert enum_calls == [1] and res["enumerations"] == 1 and res["remaining"] == 0


def test_keys_without_edges_enumerate_once_up_front():
    k1 = (1.0, 0, 0)
    enum_calls = []

    def enum(p):
        enum_calls.append(1)
        return [("new", k1, k1)] if len(enum_calls) == 1 else []

    picked = []
    res = fillet_edge_groups(Part([]), [k1], (2.0,), persist_fn=lambda p, e: None,
                             alive_fn=lambda e, m: True, enumerate_fn=enum,
                             select_fn=lambda p, ks, edges=None, **kw: picked.append(dict(edges)) or len(ks),
                             fillet_fn=lambda p, r: Feat(), say=lambda *a: None, rounds=1)
    assert picked == [{k1: "new"}] and res["enumerations"] == 2 and res["remaining"] == 0


def test_two_radii_enumerate_once_at_end_then_second_pass_for_new_edge():
    """R2 失败的棱在 R1.5 倒；两个半径之间不枚举，只在最后核对一次。核对出新裁出的棱再过一遍。"""
    ks = [(float(i), 0, 0) for i in range(3)]
    new_k = (9.0, 0, 0)
    gone, enum_calls, log = set(), [], []

    def enum(p):
        enum_calls.append(1)
        return [("e-new", new_k, new_k)] if len(enum_calls) == 1 else []

    def select_fn(p, group, edges=None, **kw):
        log.append(list(group))
        return len(group)

    def fillet_fn(p, r):
        g = log[-1]
        if r == 2.0 and ks[2] in g:                # ks[2] 只能倒 R1.5
            return None
        gone.update(g)
        return Feat()

    res = fillet_edge_groups(Part([]), {k: k for k in ks}, (2.0, 1.5), edges={k: str(k) for k in ks},
                             persist_fn=lambda p, e: e, resolve_fn=lambda p, pid: None if any(str(k) == pid for k in gone) else pid,
                             enumerate_fn=enum, select_fn=select_fn, fillet_fn=fillet_fn,
                             say=lambda *a: None, rounds=2)
    assert res["failed"][2.0] == [ks[2]] and res["remaining"] == 0
    assert res["enumerations"] == 2                # 第一遍末尾核对一次（发现新棱），第二遍末尾再核对一次
    assert [new_k] in log and log.index([new_k]) > log.index([ks[2]])


def test_cyl_id_same_bore_split_faces_and_pair_unordered():
    """同一个孔被缝线切成两块面：CylinderParams 的原点可能取在轴上不同位置、轴向可能反号，标识应相同。"""
    from scripts.fillet_edges import _cyl_id, _pair_id
    a1 = (0.01, 0.02, 0.0) + X + (0.0095,)
    a2 = (0.05, 0.02, 0.0) + (-1, 0, 0) + (0.0095,)      # 同一孔，原点沿轴移动、轴向反号
    b = (0.0, 0.0, 0.0) + Y + (0.0095,)
    c = (0.0, 0.0, 0.03) + Y + (0.0095,)                  # 平行但不同轴的另一个孔
    assert _cyl_id(a1) == _cyl_id(a2)
    assert _cyl_id(b) != _cyl_id(c)
    assert _pair_id(a1, b) == _pair_id(b, a2)
    assert _pair_id(a1, b) != _pair_id(a1, c)


def test_enumerate_with_pair_groups_pieces_of_one_intersection_curve():
    """同一条相贯曲线被缝线切成两段（分属孔 A 的两块面）：两段的圆柱对相同；别的孔对不同。"""
    fa1, fa2, fb = Face(19, X), Face(19, X), Face(19, Y)
    fa2.surface.CylinderParams = (0.04, 0, 0) + (-1, 0, 0) + (19 / 2000,)
    fc = Face(39.878, Z)
    Edge((1.0, 0, 0), fa1, fb)
    Edge((2.0, 0, 0), fa2, fb)
    Edge((3.0, 0, 0), fa1, fc)
    part = Part([Body([fa1, fa2, fb, fc])])
    out = enumerate_intersection_edges(part, (19, 39.878), get_member=gm, with_pair=True)
    pair = {k: g for _e, k, _m, g in out}
    assert len(out) == 3
    assert pair[(1.0, 0, 0)] == pair[(2.0, 0, 0)] != pair[(3.0, 0, 0)]


def test_split_half_keeps_same_pair_together():
    from scripts.fillet_edges import _split_half
    pairs = {"a1": "A", "b1": "B", "a2": "A", "b2": "B", "c1": "C"}
    left, right = _split_half(["a1", "b1", "a2", "b2", "c1"], pairs)
    assert sorted(left + right) == sorted(pairs)
    for g in "ABC":
        ks = [k for k in pairs if pairs[k] == g]
        assert all(k in left for k in ks) or all(k in right for k in ks)
    assert _split_half(["a1", "a2"], pairs) == (["a1"], ["a2"])    # 只有一对时从中间切
    assert _split_half(["x", "y", "z"], {}) == (["x"], ["y", "z"])   # 没有圆柱对：按原顺序对半拆


def test_bisection_does_not_split_one_curve_into_separate_groups():
    """12-11 B3 真机：同一条相贯曲线的两段被对半拆到两组，单段 R2 倒不成、退到 R1.5（体积差 4.1 mm³）。
    现在拆组时同一对圆柱上的几段放在一组，整条一起按 R2 倒。"""
    keys = ["a1", "b1", "a2", "b2"]
    pairs = {"a1": "A", "a2": "A", "b1": "B", "b2": "B"}
    log, gone = [], set()

    def fillet_fn(p, r):
        g = set(log[-1])
        ok = (g in ({"a1", "a2"}, {"b1", "b2"})) or r < 2.0    # 整组 4 条或单段都失败
        if ok:
            gone.update(g)
            return Feat()
        return None

    res = fillet_edge_groups(Part([]), keys, (2.0, 1.5), edges={k: k for k in keys}, pairs=pairs,
                             persist_fn=lambda p, e: e, resolve_fn=lambda p, pid: None if pid in gone else pid,
                             enumerate_fn=lambda p: [], select_fn=lambda p, ks, edges=None, **kw: log.append(list(ks)) or len(ks),
                             fillet_fn=fillet_fn, say=lambda *a: None, rounds=2)
    assert res["features"] == 2 and res["remaining"] == 0
    assert res["failed"][2.0] == [] and not res["failed"].get(1.5)
    assert sorted(map(sorted, log[1:])) == [["a1", "a2"], ["b1", "b2"]]


def test_two_occurrences_of_different_edges_not_paired():
    """两条不同的棱各只有一侧是目标圆柱面，GetCurveParams2 却碰巧完全相同：不能配成一对当相贯棱。"""
    fa, fb = Face(19, X), Face(19, Y)
    Edge((1.0, 0, 0), fa, Face(19, Z, plane=True))
    Edge((1.0, 0, 0), fb, Face(19, Z, plane=True))      # 参数与上一条完全相同
    Edge((5.0, 0, 0), fa, fb)                           # 真正的相贯棱
    part = Part([Body([fa, fb])])
    keys = [k for _e, k in enumerate_intersection_edges(part, (19,), get_member=gm)]
    assert keys == [(5.0, 0, 0)]


def test_resolve_exception_re_enumerates_and_logs():
    """持久引用解析抛异常（SW 忙、COM 断连）不能当成棱已不存在：重新枚举取对象，照常试倒，日志写明原因。"""
    k1, k2 = (1.0, 0, 0), (2.0, 0, 0)
    enum_calls, picked, said = [], [], []
    gone = set()

    def resolve(p, pid):
        if pid == "old-k1":
            raise OSError("disconnected")
        if pid in gone:
            return None
        return pid

    def enum(p):
        enum_calls.append(1)
        return [("new-k1", k1, k1)] if len(enum_calls) == 1 else []

    def select_fn(p, ks, edges=None, **kw):
        picked.append(dict(edges))
        gone.update(edges[k] for k in ks)
        return len(ks)

    res = fillet_edge_groups(Part([]), [k1, k2], (2.0,), edges={k1: "old-k1", k2: "old-k2"},
                             persist_fn=lambda p, e: e, resolve_fn=resolve, enumerate_fn=enum,
                             select_fn=select_fn, fillet_fn=lambda p, r: Feat(),
                             say=lambda *a: said.append(" ".join(map(str, a))), rounds=1)
    assert picked[0] == {k1: "new-k1"}                  # 枚举后用新对象试倒，没有被静默跳过
    assert res["remaining"] == 0 and res["enumerations"] == 2
    assert any("解析异常 OSError" in s for s in said)


def test_select_by_coordinates_accepts_numbered_key():
    """撞 key 时 key 是带序号的 4 元组；坐标分支只取前 3 个分量。"""
    calls = []

    class Ext:
        def SelectByID2(self, *a):
            calls.append(a[2:5])
            return True

    part = Part([])
    part.ClearSelection2 = lambda b: None
    part.Extension = Ext()
    part.SelectionManager = type("SM", (), {"GetSelectedObjectCount2": lambda self, m: 0})()
    select_edges(part, [(1.0, 2.0, 3.0, 1)], nodisp=lambda: None, get_member=gm)
    assert calls == [(0.001, 0.002, 0.003)]


def test_cyl_id_sign_ignores_noise_on_near_zero_component():
    from scripts.fillet_edges import _cyl_id
    a = (0, 0, 0) + (2e-9, 0.0, 1.0) + (0.0095,)
    b = (0, 0, 0) + (2e-9, 0.0, -1.0) + (0.0095,)       # 同一轴反号，近 0 分量的噪声没跟着反号
    assert _cyl_id(a) == _cyl_id(b)


def test_same_edge_from_two_faces_as_distinct_wrappers_paired_once():
    """12-12 真机 B5：同一条棱从两个面取到的是两个不同的 COM 包装对象，IEdge 没有 IsSame，
    按 IsSame 比永远不相同，42 条被算成 84 条。现在比持久引用。"""
    class Wrap:                                         # 同一条棱的另一个包装对象，没有 IsSame
        def __init__(self, e):
            self.e = e

        def GetCurveParams2(self):
            return self.e.GetCurveParams2()

        def GetTwoAdjacentFaces2(self):
            return self.e.GetTwoAdjacentFaces2()

    class WFace(Face):
        def GetEdges(self):
            return [Wrap(e) for e in self.edges]

    fa, fb, fc = WFace(19, X), WFace(19, Y), WFace(39.878, Z)
    Edge((1.0, 0, 0), fa, fb)
    Edge((2.0, 0, 0), fb, fc)
    part = Part([Body([fa, fb, fc])])
    part.Extension = type("Ext", (), {"GetPersistReference3": lambda self, w: b"pid-%d" % id(w.e)})()
    keys = sorted(k for _e, k in enumerate_intersection_edges(part, (19, 39.878), get_member=gm))
    assert keys == [(1.0, 0, 0), (2.0, 0, 0)]


def test_split_half_splits_between_loops_not_inside():
    """同一对圆柱上入口、出口两圈相贯线交错枚举（a1,b1,a2,b2）：按圈拆，不把一圈拆开。"""
    from scripts.fillet_edges import _split_half
    pairs = {k: "P" for k in ("a1", "b1", "a2", "b2")}
    ends = {"a1": ((0, 0, 0), (1, 0, 0)), "a2": ((1, 0, 0), (0, 0, 0.0)),
            "b1": ((0, 0, 9), (1, 0, 9)), "b2": ((1, 0, 9.005), (0, 0, 9))}
    assert _split_half(["a1", "b1", "a2", "b2"], pairs, ends) == (["a1", "a2"], ["b1", "b2"])
    # 单圈：行为同原来，从中间切
    assert _split_half(["a1", "a2"], pairs, ends) == (["a1"], ["a2"])
    # 没有端点信息：同原来
    assert _split_half(["a1", "b1", "a2", "b2"], pairs) == (["a1", "b1"], ["a2", "b2"])


def test_enumerate_with_ends_returns_endpoints_mm():
    fa, fb = Face(19, X), Face(19, Y)
    Edge((1.0, 0, 0), fa, fb)
    out = enumerate_intersection_edges(Part([Body([fa, fb])]), (19,), get_member=gm, with_pair=True, with_ends=True)
    assert len(out) == 1 and len(out[0]) == 5
    s0, s1 = out[0][4]
    assert len(s0) == 3 and len(s1) == 3
