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


def move_one(model):
    return edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [0.04, 0]}])


def test_enter_raises_after_activation(model):
    enter = model.EditSketch

    def failing_enter():
        enter()
        raise RuntimeError("COM error")

    model.EditSketch = failing_enter
    with pytest.raises(RuntimeError, match="COM error"):
        move_one(model)
    model.points[0].SetCoords.assert_not_called()
    check_exit(model)


def test_inactive_after_entry(model):
    model.EditSketch = lambda: None
    with pytest.raises(RuntimeError, match="Failed to enter"):
        move_one(model)
    model.points[0].SetCoords.assert_not_called()
    model.SketchManager.InsertSketch.assert_not_called()


def test_existing_sketch_untouched(model):
    model.EditSketch()
    with pytest.raises(RuntimeError, match="current sketch"):
        move_one(model)
    model.SketchManager.InsertSketch.assert_not_called()


def test_exit_ineffective(model):
    mgr = model.SketchManager
    mgr.InsertSketch.side_effect = None
    with pytest.raises(RuntimeError, match="Failed to exit"):
        move_one(model)
    assert mgr.InsertSketch.call_count == 2
    assert mgr.AddToDB is False
    model.EditRebuild3.assert_not_called()


def test_dynamic_edit_property(model):
    class DynamicModel:
        EditSketch = property(lambda self: model.EditSketch())

    dynamic = DynamicModel()
    vars(dynamic).update({k: v for k, v in vars(model).items() if k != "EditSketch"})
    assert move_one(dynamic)["exited_sketch"]
    check_exit(model)


def test_small_move_snaps_back(model):
    model.EditRebuild3.side_effect = lambda: setattr(model.points[0], "X", 0) or True
    with pytest.raises(RuntimeError, match=r"requested .*0\.04.*actual .*0\.0"):
        move_one(model)
    check_exit(model)


def test_2d_rejects_late_nonzero_z_before_writes(model):
    with pytest.raises(ValueError, match="Z = 0"):
        edit_sketch_points(model, "草图1", [{"from": [0, 0], "to": [1, 0]},
                                         {"from": [10, 0], "to": [10, 0, 1]}])
    for point in model.points:
        point.SetCoords.assert_not_called()
