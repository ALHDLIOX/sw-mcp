from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

with patch("scripts.sw_preflight.import_com_dependencies", return_value=(None, None, None)):
    from scripts.sw_edit import edit_sketch_points


@pytest.fixture
def model():
    mgr = SimpleNamespace(ActiveSketch=None, AddToDB=False)
    points = []

    class Point:
        def __init__(self, x):
            self.X, self.Y, self.Z = x, 0, 0
            self.SetCoords = Mock(side_effect=self.move)

        def move(self, x, y, z):
            assert mgr.AddToDB and mgr.ActiveSketch is sketch
            self.X, self.Y, self.Z = x, y, z
            return True

    points.extend([Point(0), Point(0.010)])
    sketch = SimpleNamespace(GetSketchPoints2=lambda: points)
    feature = SimpleNamespace(Name="草图1", GetTypeName2="ProfileFeature", Select2=Mock(return_value=True))
    mgr.InsertSketch = Mock(side_effect=lambda rebuild: setattr(mgr, "ActiveSketch", None))
    return SimpleNamespace(FirstFeature=feature, SketchManager=mgr, points=points,
                           ClearSelection2=Mock(), EditSketch=lambda: setattr(mgr, "ActiveSketch", sketch),
                           EditRebuild3=Mock(return_value=True))


def check_exit(model):
    model.SketchManager.InsertSketch.assert_called_once_with(True)
    assert model.SketchManager.ActiveSketch is None
    assert model.SketchManager.AddToDB is False


def test_batch(model):
    result = edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [10, 0]},
                                              {"from": [10, 0], "to": [12, 4]}])
    model.points[0].SetCoords.assert_called_once_with(.01, 0, 0)
    model.points[1].SetCoords.assert_called_once_with(.012, .004, 0)
    check_exit(model)
    model.EditRebuild3.assert_called_once_with()
    assert result["rebuild_ok"] and result["exited_sketch"] and result["moved_count"] == 2
    assert result["points"][1] == dict(from_mm=[10, 0, 0], requested_to_mm=[12, 4, 0],
                                       actual_mm=[12, 4, 0], max_error_mm=0)


@pytest.mark.parametrize("x,reason", [(30, "0 matches"), (5, "2 matches"), (1, "duplicate")])
def test_preflight(model, x, reason):
    with pytest.raises(ValueError, match=reason + ".*nearest"):
        edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [3, 4]},
                                         {"from": [x, 0], "to": [4, 5]}], tolerance_mm=5)
    for point in model.points:
        point.SetCoords.assert_not_called()
    check_exit(model)


def test_constraint(model):
    def rebuild():
        assert model.SketchManager.ActiveSketch is None
        model.points[0].X = 0
        return True

    model.EditRebuild3.side_effect = rebuild
    with pytest.raises(RuntimeError, match="actual"):
        edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [4, 0]}])
    check_exit(model)


def test_failed_write(model):
    model.points[0].SetCoords = Mock(return_value=False)
    with pytest.raises(RuntimeError, match="SetCoords"):
        edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [4, 0]}])
    check_exit(model)


def test_3d(model):
    model.FirstFeature.GetTypeName2 = "3DProfileFeature"
    model.SketchManager.AddToDB = True
    model.points[0].Z = .003
    result = edit_sketch_points(model, "草图1", [{"from": [0, 0, 3], "to": [1, 2, -3]}])
    assert result["points"][0]["actual_mm"] == [1, 2, -3]
    assert model.SketchManager.AddToDB is True
