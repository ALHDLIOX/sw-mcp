import subprocess
import sys

import pytest

from scripts.check_taps import _CylinderFace, _check_faces, tap_wall_check


def _face(name, diameter, x, *, direction=(0, 0, 1)):
    return _CylinderFace(
        name, diameter,
        tuple(value - axis * 2 for value, axis in zip((x, 0, 0), direction)),
        tuple(value + axis * 2 for value, axis in zip((x, 0, 0), direction)),
        direction,
    )


def test_classification_grouping_thresholds_and_tip():
    faces = [
        _face("tap1", 5.00001, 0),
        _face("tap1-half", 5, 0, direction=(0, 0, -1)),
        _face("tap2", 3, 5.5),
        _face("vacuum", 6, -8),
        _face("unrelated", 10, 0),
    ]
    measurements = {
        ("tap1", "vacuum"): (2.5, (1, 2, 2), (1, 2, 4.5)),
        ("tap1-half", "vacuum"): (3.5, (1, 2, 0), (1, 5.5, 0)),
        ("tap2", "vacuum"): (8, (4, 0, 0), (-4, 0, 0)),
        ("tap1", "tap2"): (1.5, (2.5, 0, 0), (4, 0, 0)),
        ("tap1-half", "tap2"): (2, (2, 0, 0), (4, 0, 0)),
    }
    centers = []
    result = _check_faces(
        faces, lambda first, second: [measurements[first, second]],
        [5, 3], {6}, {"to_vacuum_min": 2, "between_min": 1.5},
        drill_tip={5: 1}, group_fn=lambda center: centers.append(center) or "同组",
        inside=lambda _, point: point[2] > 2,
    )
    assert centers == [(0, 0, 0), (5.5, 0, 0)]
    assert result["counts"] == {"tap_holes": 2, "vacuum_holes": 1}
    assert result["to_vacuum"] == {
        "同组": {"min_mm": 1.5, "tap_d": 5, "vac_d": 6, "at": (1, 2, 2)}
    }
    assert result["between_taps"] == {
        "min_mm": 1.5, "tap_d": 5, "other_tap_d": 3, "at": (2.5, 0, 0),
    }
    assert result["passed"] is False
    assert len(result["reasons"]) == 1
    assert "同组" in result["reasons"][0]


def test_default_groups_and_missing_pairs():
    faces = [_face("tap1", 3, 0), _face("tap2", 5, 8)]
    result = _check_faces(
        faces, lambda *_: [(0.5, (0, 0, 0), (0.5, 0, 0))], {3, 5}, {6},
        {"to_vacuum_min": 0.5, "between_min": 0.5},
        drill_tip={}, group_fn=None, inside=None,
    )
    assert set(result["to_vacuum"]) == {"3", "5"}
    assert all(row["min_mm"] is None for row in result["to_vacuum"].values())
    assert result["passed"] is False
    assert len(result["reasons"]) == 2


def test_intersecting_axes_are_not_same_hole():
    faces = [_face("tap1", 3, 0), _face("tap2", 3, 0, direction=(1, 0, 0))]
    result = _check_faces(
        faces, lambda *_: [(0, (0, 0, 0), (0, 0, 0))], {3}, set(), {"between_min": 1},
        drill_tip={}, group_fn=None, inside=None,
    )
    assert result["between_taps"]["min_mm"] == 0
    assert result["passed"] is False


def test_missing_optional_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "build123d", None)
    with pytest.raises(ImportError, match="需要 build123d 和 OCP"):
        tap_wall_check("unused.step", {3}, {6}, None)


def test_step_round_trip_and_cli(tmp_path):
    cad = pytest.importorskip("build123d")
    part = cad.Box(30, 20, 4)
    for x, diameter in [(-7, 6), (0, 4), (6, 3)]:
        part -= cad.Pos(x, 0, 0) * cad.Cylinder(diameter / 2, 8)
    step = tmp_path / "box.step"
    assert cad.export_step(part, step)

    result = tap_wall_check(
        step, {4, 3}, {6}, {"to_vacuum_min": 1.5, "between_min": 2.5},
        drill_tip={4: 0.5}, group_fn=lambda _: "全部",
    )
    assert result["counts"] == {"tap_holes": 2, "vacuum_holes": 1}
    assert result["to_vacuum"]["全部"]["min_mm"] == pytest.approx(2.0)
    assert result["between_taps"]["min_mm"] == pytest.approx(2.5)
    assert result["passed"] is True

    cli = subprocess.run(
        [sys.executable, "-m", "scripts.check_taps", str(step), "--tap", "4", "3",
         "--vac", "6", "--to-vacuum-min", "2.1", "--between-min", "2.5"],
        capture_output=True, text=True, check=False,
    )
    assert cli.returncode == 1, cli.stderr
    assert "2.000" in cli.stdout
    assert "FAIL" in cli.stdout
    assert "未含钻尖" in cli.stdout


def test_split_cylinder_keeps_physical_hole_and_group(tmp_path):
    cad = pytest.importorskip("build123d")
    from OCP.BRepFeat import BRepFeat_SplitShape

    part = cad.Box(30, 24, 4) - cad.Cylinder(2, 8) - cad.Pos(0, 7, 0) * cad.Cylinder(3, 8)
    tap = next(face for face in part.faces() if face.geom_type == cad.GeomType.CYLINDER
               and face.radius == pytest.approx(2))
    split = BRepFeat_SplitShape(part.wrapped)
    edge = cad.Edge.make_line((-2, 0, -2), (-2, 0, 2))
    split.Add(edge.wrapped, tap.wrapped)
    split.Build()
    assert split.IsDone()
    split_part = cad.Compound.cast(split.Shape())
    results = []
    for name, model, count in (("whole", part, 2), ("split", split_part, 3)):
        path = tmp_path / f"{name}.step"
        assert cad.export_step(model, path)
        assert len(cad.import_step(path).faces().filter_by(cad.GeomType.CYLINDER)) == count
        results.append(tap_wall_check(
            path, {4}, {6}, None, group_fn=lambda center: "轴线" if abs(center[1]) < 0.1 else "侧面",
        ))
    for result in results:
        assert result["counts"] == {"tap_holes": 1, "vacuum_holes": 1}
        assert set(result["to_vacuum"]) == {"轴线"}
        assert result["to_vacuum"]["轴线"]["min_mm"] == pytest.approx(2)
    assert results[0]["to_vacuum"]["轴线"]["at"] == pytest.approx(results[1]["to_vacuum"]["轴线"]["at"])


def test_oblique_hole_pair_outside_old_cutoff(tmp_path):
    cad = pytest.importorskip("build123d")
    part = cad.Box(40, 20, 4)
    part -= cad.Pos(-10, 0, 0) * cad.Cylinder(3, 10)
    part -= cad.Pos(10, 0, 0) * cad.Rot(0, 35, 0) * cad.Cylinder(2, 10)
    path = tmp_path / "oblique.step"
    assert cad.export_step(part, path)
    result = tap_wall_check(path, {4}, {6}, {"to_vacuum_min": 20})
    assert 6 < result["to_vacuum"]["4"]["min_mm"] < 20
    assert result["passed"] is False


@pytest.mark.parametrize("facing_bottom", [True, False])
def test_tip_only_reduces_distance_past_blind_hole_bottom(tmp_path, facing_bottom):
    cad = pytest.importorskip("build123d")
    part = cad.Box(30, 20, 12) - cad.Pos(0, 0, 5) * cad.Cylinder(2, 6)
    if facing_bottom:
        part -= cad.Pos(0, 0, -5) * cad.Cylinder(3, 6)
    else:
        part -= cad.Pos(7, 0, 0) * cad.Cylinder(3, 14)
    path = tmp_path / "blind.step"
    assert cad.export_step(part, path)
    raw = tap_wall_check(path, {4}, {6}, None)["to_vacuum"]["4"]["min_mm"]
    adjusted = tap_wall_check(path, {4}, {6}, None, drill_tip={4: 1})["to_vacuum"]["4"]["min_mm"]
    assert raw == pytest.approx(17 ** 0.5 if facing_bottom else 2)
    assert adjusted == pytest.approx(raw - (1 if facing_bottom else 0))
