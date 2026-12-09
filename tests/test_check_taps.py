import subprocess
import sys

import pytest

from scripts.check_taps import _CylinderFace, _check_faces, tap_wall_check


def _face(name, diameter, x, *, direction=(0, 0, 1)):
    radius = diameter / 2
    return _CylinderFace(
        name, diameter, (x, 0, 0),
        ((x - radius, -radius, -2), (x + radius, radius, 2)),
        (x, 0, 0), direction,
    )


def test_classification_grouping_thresholds_and_tip():
    faces = [
        _face("tap1", 5.00001, 0),
        _face("tap1-half", 5, 0, direction=(0, 0, -1)),
        _face("tap2", 3, 5.5),
        _face("vacuum", 6, -8),
        _face("far-vacuum", 6, 30),
        _face("unrelated", 10, 0),
    ]
    measurements = {
        ("tap1", "vacuum"): 2.5,
        ("tap1-half", "vacuum"): 3.5,
        ("tap1", "tap2"): 1.5,
        ("tap1-half", "tap2"): 2,
    }

    def distance(first, second):
        return measurements[first, second], (1, 2, 3)

    # 未列入 measurements 的孔对不应调用精确距离函数。
    result = _check_faces(
        faces, distance, [5, 3], {6}, {"to_vacuum_min": 2, "between_min": 1.5},
        near_gap=6, drill_tip={5: 1},
        group_fn=lambda center: "同组" if center[0] < 6 else "远处",
    )
    assert result["counts"] == {"tap_faces": 3, "vacuum_faces": 2}
    assert result["to_vacuum"] == {
        "同组": {"min_mm": 1.5, "tap_d": 5, "vac_d": 6, "at": (1, 2, 3)}
    }
    assert result["between_taps"] == {
        "min_mm": 1.5, "tap_d": 5, "other_tap_d": 3, "at": (1, 2, 3),
    }
    assert result["passed"] is False
    assert len(result["reasons"]) == 1
    assert "同组" in result["reasons"][0]


def test_default_groups_and_missing_pairs():
    faces = [_face("tap1", 3, 0), _face("tap2", 5, 8), _face("vacuum", 6, -5)]
    result = _check_faces(
        faces, lambda *_: (0.5, (0, 0, 0)), {3, 5}, {6},
        {"to_vacuum_min": 0.5, "between_min": 0.5}, near_gap=7.5,
        drill_tip={}, group_fn=None,
    )
    assert result["to_vacuum"]["3"]["min_mm"] == 0.5
    assert result["to_vacuum"]["5"]["min_mm"] is None
    assert result["passed"] is False
    assert len(result["reasons"]) == 1
    assert "（5）" in result["reasons"][0]


def test_intersecting_axes_are_not_same_hole():
    faces = [_face("tap1", 3, 0), _face("tap2", 3, 0, direction=(1, 0, 0))]
    result = _check_faces(
        faces, lambda *_: (0, (0, 0, 0)), {3}, set(), {"between_min": 1},
        near_gap=6, drill_tip={}, group_fn=None,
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
    assert result["counts"] == {"tap_faces": 2, "vacuum_faces": 1}
    assert result["to_vacuum"]["全部"]["min_mm"] == pytest.approx(1.5)
    assert result["between_taps"]["min_mm"] == pytest.approx(2.5)
    assert result["passed"] is True

    cli = subprocess.run(
        [sys.executable, "-m", "scripts.check_taps", str(step), "--tap", "4", "3",
         "--vac", "6", "--to-vacuum-min", "2.1", "--between-min", "2.5",
         "--near-gap", "12"],
        capture_output=True, text=True, check=False,
    )
    assert cli.returncode == 1, cli.stderr
    assert "2.000" in cli.stdout
    assert "FAIL" in cli.stdout
