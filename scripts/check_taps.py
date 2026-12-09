"""检查 STEP 模型中螺纹底孔到真空孔和其他螺纹底孔的壁厚。"""

import argparse
from dataclasses import dataclass
from itertools import combinations, product
from math import hypot, isclose


_GEOM_TOL = 1e-6


@dataclass(frozen=True)
class _CylinderFace:
    shape: object
    diameter: float
    axis_start: tuple[float, float, float]
    axis_end: tuple[float, float, float]
    axis_direction: tuple[float, float, float]
    solid: int = 0


@dataclass
class _Hole:
    faces: list[_CylinderFace]
    diameter: float

    @property
    def ends(self):
        direction = self.faces[0].axis_direction
        points = [point for face in self.faces for point in (face.axis_start, face.axis_end)]
        points.sort(key=lambda point: _projection(point, (0, 0, 0), direction))
        return points[0], points[-1]

    @property
    def center(self):
        start, end = self.ends
        return tuple((a + b) / 2 for a, b in zip(start, end))


def _projection(point, origin, direction):
    return sum((value - base) * axis for value, base, axis in zip(point, origin, direction))


def _cross_norm(a, b):
    ax, ay, az = a
    bx, by, bz = b
    return hypot(ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx)


def _same_hole(first, second):
    if first.solid != second.solid or abs(first.diameter - second.diameter) > 1e-4:
        return False
    direction = first.axis_direction
    if _cross_norm(direction, second.axis_direction) > _GEOM_TOL:
        return False
    offset = tuple(a - b for a, b in zip(second.axis_start, first.axis_start))
    if _cross_norm(direction, offset) > _GEOM_TOL:
        return False
    length = _projection(first.axis_end, first.axis_start, direction)
    low, high = sorted(_projection(point, first.axis_start, direction)
                       for point in (second.axis_start, second.axis_end))
    return low <= length + _GEOM_TOL and high >= -_GEOM_TOL


def _merge_faces(faces):
    holes = []
    for face, diameter in faces:
        merged = [face]
        remaining = []
        for hole in holes:
            if any(_same_hole(face, member) for member in hole.faces):
                merged.extend(hole.faces)
            else:
                remaining.append(hole)
        holes = remaining + [_Hole(merged, diameter)]
    return sorted(holes, key=lambda hole: (hole.center, hole.diameter))


def _drill_bottom(hole, inside):
    start, end = hole.ends
    axis = hole.faces[0].axis_direction
    # 沿轴越过两端探测材料，只有一端封闭时才有明确的钻进方向。
    capped = []
    for point, sign in ((start, -1), (end, 1)):
        direction = tuple(sign * value for value in axis)
        probe = tuple(value + 10 * _GEOM_TOL * step for value, step in zip(point, direction))
        if inside(hole.faces[0].solid, probe):
            capped.append((point, direction))
    return capped[0] if len(capped) == 1 else None


def _closest(first, second, distance, tip=0.0, bottom=None):
    candidates = (
        sample
        for a, b in product(first.faces, second.faces)
        for sample in distance(a.shape, b.shape)
    )
    minimum = float("inf")
    nearest = []
    for measured, at, opposite in candidates:
        if measured < minimum:
            minimum = measured
            nearest = [sample for sample in nearest if sample[0] <= minimum + _GEOM_TOL]
        if measured <= minimum + _GEOM_TOL:
            nearest.append((measured, at, opposite))

    def adjusted(sample):
        measured, at, opposite = sample
        if bottom is not None:
            plane, direction = bottom
            if (abs(_projection(at, plane, direction)) <= _GEOM_TOL
                    and _projection(opposite, plane, direction) > _GEOM_TOL):
                measured -= tip
        return measured, at

    return min(map(adjusted, nearest))


def _check_faces(faces, distance, tap_diameters, vacuum_diameters, limits,
                 *, drill_tip, group_fn, inside):
    tap_faces = []
    vacuum_faces = []
    diameters = set(tap_diameters)
    vacuum_sizes = set(vacuum_diameters)
    all_sizes = diameters | vacuum_sizes
    shared_sizes = diameters & vacuum_sizes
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
        (tap_faces if size in diameters else vacuum_faces).append((face, size))

    taps = _merge_faces(tap_faces)
    vacuums = _merge_faces(vacuum_faces)
    to_vacuum = {}
    for tap in taps:
        tap_d = tap.diameter
        group = group_fn(tap.center) if group_fn is not None else f"{tap_d:g}"
        row = to_vacuum.setdefault(
            group, {"min_mm": None, "tap_d": None, "vac_d": None, "at": None},
        )
        tip = drill_tip.get(tap_d, 0.0)
        bottom = _drill_bottom(tap, inside) if tip else None
        for vacuum in vacuums:
            wall, at = _closest(tap, vacuum, distance, tip, bottom)
            if row["min_mm"] is None or wall < row["min_mm"]:
                row.update(min_mm=wall, tap_d=tap_d, vac_d=vacuum.diameter, at=at)

    between = {"min_mm": None, "tap_d": None, "other_tap_d": None, "at": None}
    for first, second in combinations(taps, 2):
        wall, at = _closest(first, second, distance)
        if between["min_mm"] is None or wall < between["min_mm"]:
            between.update(min_mm=wall, tap_d=first.diameter, other_tap_d=second.diameter, at=at)

    result = {
        "to_vacuum": to_vacuum,
        "between_taps": between,
        "counts": {"tap_holes": len(taps), "vacuum_holes": len(vacuums)},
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
                   drill_tip=None, group_fn=None):
    """按直径识别 STEP 中的底孔和真空孔，返回毫米壁厚、孔数和最近点。

    group_fn 接收每个底孔的轴向中点，默认按直径分组。limits 可指定
    to_vacuum_min 和 between_min，返回 passed 和 reasons。
    默认未含钻尖。drill_tip 按底孔直径给出 118° 钻尖伸出量，仅在真空孔
    最近点位于盲孔底面外且与孔底边缘最近时扣减。
    """
    try:
        from build123d import GeomType, import_step
        from OCP.BRepAdaptor import BRepAdaptor_Surface
        from OCP.BRepExtrema import BRepExtrema_DistShapeShape
        from OCP.TopAbs import TopAbs_REVERSED
    except ImportError as exc:
        raise ImportError("tap_wall_check 需要 build123d 和 OCP，请运行 python -m pip install build123d") from exc

    solids = import_step(str(step_path)).solids()

    def read_faces():
        for index, solid in enumerate(solids):
            for face in solid.faces():
                shape = face.wrapped
                if face.geom_type != GeomType.CYLINDER or shape.Orientation() != TopAbs_REVERSED:
                    continue
                surface = BRepAdaptor_Surface(shape)
                cylinder = surface.Cylinder()
                direction = cylinder.Axis().Direction().Coord()
                start = surface.Value(0, surface.FirstVParameter()).Coord()
                end = surface.Value(0, surface.LastVParameter()).Coord()
                origin = cylinder.Location().Coord()
                axis_start, axis_end = (
                    tuple(base + along * axis for base, axis in zip(origin, direction))
                    for along in (_projection(point, origin, direction) for point in (start, end))
                )
                yield _CylinderFace(shape, 2 * cylinder.Radius(), axis_start, axis_end, direction, index)

    def distance(first, second):
        extrema = BRepExtrema_DistShapeShape(first, second)
        if not extrema.IsDone():
            raise RuntimeError("OCP 无法计算孔面间的最短距离")
        for index in range(1, extrema.NbSolution() + 1):
            yield extrema.Value(), extrema.PointOnShape1(index).Coord(), extrema.PointOnShape2(index).Coord()

    return _check_faces(
        read_faces(), distance, tap_diameters, vacuum_diameters, limits,
        drill_tip=drill_tip or {}, group_fn=group_fn,
        inside=lambda index, point: solids[index].is_inside(point),
    )


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", help="STEP 文件路径")
    parser.add_argument("--tap", nargs="+", type=float, required=True, help="螺纹底孔直径（mm）")
    parser.add_argument("--vac", nargs="+", type=float, required=True, help="真空孔直径（mm）")
    parser.add_argument("--to-vacuum-min", type=float, help="到真空孔的最小壁厚（mm）")
    parser.add_argument("--between-min", type=float, help="底孔间的最小壁厚（mm）")
    args = parser.parse_args()
    limits = {
        key: value for key, value in (
            ("to_vacuum_min", args.to_vacuum_min), ("between_min", args.between_min)
        ) if value is not None
    }
    try:
        result = tap_wall_check(args.step, args.tap, args.vac, limits or None)
    except ImportError as exc:
        parser.error(str(exc))

    print("检查\t分组\t壁厚 (mm，未含钻尖)\t底孔 Ø (mm)\t对侧孔 Ø (mm)\t位置 (mm)")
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
    print(f"底孔 {counts['tap_holes']}，真空孔 {counts['vacuum_holes']}")
    if "passed" in result:
        print("PASS" if result["passed"] else "FAIL")
        for reason in result["reasons"]:
            print(reason)
        return int(not result["passed"])
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
