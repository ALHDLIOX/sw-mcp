"""相贯棱倒圆角提速：从圆柱面出发枚举棱，用持久引用重新取回棱，成组倒角失败则二分。

12-09、12-11 在 318 上用 P099 毛坯（42 条相贯棱）验证过：_volume、持久引用解析、成组倒角和回滚、
GetCurveParams2 起终点、按持久引用认同一条棱（IEdge 没有 IsSame）。棱的参考点用起终点连线中点，不用曲线参数求值（真机上参数空间对不上）。
坐标点选（SelectByID2）在真机上选不对棱，已弃用。标“真机待验证”的调用仍未在真机跑过。
win32com 相关依赖延迟导入，无 SolidWorks 的环境也能 import 本模块。
"""

import math

_CONNECT_TOL_MM = 0.01                                  # 端点相连的容差，同 select_edges 的 id_tol_mm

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


def _chord_mid_mm(q):
    """棱的参考点：GetCurveParams2 里起点、终点（m）连线的中点（mm，不取整）。闭合棱就是起点。

    不用 GetCurve().Evaluate((起参 + 止参) / 2)：12-11 真机（318，P099 毛坯 42 条相贯棱）上
    GetCurveParams2 的参数和 GetCurve() 那条曲线的参数空间对不上，在起止参数处求值离真实端点 3～55 mm，
    Evaluate2、IEdge.Evaluate2 也只对一部分棱成立；求出的“中点”42 条里只有 28 个不同，
    12-09 版按它去重把 14 条棱并掉了，按它坐标点选也选到别处的棱。起终点坐标是精确的。"""
    return tuple((float(q[i]) + float(q[3 + i])) * 500 for i in range(3))


def _edge_mid_mm(edge, gm):
    """棱的参考点（mm，不取整），见 _chord_mid_mm。"""
    return _chord_mid_mm(list(gm(edge, "GetCurveParams2") or ()))


def _ends_mm(q):
    """棱的起点、终点（mm），取自已读到的 GetCurveParams2，不额外调 COM。"""
    return (tuple(float(q[i]) * 1000 for i in range(3)), tuple(float(q[3 + i]) * 1000 for i in range(3)))


def _round_key(mid):
    """取整 0.1 mm，只用于去重和结果。"""
    return tuple(round(v, 1) for v in mid)


def _unique_key(mid, seen):
    """中点取整做 key；不同的棱撞到同一个 key 时末尾加序号区分，不能并掉（12-09 版因此把 42 条并成 28 条）。"""
    key, n = _round_key(mid), 1
    while key in seen:
        key, n = _round_key(mid) + (n,), n + 1
    seen.add(key)
    return key


def _target_faces(part, diameters, tol, gm):
    """实体上所有目标直径的圆柱面：[(face, CylinderParams)]。每个面 2～3 次 COM 调用，是枚举的大头。"""
    out = []
    for body in part.GetBodies2(0, False):
        for face in gm(body, "GetFaces") or ():
            p = _cylinder_params(face, diameters, tol, gm)
            if p is not None:
                out.append((face, p))
    return out


def _cyl_id(p):
    """圆柱的几何标识（与面无关）：轴线方向（统一符号）、轴线上离原点最近的点（mm）、半径（mm）。
    同一个孔被缝线切成几块面时，几块面的标识相同。"""
    d = [float(v) for v in p[3:6]]
    n = sum(v * v for v in d) ** 0.5 or 1.0
    d = [v / n for v in d]
    if d[max(range(3), key=lambda i: abs(d[i]))] < 0:      # 按绝对值最大的分量定符号，近 0 分量的噪声不影响
        d = [-x for x in d]
    o = [float(v) for v in p[0:3]]
    t = sum(o[i] * d[i] for i in range(3))
    foot = [(o[i] - t * d[i]) * 1000 for i in range(3)]
    return (tuple(round(v, 4) for v in d), tuple(round(v, 2) for v in foot), round(float(p[6]) * 1000, 3))


def _pair_id(a, b):
    """相贯棱所在的那对圆柱（无序）。同一条相贯曲线被切成的几段属于同一对。"""
    return tuple(sorted((_cyl_id(a), _cyl_id(b))))


def _edge_id(q):
    """同一条棱从两个面取到时 GetCurveParams2 完全相同（端点、参数区间），用它认出是同一条棱。"""
    return tuple(round(float(v), 9) for v in q[:8])


def enumerate_intersection_edges(part, diameters, tol=0.02, parallel_cos=0.999, get_member=None,
                                 with_mid=False, with_pair=False, with_ends=False):
    """从目标直径的圆柱面出发枚举相贯棱，返回 [(edge, key)]，每条棱一项。
    with_mid=True 时返回 [(edge, key, 参考点 mm)]，参考点见 _chord_mid_mm。
    with_pair=True 时返回 [(edge, key, 参考点 mm, 圆柱对)]，圆柱对见 _pair_id（成组倒角时不拆开同一对上的棱）。key 是参考点取整 0.1 mm；
    with_pair 且 with_ends=True 时再多一项 (起点, 终点) mm，用来把同一圆柱对的棱按端点相连分成几圈（见 _chain_order）。
    两条棱撞到同一个 key 时后一条的 key 末尾加序号（四元组），保证一条棱一个 key。

    相贯棱：两侧的面都是目标圆柱面（两个不同的面），且轴向 |cos| ≤ parallel_cos（同向的是台阶或同一孔）。
    做法：只取目标圆柱面的棱，每条棱只读一次 GetCurveParams2，同一条棱会在两个面上各出现一次，
    靠端点和参数区间配对，不再逐条取相邻两面（12-11 真机：P099 毛坯 416 个面、19 个目标面、114 次棱出现）。
    判据与 enumerate_by_all_edges（遍历全部棱的旧写法）一致，后者只用于独立复核。
    """
    gm = get_member or _default_get_member()
    faces = _target_faces(part, diameters, tol, gm)
    occ = {}                                              # 棱 id -> [(面序号, edge, q)]
    for i, (face, _p) in enumerate(faces):
        for edge in gm(face, "GetEdges") or ():
            q = list(gm(edge, "GetCurveParams2") or ())
            if len(q) < 8:
                continue
            occ.setdefault(_edge_id(q), []).append((i, edge, q))
    out, seen = [], set()

    def emit(edge, q, a, b):
        mid = _chord_mid_mm(q)
        key = _unique_key(mid, seen)
        if with_pair:
            item = (edge, key, mid, _pair_id(a, b) if a is not None and b is not None else None)
            out.append(item + (_ends_mm(q),) if with_ends else item)
        else:
            out.append((edge, key, mid) if with_mid else (edge, key))

    def add(i, j, edge, q):
        a, b = faces[i][1], faces[j][1]
        if abs(sum(a[3 + n] * b[3 + n] for n in range(3))) > parallel_cos:
            return
        emit(edge, q, a, b)

    for lst in occ.values():
        if len(lst) == 2:
            (i, edge, q), (j, _e, _q) = lst
            if i == j:                                    # 同一个面出现两次是缝线
                continue
            if _same(part, edge, _e):
                add(i, j, edge, q)
                continue
            # 参数碰巧相同的两条不同的棱：走下面的退回路径逐条判断
        if len(lst) < 2:
            continue                                      # 另一侧不是目标圆柱面
        # 少见：几条不同的棱参数完全相同，配不了对。逐条按旧判据（相邻两面）判断，比持久引用去掉同一条棱的重复
        kept = []
        for _i, edge, q in lst:
            if any(_same(part, edge, k) for k in kept):
                continue
            ab = _intersection_cyls(edge, diameters, tol, parallel_cos, gm)
            if ab is None:
                continue
            kept.append(edge)
            emit(edge, q, *ab)
    return out


def _intersection_cyls(edge, diameters, tol, parallel_cos, gm):
    """旧判据：棱的相邻两面都是目标圆柱面，且轴不平行。是则返回两面的 CylinderParams，否则 None。"""
    faces = gm(edge, "GetTwoAdjacentFaces2")
    if faces is None or faces[0] is None or faces[1] is None:
        return None
    a = _cylinder_params(faces[0], diameters, tol, gm)
    b = _cylinder_params(faces[1], diameters, tol, gm) if a is not None else None
    if b is None or abs(sum(a[3 + n] * b[3 + n] for n in range(3))) > parallel_cos:
        return None
    return a, b


def _is_intersection(edge, diameters, tol, parallel_cos, gm):
    """旧判据，见 _intersection_cyls。"""
    return _intersection_cyls(edge, diameters, tol, parallel_cos, gm) is not None


def _loops(ks, ends, tol_mm):
    """把同一圆柱对的 ks 按端点相连分成几圈（端点距离 ≤ tol_mm 算相连，传递）。
    各圈按首次出现的先后，圈内保持原顺序。有棱缺端点信息时不拆，整体算一圈。"""
    if len(ks) < 2 or any(ends.get(k) is None for k in ks):
        return [list(ks)]
    parent = list(range(len(ks)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(ks)):
        for j in range(i + 1, len(ks)):
            if any(math.dist(p, q) <= tol_mm for p in ends[ks[i]] for q in ends[ks[j]]):
                parent[find(j)] = find(i)
    order, buckets = [], {}
    for i, k in enumerate(ks):
        r = find(i)
        if r not in buckets:
            buckets[r] = []
            order.append(r)
        buckets[r].append(k)
    return [buckets[r] for r in order]


def _chain_order(keys, pairs, ends=None, tol_mm=_CONNECT_TOL_MM):
    """按圆柱对把 key 排成连续的几段（各段按首次出现的先后，段内保持原顺序）。没有圆柱对的 key 各自成段。
    给了 ends 时，同一圆柱对里再按端点是否相连分成几圈，每圈一段（交叉通孔的入口、出口两圈相贯线不混在一起）。"""
    order, buckets = [], {}
    for k in keys:
        g = pairs.get(k)
        g = ("_key", k) if g is None else g
        if g not in buckets:
            buckets[g] = []
            order.append(g)
        buckets[g].append(k)
    if not ends:
        return [buckets[g] for g in order]
    return [c for g in order for c in _loops(buckets[g], ends, tol_mm)]


def _split_half(group, pairs, ends=None):
    """对半拆组，但不把同一对圆柱上的棱拆到两边：在最靠近中间的段边界处切。
    给了 ends 时，同一对圆柱上端点相连的一圈算一段，切口只放在圈与圈之间。
    只有一段（整组只有一圈）时才从中间切开。
    12-11 真机：P099 同一条相贯曲线被切成几段，拆散后单段 R2 倒不成功、退到 R1.5；放在一组里 R2 能倒成。"""
    chains = _chain_order(group, pairs, ends)
    if len(chains) == 1:
        h = len(group) // 2
        return group[:h], group[h:]
    flat = [k for c in chains for k in c]
    best, pos, acc = None, None, 0
    for c in chains[:-1]:
        acc += len(c)
        d = abs(acc - len(flat) / 2)
        if best is None or d < best:
            best, pos = d, acc
    return flat[:pos], flat[pos:]


def _same(part, x, y):
    """是不是同一条棱。COM 包装对象每次取到的不是同一个 Python 对象，比持久引用。
    12-12 真机（318，P099 毛坯）：IEdge 没有 IsSame（getattr 得 None，调用报错）；同一条棱从两个面取到，
    GetPersistReference3 的字节完全相同；ISldWorks.IsSame 也能判断，但这里拿不到 ISldWorks。"""
    if x is y:
        return True
    try:
        ext = part.Extension
        return bytes(ext.GetPersistReference3(x)) == bytes(ext.GetPersistReference3(y))
    except Exception:
        return False


def enumerate_by_all_edges(part, diameters, tol=0.02, parallel_cos=0.999, get_member=None):
    """旧写法的判据：遍历实体全部棱，逐条取相邻两面判断，返回 [(edge, key)]，每条棱一项。

    慢（P099 毛坯约 60 s），只用于独立复核 enumerate_intersection_edges 有没有漏棱或剩棱。"""
    gm = get_member or _default_get_member()
    out, seen = [], set()
    for body in part.GetBodies2(0, False):
        for edge in gm(body, "GetEdges") or ():
            if not _is_intersection(edge, diameters, tol, parallel_cos, gm):
                continue
            out.append((edge, _unique_key(_edge_mid_mm(edge, gm), seen)))
    return out


def select_edges(part, keys, edges=None, nodisp=None, mids=None, get_member=None, id_tol_mm=0.01):
    """选中棱并返回选中数量；按坐标选时还核对选到的棱就是目标（参考点距离 ≤ id_tol_mm），核对不上返回 -1。

    edges 为 {key: IEdge} 时按对象选；否则按 mids（{key: 参考点 mm}，缺省退回 key）坐标选。
    撞 key 时 key 是带序号的 4 元组（见 _unique_key），坐标只取前 3 个分量。
    注意：真机（12-09 318，P099 的 28 条相贯棱）上坐标选只选中 8 条且选到的是别处的棱，
    参考点是起终点连线中点，不一定在棱上，按它坐标选更不可靠。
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
            x, y, z = (v / 1000 for v in (mids or {}).get(key, key)[:3])
            part.Extension.SelectByID2("", "EDGE", x, y, z, True, 0, nodisp(), 0)
    sm = part.SelectionManager
    n = sm.GetSelectedObjectCount2(-1)
    if edges is None and n == len(keys):
        targets = [(mids or {}).get(k, k)[:3] for k in keys]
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
    obj = part.Extension.GetObjectByPersistReference3(pid, err)
    _default_resolve.last_err = err.value               # 解析不到时 fillet_edge_groups 记进日志
    return obj


def _edge_alive(edge, mid, get_member=None, tol_mm=0.01):
    """缓存的 IEdge 还能用：能读出参考点，且仍是原来的那条（中点差 ≤ tol_mm）。
    倒角失败回滚或倒成功后，部分旧 IEdge 会失效（读参数抛异常）或被裁短（参考点移动）。
    不知道原中点时只检查能读出。"""
    try:
        m = _edge_mid_mm(edge, get_member or _default_get_member())
    except Exception:
        return False
    return mid is None or math.dist(m, mid) <= tol_mm


def fillet_edge_groups(part, keys, radii, *, diameters=None, enumerate_fn=None, fillet_fn=None,
                       select_fn=None, say=print, rounds=4, name_fmt="圆角_相贯棱_R{r:g}_{n:02d}", nbodies=None,
                       edges=None, alive_fn=None, persist_fn=None, resolve_fn=None, passes=2, pairs=None, ends=None):
    """对每个半径：成组倒角，失败对半拆分到单条。

    keys: 初始相贯棱 key 集合，或 {key: 参考点 mm}（枚举时 with_mid=True 得到）。
    edges: {key: IEdge}，与 keys 同一次枚举得到的对象；给全了就不再枚举，缺了就开头先枚举一次。
    pairs: {key: 圆柱对}（枚举时 with_pair=True 得到）。拆组时同一对圆柱上的棱不拆开，见 _split_half；缺了就按原顺序对半拆。
    ends: {key: (起点, 终点) mm}（枚举时 with_ends=True 得到）。同一对圆柱里再按端点相连分圈，切口只放在圈与圈之间；缺了不分圈。
    nbodies: 期望实体数，缺省为每次试倒前的实体数（多实体零件也能用）。
    diameters / enumerate_fn: 需要重新枚举时用，二选一。
    选棱：枚举时给每条棱记持久引用（persist_fn），每次试倒前用 resolve_fn 把引用解析成当前有效的 IEdge
    （失败回滚后旧 IEdge 会失效，引用仍有效），然后 Select4。解析到的棱不再核对中点：邻棱倒成功后它会被裁短、
    中点会变，但仍是要倒的那条（12-09 版因此每倒成功一次就重新枚举一遍，约 40 s）。
    引用解析不到说明棱已被倒掉或合并，直接从组里去掉，不枚举（日志记条数和 err）；解析抛异常（SW 忙、断连）按需要枚举处理；每轮结束后也只按引用判断哪些还在。
    所有半径过一遍后，只要有倒成功的就统一枚举一次核对（倒角会裁出新棱）；核对出还有剩，
    再按全部半径过一遍（最多 passes 遍）。全部倒成功时函数内只枚举这一次。
    只有取不到持久引用的棱才用缓存的 IEdge 加 alive_fn(edge, 中点) 核对，核对不上才在试倒前重新枚举。
    不按坐标选：真机上 SelectByID2 按点选棱只选中 28 条里的 8 条，且选到的是别处的棱。
    返回 {"features": 成功圆角特征数, "failed": {r: [key...]}, "remaining": 剩余相贯棱数,
    "enumerations": 函数内重新枚举的次数}。
    EnableFeatureTree 关闭期间执行，退出时恢复为原值；恢复失败会抛出。回滚失败（FilletRollbackError）直接停止。
    """
    if enumerate_fn is None:
        enumerate_fn = lambda p: enumerate_intersection_edges(p, diameters, with_mid=True, with_pair=True, with_ends=True)
    fillet_fn = fillet_fn or (lambda p, r: fillet_selected(p, r, nbodies=nbodies))
    select_fn = select_fn or select_edges
    mids = dict(keys) if isinstance(keys, dict) else {}   # key -> 参考点
    alive_fn = alive_fn or (lambda e, m: _edge_alive(e, m))
    persist_fn = persist_fn or _default_persist
    resolve_fn = resolve_fn or _default_resolve
    state = {"count": 0, "enums": 0}
    done = set()                                          # 本次倒成功的 key（枚举刷新后清空）
    cache = {}                                            # key -> IEdge，最近一次枚举或解析的结果
    pids = {}                                             # key -> 持久引用
    pairs = dict(pairs or {})                             # key -> 圆柱对
    ends = dict(ends or {})                               # key -> (起点, 终点) mm
    drops = []                                            # 本次判断中从组里丢掉的棱的原因

    def report(where):
        if drops:
            say("  %s 丢 %d 条：%s" % (where, len(drops), "，".join(
                "%s ×%d" % (r, drops.count(r)) for r in sorted(set(drops)))))
            drops.clear()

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
        state["enums"] += 1
        items = enumerate_fn(part)
        mids.clear()
        mids.update((it[1], it[2]) for it in items if len(it) > 2)
        pairs.clear()
        pairs.update((it[1], it[3]) for it in items if len(it) > 3 and it[3] is not None)
        ends.clear()
        ends.update((it[1], it[4]) for it in items if len(it) > 4 and it[4] is not None)
        cache.clear()
        pids.clear()
        done.clear()
        for it in items:
            remember(it[1], it[0])
        return cache

    def current(key):
        """返回 (IEdge 或 None, 是否需要重新枚举)。引用解析不到 = 棱已不存在，不需要枚举。"""
        if key not in cache:
            return None, False
        if key in pids:
            try:
                edge = resolve_fn(part, pids[key])
            except Exception as e:                       # SW 忙、COM 断连：不能当成棱已不存在
                drops.append("解析异常 %s" % type(e).__name__)
                return None, True
            if edge is not None:
                cache[key] = edge
            else:
                drops.append("引用解析不到 err=%s" % getattr(resolve_fn, "last_err", "?"))
            return edge, False
        edge = cache[key]
        if alive_fn(edge, mids.get(key)):
            return edge, False
        return None, True

    for _k, _e in (edges or {}).items():
        remember(_k, _e)
    if any(k not in cache for k in keys):               # 没给 IEdge 的 key 先枚举一次取对象
        refresh()

    def attempt(group, r, failed):
        group = [k for k in group]
        if not group:
            return
        objs, stale = {}, False
        for k in group:
            e, need = current(k)
            stale = stale or need
            if e is not None:
                objs[k] = e
        if stale:                                       # 只有没持久引用的棱失效时才会走到这里
            refresh()
            objs = {k: cache[k] for k in group if k in cache}
        report("试倒前")
        group = [k for k in group if k in objs]         # 已不存在的（被倒掉或合并）直接丢
        if not group:
            return
        n = select_fn(part, group, objs)
        if n != len(group):
            n = -1                                      # 对象选择数量对不上，按失败处理
        f = fillet_fn(part, r) if n == len(group) else None
        say("  组 %d 条 R%g %s" % (len(group), r, "成功" if f is not None else "失败"))
        if f is not None:
            state["count"] += 1
            done.update(group)                          # 倒成功的棱已经没了
            f.Name = name_fmt.format(r=r, n=state["count"])
            return
        if len(group) == 1:
            failed.append(group[0])
            return
        left, right = _split_half(group, pairs, ends)
        attempt(left, r, failed)
        attempt(right, r, failed)

    def survivors(ks):
        """倒完一轮后还在的棱：持久引用还能解析的。没持久引用的棱失效时退回枚举。"""
        out, need_enum = [], False
        for k in ks:
            if k in done:
                continue
            e, need = current(k)
            need_enum = need_enum or need
            if e is not None:
                out.append(k)
        report("本轮后")
        return list(refresh()) if need_enum else out

    failed_all = {}
    cur = list(keys)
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
        for _pass in range(passes):
            changed = False
            for r in radii:
                failed = failed_all.setdefault(r, [])
                for _ in range(rounds):
                    todo = [k for c in _chain_order(cur, pairs, ends) for k in c if k not in failed]
                    if not todo:
                        break
                    before = state["count"]
                    attempt(todo, r, failed)
                    if state["count"] == before:
                        break
                    changed = True
                    cur = survivors(cur)
                say("R%g 后剩 %d" % (r, len(cur)))
                if not cur:
                    break
            if not changed:
                break                                   # 本遍一条没倒成，拓扑没变，cur 就是实际剩余
            cur = list(refresh())                       # 倒角会裁出新棱、合并棱：统一枚举一次核对
            say("枚举核对剩 %d" % len(cur))
            if not cur:
                break
    finally:
        if orig is not None:
            try:
                fm.EnableFeatureTree = orig
            except Exception as e:
                say("恢复特征树失败，请手动打开 EnableFeatureTree", e)
                raise
    return {"features": state["count"], "failed": failed_all, "remaining": len(cur), "enumerations": state["enums"]}
