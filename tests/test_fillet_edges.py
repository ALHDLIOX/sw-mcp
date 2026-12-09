from scripts.fillet_edges import enumerate_intersection_edges, fillet_edge_groups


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
        return (0,) * 6 + (0.0, 1.0)

    def GetCurve(self):
        return Curve(self.mid)

    def Select4(self, append, data):
        self.part.selected.append(self.mid)


class Body:
    def __init__(self, faces):
        self.faces = faces

    def GetFaces(self):
        return self.faces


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


class Feat:
    Name = ""


def run(part, keys, bad, **kw):
    """bad: 含这些 key 之一的组倒角失败。select_fn 返回 len(keys)。"""
    cur = {}
    log = []

    def select_fn(p, ks, edges=None):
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

    def enum(p):
        calls["enum"] += 1
        return [(edge_objs[k], k) for k in keys]

    def select_fn(p, ks, edges=None):
        if edges is None:
            return 0                            # 按坐标选不中
        calls["obj"] += 1
        return len(ks)

    res = fillet_edge_groups(part, keys, (2.0,), enumerate_fn=enum, select_fn=select_fn,
                             fillet_fn=lambda p, r: Feat(), say=lambda *a: None, rounds=1)
    assert calls["obj"] == 1 and res["features"] == 1
    assert calls["enum"] >= 1


def test_feature_tree_restored_on_exception():
    part = Part([])

    def boom(p, ks, edges=None):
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
                             select_fn=lambda p, ks, edges=None: len(ks), fillet_fn=fillet_fn,
                             say=lambda *a: None)
    assert seen == [False] and feats[0].Name == "圆角_相贯棱_R2_01"
    assert res["remaining"] == 0


def test_small_volume_change_still_succeeds():
    from scripts.fillet_edges import fillet_selected

    vols = iter([1.0e-3, 1.0e-3 - 0.05e-9])      # m³，只变 0.05 mm³

    class FM:
        def FeatureFillet(self, *a):
            return Feat()

    part = Part([object()])
    part.FeatureManager = FM()
    assert fillet_selected(part, 2.0, volume_fn=lambda p: next(vols), get_member=gm) is not None
