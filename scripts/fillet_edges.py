"""相贯棱倒圆角提速：从圆柱面出发枚举棱，缓存坐标重选，成组倒角失败则二分。

COM 调用写法照搬 P099 脚本；标“真机待验证”的调用未在本机跑过。
win32com 相关依赖延迟导入，无 SolidWorks 的环境也能 import 本模块。
"""

def _default_get_member():
    from scripts.sw_connect import get_com_member
    return get_com_member


def _default_nodisp():
    from scripts.sw_connect import create_empty_dispatch_variant
    return create_empty_dispatch_variant()


def _cylinder_params(face, diameters, tol, gm):
    """面是目标直径的圆柱面则返回 CylinderParams，否则 None。"""
    surface = gm(face, "GetSurface")
    if surface is None or not gm(surface, "IsCylinder"):
        return None
    p = gm(surface, "CylinderParams")
    d = p[6] * 2000
    if min(abs(d - b) for b in diameters) > tol:
        return None
    return p


def _edge_key(edge, gm):
    """曲线中点坐标，mm，取整 0.1。"""
    q = gm(edge, "GetCurveParams2")
    mid = gm(edge, "GetCurve").Evaluate((q[6] + q[7]) / 2)
    return tuple(round(v * 1000, 1) for v in mid[:3])


def enumerate_intersection_edges(part, diameters, tol=0.02, parallel_cos=0.999, get_member=None):
    """从目标直径的圆柱面出发枚举相贯棱，返回 [(edge, key)]，按 key 去重。

    棱两侧的面都得是目标圆柱面，且轴向 |cos| ≤ parallel_cos（同向的是台阶或同一孔）。
    真机待验证：body.GetFaces()、face.GetEdges()。
    """
    gm = get_member or _default_get_member()
    out, seen = [], set()
    for body in part.GetBodies2(0, False):
        for face in gm(body, "GetFaces") or ():
            a = _cylinder_params(face, diameters, tol, gm)
            if a is None:
                continue
            for edge in gm(face, "GetEdges") or ():
                faces = gm(edge, "GetTwoAdjacentFaces2")
                if faces is None or faces[0] is None or faces[1] is None:
                    continue
                b = _cylinder_params(faces[1] if _same(faces[0], face) else faces[0], diameters, tol, gm)
                if b is None:
                    continue
                if abs(sum(a[3 + i] * b[3 + i] for i in range(3))) > parallel_cos:
                    continue
                key = _edge_key(edge, gm)
                if key not in seen:
                    seen.add(key)
                    out.append((edge, key))
    return out


def _same(x, y):
    """COM 包装对象每次取到的不是同一个 Python 对象，优先用 IsSame（真机待验证）。"""
    if x is y:
        return True
    f = getattr(x, "IsSame", None)
    try:
        return bool(f(y)) if callable(f) else False
    except Exception:
        return False


def select_edges(part, keys, edges=None, nodisp=None):
    """选中棱并返回选中数量。edges 为 {key: IEdge} 时按对象选，否则按坐标选。

    真机待验证：Extension.SelectByID2(..., "EDGE", ...)、Edge.Select4、
    SelectionManager.GetSelectedObjectCount2(-1)。
    """
    nodisp = nodisp or _default_nodisp
    part.ClearSelection2(True)
    for key in keys:
        if edges is not None:
            edges[key].Select4(True, nodisp())
        else:
            x, y, z = (v / 1000 for v in key)
            part.Extension.SelectByID2("", "EDGE", x, y, z, True, 0, nodisp(), 0)
    return part.SelectionManager.GetSelectedObjectCount2(-1)


def _volume(part):
    """真机待验证：Extension.CreateMassProperty().Volume（m³）。"""
    return part.Extension.CreateMassProperty().Volume


def fillet_selected(part, r, volume_fn=None, nbodies=1, get_member=None, min_dvol_mm3=0.01):
    """对当前选择倒圆角 r（mm）。成功返回特征；失败删除特征并返回 None。

    成功判据：特征非空、实体数仍为 nbodies、无错误码、体积变化不小于 min_dvol_mm3（mm³）。
    真机待验证：FeatureManager.FeatureFillet(195, r/1000, 0, 0)、GetErrorCode、
    Extension.DeleteSelection2(2)。
    """
    gm = get_member or _default_get_member()
    volume_fn = volume_fn or _volume
    before = volume_fn(part)
    f = part.FeatureManager.FeatureFillet(195, r / 1000, 0, 0)
    if f is None:
        return None
    bad = gm(f, "GetErrorCode") if hasattr(f, "GetErrorCode") else 0
    # volume_fn 返回 m³，阈值参数单位 mm³（1 mm³ = 1e-9 m³）
    if len(part.GetBodies2(0, False)) != nbodies or bad or abs(volume_fn(part) - before) * 1e9 < min_dvol_mm3:
        part.ClearSelection2(True)
        f.Select2(False, 0)
        part.Extension.DeleteSelection2(2)
        return None
    return f


def fillet_edge_groups(part, keys, radii, *, diameters=None, enumerate_fn=None, fillet_fn=None,
                       select_fn=None, say=print, rounds=4, name_fmt="圆角_相贯棱_R{r:g}_{n:02d}"):
    """对每个半径：按坐标选棱成组倒角，失败对半拆分到单条。

    keys: 初始相贯棱 key 集合（来自 enumerate_intersection_edges，只枚举这一次）。
    diameters / enumerate_fn: 需要重新枚举时用，二选一。
    选择数量对不上（倒角后旧棱被裁短、中点不在棱上）时才重新枚举一次再按对象选。
    返回 {"features": 成功圆角特征数, "failed": {r: [key...]}, "remaining": 剩余相贯棱数}。
    EnableFeatureTree 关闭期间执行，异常时也恢复。
    """
    if enumerate_fn is None:
        enumerate_fn = lambda p: enumerate_intersection_edges(p, diameters)
    fillet_fn = fillet_fn or (lambda p, r: fillet_selected(p, r))
    select_fn = select_fn or select_edges
    state = {"count": 0, "edges": None, "enum": 0}   # edges: 最近一次枚举 {key: edge}

    def refresh():
        state["edges"] = dict((k, e) for e, k in enumerate_fn(part))
        state["enum"] += 1
        return state["edges"]

    def attempt(group, r, failed):
        group = [k for k in group]
        if not group:
            return
        n = select_fn(part, group)
        if n != len(group):
            edges = refresh()
            group = [k for k in group if k in edges]   # 已不存在的（被倒掉或合并）直接丢
            if not group:
                return
            n = select_fn(part, group, edges)
            if n != len(group):
                n = -1                                  # 仍对不上，按失败处理
        f = fillet_fn(part, r) if n == len(group) else None
        say("  组 %d 条 R%g %s" % (len(group), r, "成功" if f is not None else "失败"))
        if f is not None:
            state["count"] += 1
            f.Name = name_fmt.format(r=r, n=state["count"])
            state["edges"] = None   # 缓存的 IEdge 已失效
            return
        if len(group) == 1:
            failed.append(group[0])
            return
        h = len(group) // 2
        attempt(group[:h], r, failed)
        attempt(group[h:], r, failed)

    failed_all = {}
    cur = list(keys)
    stale = False
    toggled = False
    try:
        try:
            part.FeatureManager.EnableFeatureTree = False
            toggled = True
        except Exception as e:
            say("关特征树失败", e)
        for r in radii:
            failed = failed_all.setdefault(r, [])
            for _ in range(rounds):
                if stale:
                    cur = list(refresh())
                    stale = False
                todo = [k for k in cur if k not in failed]
                if not todo:
                    break
                before = state["count"]
                attempt(todo, r, failed)
                if state["count"] == before:
                    break
                stale = True
            if stale:
                cur = list(refresh())
                stale = False
            say("R%g 后剩 %d" % (r, len(cur)))
            if not cur:
                break
    finally:
        if toggled:
            try:
                part.FeatureManager.EnableFeatureTree = True
            except Exception:
                pass
    return {"features": state["count"], "failed": failed_all, "remaining": len(cur)}
