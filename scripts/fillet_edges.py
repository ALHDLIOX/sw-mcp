"""相贯棱倒圆角提速：从圆柱面出发枚举棱，用持久引用重新取回棱，成组倒角失败则二分。

12-09 在 318 上用 P099（28 条相贯棱）验证过：_volume、持久引用解析、成组倒角和回滚；
坐标点选（SelectByID2）在真机上选不对棱，已弃用。标“真机待验证”的调用仍未在真机跑过。
win32com 相关依赖延迟导入，无 SolidWorks 的环境也能 import 本模块。
"""

import math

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


def _edge_mid_mm(edge, gm):
    """曲线中点坐标（mm，不取整）；反向边由 _curve_span 按方向标志处理。"""
    from scripts.sw_edge_select import _curve_span
    start, end = _curve_span(list(gm(edge, "GetCurveParams2") or []))
    mid = gm(edge, "GetCurve").Evaluate((start + end) / 2)
    return tuple(v * 1000 for v in mid[:3])


def _round_key(mid):
    """取整 0.1 mm，只用于去重和结果。"""
    return tuple(round(v, 1) for v in mid)


def enumerate_intersection_edges(part, diameters, tol=0.02, parallel_cos=0.999, get_member=None,
                                 with_mid=False):
    """从目标直径的圆柱面出发枚举相贯棱，返回 [(edge, key)]，按 key 去重。
    with_mid=True 时返回 [(edge, key, 精确中点 mm)]，点选用精确中点。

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
                mid = _edge_mid_mm(edge, gm)
                key = _round_key(mid)
                if key not in seen:
                    seen.add(key)
                    out.append((edge, key, mid) if with_mid else (edge, key))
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


def select_edges(part, keys, edges=None, nodisp=None, mids=None, get_member=None, id_tol_mm=0.01):
    """选中棱并返回选中数量；按坐标选时还核对选到的棱就是目标（精确中点距离 ≤ id_tol_mm），核对不上返回 -1。

    edges 为 {key: IEdge} 时按对象选；否则按 mids（{key: 精确中点 mm}，缺省退回 key）坐标选。
    注意：真机（12-09 318，P099 的 28 条相贯棱）上坐标选只选中 8 条且选到的是别处的棱，
    fillet_edge_groups 已不再用坐标选，这里的坐标分支只保留给显式调用。
    真机待验证：Extension.SelectByID2(..., "EDGE", ...)、Edge.Select4、
    SelectionManager.GetSelectedObjectCount2(-1) 和 GetSelectedObject6(i, -1)。
    """
    gm = get_member or _default_get_member()
    nodisp = nodisp or _default_nodisp
    part.ClearSelection2(True)
    for key in keys:
        if edges is not None:
            edges[key].Select4(True, nodisp())
        else:
            x, y, z = (v / 1000 for v in (mids or {}).get(key, key))
            part.Extension.SelectByID2("", "EDGE", x, y, z, True, 0, nodisp(), 0)
    sm = part.SelectionManager
    n = sm.GetSelectedObjectCount2(-1)
    if edges is None and n == len(keys):
        targets = [(mids or {}).get(k, k) for k in keys]
        hit = set()
        for i in range(1, n + 1):
            obj = sm.GetSelectedObject6(i, -1)
            mid = _edge_mid_mm(obj, gm) if obj is not None else None
            j = next((j for j, t in enumerate(targets)
                      if mid is not None and math.dist(mid, t) <= id_tol_mm), None)
            if j is None:
                return -1
            hit.add(j)
        if len(hit) != len(targets):
            return -1
    return n


def _volume(part, get_member=None):
    """Extension.CreateMassProperty().Volume（m³）。

    真机（12-09 318，pywin32 动态绑定）上 CreateMassProperty 是属性，直接 () 调用抛
    Member not found，所以经 get_com_member 取。"""
    gm = get_member or _default_get_member()
    return gm(gm(part, "Extension"), "CreateMassProperty").Volume


class FilletRollbackError(RuntimeError):
    """倒角失败后回滚没成功，模型里可能残留特征，必须停下人工处理。"""


def _rollback(part, f):
    name = getattr(f, "Name", "?")
    try:
        part.ClearSelection2(True)
        failed = f.Select2(False, 0) is False or part.Extension.DeleteSelection2(2) is False
    except Exception as e:
        raise FilletRollbackError("回滚出错，残留特征：%s（%s）" % (name, e)) from e
    if failed:
        raise FilletRollbackError("回滚失败，残留特征：%s" % name)


def fillet_selected(part, r, volume_fn=None, nbodies=None, get_member=None, min_dvol_mm3=0.01):
    """对当前选择倒圆角 r（mm）。成功返回特征；失败删除特征并返回 None。

    成功判据：特征非空、实体数等于 nbodies（缺省为试倒前的实体数）、无错误码、
    体积变化不小于 min_dvol_mm3（mm³）。回滚不成功或建特征后读状态出错时抛异常（带残留特征名）。
    真机待验证：FeatureManager.FeatureFillet(195, r/1000, 0, 0)、GetErrorCode、
    Feature.Select2、Extension.DeleteSelection2(2)。
    """
    gm = get_member or _default_get_member()
    volume_fn = volume_fn or (lambda p: _volume(p, gm))
    before = volume_fn(part)
    nb = len(part.GetBodies2(0, False)) if nbodies is None else nbodies
    f = part.FeatureManager.FeatureFillet(195, r / 1000, 0, 0)
    if f is None:
        return None
    try:
        bad = gm(f, "GetErrorCode") if hasattr(f, "GetErrorCode") else 0
        # volume_fn 返回 m³，阈值参数单位 mm³（1 mm³ = 1e-9 m³）
        ok = (len(part.GetBodies2(0, False)) == nb and not bad
              and abs(volume_fn(part) - before) * 1e9 >= min_dvol_mm3)
    except Exception as e:
        try:
            _rollback(part, f)
        except FilletRollbackError as e2:
            raise e2 from e
        raise
    if ok:
        return f
    _rollback(part, f)
    return None


def _default_persist(part, edge):
    """真机（12-09 318）：Extension.GetPersistReference3(edge) 返回 bytes 样的持久引用。"""
    return part.Extension.GetPersistReference3(edge)


def _default_resolve(part, pid):
    """真机：Extension.GetObjectByPersistReference3(pid, errors)；对象已不存在时返回 None。
    失败回滚后旧 IEdge 会失效，但持久引用仍能在毫秒级解析回同一条棱。"""
    import pythoncom
    import win32com.client
    err = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    return part.Extension.GetObjectByPersistReference3(pid, err)


def _edge_alive(edge, mid, get_member=None, tol_mm=0.01):
    """缓存的 IEdge 还能用：能读出曲线中点，且仍是原来的那条（中点差 ≤ tol_mm）。
    倒角失败回滚或倒成功后，部分旧 IEdge 会失效（读曲线抛异常）或被裁短（中点移动）。
    不知道原中点时只检查能读出中点。"""
    try:
        m = _edge_mid_mm(edge, get_member or _default_get_member())
    except Exception:
        return False
    return mid is None or math.dist(m, mid) <= tol_mm


def fillet_edge_groups(part, keys, radii, *, diameters=None, enumerate_fn=None, fillet_fn=None,
                       select_fn=None, say=print, rounds=4, name_fmt="圆角_相贯棱_R{r:g}_{n:02d}", nbodies=None,
                       edges=None, alive_fn=None, persist_fn=None, resolve_fn=None):
    """对每个半径：成组倒角，失败对半拆分到单条。

    keys: 初始相贯棱 key 集合，或 {key: 精确中点 mm}（枚举时 with_mid=True 得到）。
    edges: {key: IEdge}，与 keys 同一次枚举得到的对象；给了就不必先枚举一遍。
    nbodies: 期望实体数，缺省为每次试倒前的实体数（多实体零件也能用）。
    diameters / enumerate_fn: 需要重新枚举时用，二选一。
    选棱：枚举时给每条棱记持久引用（persist_fn），每次试倒前用 resolve_fn 把引用解析成当前有效的 IEdge
    （失败回滚后旧 IEdge 会失效，引用仍有效），再用 alive_fn(edge, 中点) 核对没被裁短，然后 Select4。
    引用解析不到（棱已被倒掉）或中点变了才重新枚举。取不到持久引用的棱退回用缓存的 IEdge 对象。
    不按坐标选：真机上 SelectByID2 按点选棱只选中 28 条里的 8 条，且选到的是别处的棱。
    返回 {"features": 成功圆角特征数, "failed": {r: [key...]}, "remaining": 剩余相贯棱数}。
    EnableFeatureTree 关闭期间执行，退出时恢复为原值；恢复失败会抛出。回滚失败（FilletRollbackError）直接停止。
    """
    if enumerate_fn is None:
        enumerate_fn = lambda p: enumerate_intersection_edges(p, diameters, with_mid=True)
    fillet_fn = fillet_fn or (lambda p, r: fillet_selected(p, r, nbodies=nbodies))
    select_fn = select_fn or select_edges
    mids = dict(keys) if isinstance(keys, dict) else {}   # key -> 精确中点
    alive_fn = alive_fn or (lambda e, m: _edge_alive(e, m))
    persist_fn = persist_fn or _default_persist
    resolve_fn = resolve_fn or _default_resolve
    state = {"count": 0}
    cache = {}                                            # key -> IEdge，最近一次枚举或解析的结果
    pids = {}                                             # key -> 持久引用

    def remember(key, edge):
        cache[key] = edge
        try:
            pid = persist_fn(part, edge)
        except Exception:
            pid = None
        if pid is None:
            pids.pop(key, None)
        else:
            pids[key] = pid

    def refresh():
        items = enumerate_fn(part)
        mids.clear()
        mids.update((it[1], it[2]) for it in items if len(it) > 2)
        cache.clear()
        pids.clear()
        for it in items:
            remember(it[1], it[0])
        return cache

    def current(key):
        """key 对应的当前有效 IEdge；解析不到或被裁短返回 None。"""
        if key not in cache:
            return None
        if key in pids:
            try:
                edge = resolve_fn(part, pids[key])
            except Exception:
                edge = None
        else:
            edge = cache[key]
        if edge is None or not alive_fn(edge, mids.get(key)):
            return None
        cache[key] = edge
        return edge

    for _k, _e in (edges or {}).items():
        remember(_k, _e)

    def attempt(group, r, failed):
        group = [k for k in group]
        if not group:
            return
        objs = {k: current(k) for k in group}
        if any(e is None for e in objs.values()):
            refresh()
            group = [k for k in group if k in cache]    # 已不存在的（被倒掉或合并）直接丢
            if not group:
                return
            objs = {k: cache[k] for k in group}
        n = select_fn(part, group, objs)
        if n != len(group):
            n = -1                                      # 对象选择数量对不上，按失败处理
        f = fillet_fn(part, r) if n == len(group) else None
        say("  组 %d 条 R%g %s" % (len(group), r, "成功" if f is not None else "失败"))
        if f is not None:
            state["count"] += 1
            f.Name = name_fmt.format(r=r, n=state["count"])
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
    fm = part.FeatureManager
    orig = None
    try:
        try:
            orig = fm.EnableFeatureTree
        except Exception as e:
            say("读特征树状态失败，不会恢复", e)
        try:
            fm.EnableFeatureTree = False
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
        if orig is not None:
            try:
                fm.EnableFeatureTree = orig
            except Exception as e:
                say("恢复特征树失败，请手动打开 EnableFeatureTree", e)
                raise
    return {"features": state["count"], "failed": failed_all, "remaining": len(cur)}
