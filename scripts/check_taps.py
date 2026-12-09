"""检查 STEP 模型中螺纹底孔到真空孔和其他螺纹底孔的壁厚。"""

import argparse
from dataclasses import dataclass
from itertools import combinations, product
from math import hypot, isclose


@dataclass(frozen=True)
class _CylinderFace:
    shape: object
    diameter: float
    center: tuple[float, float, float]
    bounds: tuple[tuple[float, float, float], tuple[float, float, float]]
    axis_origin: tuple[float, float, float]
    axis_direction: tuple[float, float, float]


def _box_gap(first, second):
    return hypot(*(
        max(0.0, a_min - b_max, b_min - a_max)
        for a_min, a_max, b_min, b_max in zip(*first.bounds, *second.bounds)
    ))


def _cross_norm(a, b):
    ax, ay, az = a
    bx, by, bz = b
    return hypot(ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx)


def _same_hole(first, second):
    # 相交方向的轴线即使距离为零，也属于不同的孔。
    if _cross_norm(first.axis_direction, second.axis_direction) > 1e-6:
        return False
    offset = tuple(a - b for a, b in zip(first.axis_origin, second.axis_origin))
    return _cross_norm(offset, first.axis_direction) < 1.0 and _box_gap(first, second) <= 1e-6


def _check_faces(faces, distance, tap_diameters, vacuum_diameters, limits,
                 *, near_gap, drill_tip, group_fn):
    taps = []
    vacuums = []
    diameters = set(tap_diameters)
    vacuum_sizes = set(vacuum_diameters)
    all_sizes = diameters | vacuum_sizes
    shared_sizes = diameters & vacuum_sizes
    to_vacuum = {}
    for face in faces:
        matches = [
            size for size in all_sizes
            if isclose(face.diameter, size, rel_tol=0.0, abs_tol=1e-4)
        ]
        if not matches:
            continue
        if len(matches) > 1 or matches[0] in shared_sizes:
            raise ValueError(f"圆柱面直径 {face.diameter:g} mm 无法唯一分类")
        size = matches[0]
        if size in diameters:
            group = group_fn(face.center) if group_fn is not None else f"{size:g}"
            taps.append((face, size, group))
            to_vacuum.setdefault(group, {"min_mm": None, "tap_d": None, "vac_d": None, "at": None})
        else:
            vacuums.append((face, size))

    for (tap, tap_d, group), (vacuum, vac_d) in product(taps, vacuums):
        if _box_gap(tap, vacuum) >= near_gap:
            continue
        measured, at = distance(tap.shape, vacuum.shape)
        wall = measured - drill_tip.get(tap_d, 0.0)
        minimum = to_vacuum[group]["min_mm"]
        if minimum is None or wall < minimum:
            to_vacuum[group] = {"min_mm": wall, "tap_d": tap_d, "vac_d": vac_d, "at": at}

    between = {"min_mm": None, "tap_d": None, "other_tap_d": None, "at": None}
    for (first, first_d, _), (second, second_d, _) in combinations(taps, 2):
        if _same_hole(first, second):
            continue
        wall, at = distance(first.shape, second.shape)
        if between["min_mm"] is None or wall < between["min_mm"]:
            between = {"min_mm": wall, "tap_d": first_d, "other_tap_d": second_d, "at": at}

    result = {
        "to_vacuum": to_vacuum,
        "between_taps": between,
        "counts": {"tap_faces": len(taps), "vacuum_faces": len(vacuums)},
    }
    if limits is not None:
        reasons = []
        if "to_vacuum_min" in limits:
            for group, row in to_vacuum.items():
                _check_limit(f"螺纹孔到真空孔（{group}）", row["min_mm"], limits["to_vacuum_min"], reasons)
            if not to_vacuum:
                reasons.append("螺纹孔到真空孔：未匹配到螺纹孔面")
        if "between_min" in limits:
            _check_limit("螺纹孔之间", between["min_mm"], limits["between_min"], reasons)
        result.update(passed=not reasons, reasons=reasons)
    return result


def _check_limit(label, measured, limit, reasons):
    if measured is None:
        reasons.append(f"{label}：没有可测量的孔对")
    elif measured < limit and not isclose(measured, limit, rel_tol=0.0, abs_tol=1e-7):
        reasons.append(f"{label}：{measured:.6g} mm 小于阈值 {limit:g} mm")


def tap_wall_check(step_path, tap_diameters, vacuum_diameters, limits, *,
                   near_gap=6.0, drill_tip=None, group_fn=None):
    """读取 STEP 模型并测量孔壁间的最短距离，长度均以毫米计。

    参数:
        step_path: STEP 文件路径。
        tap_diameters: 螺纹底孔直径集合。
        vacuum_diameters: 真空孔直径集合。每个圆柱面必须能唯一匹配一种直径。
        limits: 可选阈值字典，键为 to_vacuum_min 和 between_min。传 None 仅测量。
        near_gap: 真空孔与底孔的包围盒间隙须小于此值才测量。设定阈值时，
            此值应至少覆盖到真空孔的阈值与最大钻尖伸出量之和。
        drill_tip: 底孔标称直径到钻尖伸出量的映射。实际钻头有 118° 钻尖，
            默认不扣减。提供映射时只扣减到真空孔的测值，保留负值。
        group_fn: 接收螺纹孔圆柱面的中心坐标 (x, y, z)，返回分组字符串。
            默认使用螺纹底孔直径字符串。

    返回:
        to_vacuum 按组记录最小壁厚，between_taps 记录底孔间最小壁厚，
        counts 记录匹配的圆柱面数。at 是最短距离在第一张底孔面上的点，
        钻尖扣减不改变此坐标。无可测孔对时 min_mm 为 None；
        提供对应阈值时视为失败。提供 limits 时同时返回 passed 和 reasons。
    """
    try:
        from build123d import GeomType, import_step
        from OCP.BRepAdaptor import BRepAdaptor_Surface
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape
        from OCP.TopAbs import TopAbs_REVERSED
    except ImportError as exc:
        raise ImportError("tap_wall_check 需要 build123d 和 OCP，请运行 python -m pip install build123d") from exc

    def read_faces():
        for face in import_step(str(step_path)).faces():
            shape = face.wrapped
            if face.geom_type != GeomType.CYLINDER or shape.Orientation() != TopAbs_REVERSED:
                continue
            cylinder = BRepAdaptor_Surface(shape).Cylinder()
            axis = cylinder.Axis()
            bounds = face.bounding_box()
            yield _CylinderFace(
                shape, 2 * cylinder.Radius(), tuple(face.center()),
                (tuple(bounds.min), tuple(bounds.max)),
                axis.Location().Coord(), axis.Direction().Coord(),
            )

    def distance(first, second):
        extrema = BRepExtrema_DistShapeShape(first, second)
        if not extrema.IsDone():
            raise RuntimeError("OCP 无法计算孔面间的最短距离")
        return extrema.Value(), extrema.PointOnShape1(1).Coord()

    return _check_faces(
        read_faces(), distance, tap_diameters, vacuum_diameters, limits,
        near_gap=near_gap, drill_tip=drill_tip or {}, group_fn=group_fn,
    )


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", help="STEP 文件路径")
    parser.add_argument("--tap", nargs="+", type=float, required=True, help="螺纹底孔直径（mm）")
    parser.add_argument("--vac", nargs="+", type=float, required=True, help="真空孔直径（mm）")
    parser.add_argument("--to-vacuum-min", type=float, help="到真空孔的最小壁厚（mm）")
    parser.add_argument("--between-min", type=float, help="底孔间的最小壁厚（mm）")
    parser.add_argument("--near-gap", type=float, default=6.0, help="真空孔包围盒间隙上限（mm）")
    args = parser.parse_args()
    limits = {
        key: value for key, value in (
            ("to_vacuum_min", args.to_vacuum_min), ("between_min", args.between_min)
        ) if value is not None
    }
    try:
        result = tap_wall_check(args.step, args.tap, args.vac, limits or None, near_gap=args.near_gap)
    except ImportError as exc:
        parser.error(str(exc))

    print("检查\t分组\t壁厚 (mm)\t底孔 Ø (mm)\t对侧孔 Ø (mm)\t位置 (mm)")
    rows = [
        ("到真空孔", group, row, row["vac_d"])
        for group, row in result["to_vacuum"].items()
    ]
    between = result["between_taps"]
    rows.append(("底孔之间", "-", between, between["other_tap_d"]))
    for label, group, row, other_d in rows:
        if row["min_mm"] is None:
            print(f"{label}\t{group}\t-\t-\t-\t-")
        else:
            at = ", ".join(f"{coordinate:.3f}" for coordinate in row["at"])
            print(f"{label}\t{group}\t{row['min_mm']:.3f}\t{row['tap_d']:g}\t{other_d:g}\t({at})")
    counts = result["counts"]
    print(f"底孔面 {counts['tap_faces']}，真空孔面 {counts['vacuum_faces']}")
    if "passed" in result:
        print("PASS" if result["passed"] else "FAIL")
        for reason in result["reasons"]:
            print(reason)
        return int(not result["passed"])
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
