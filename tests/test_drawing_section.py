"""配方 section_views：投影纯函数、校验、假 COM 下的建图流程。"""

import copy
from pathlib import Path

import pytest

from scripts.drawing_recipe import load_recipe
from scripts.drawing_section import (
    build_section_views,
    cut_geometry,
    project_point,
    resolve_bounds,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/peek_bracket_drawing.json"
BOUNDS = ([-20, 0, 0], [20, 13, 40])  # 中心 (0, 6.5, 20)


@pytest.mark.parametrize(
    "view, point, expected",
    [
        ("Front", [10, 9.5, 5], [100 + 2 * 10, 50 + 2 * 3]),  # 右=+X 上=+Y
        ("Top", [10, 3, 30], [100 + 2 * 10, 50 - 2 * 10]),  # 右=+X 上=-Z
        ("Right", [4, 9.5, 30], [100 - 2 * 10, 50 + 2 * 3]),  # 右=-Z 上=+Y
    ],
)
def test_project_point_scale_two(view, point, expected):
    assert project_point(view, point, BOUNDS, [100, 50], 2.0) == pytest.approx(expected)


def test_bounds_center_maps_to_view_center():
    assert project_point("Front", [0, 6.5, 7], BOUNDS, [100, 50], 0.5) == pytest.approx([100, 50])


def _section(**over):
    s = {"label": "B", "parent": "Front", "cut": {"orientation": "vertical", "positionMm": 5},
         "direction": "right", "positionMm": [300, 187]}
    s.update(over)
    return s


def test_cut_geometry_vertical_front_spans_outline():
    cut = cut_geometry(_section(), "Front", BOUNDS, [100, 50], 2.0)
    assert cut["model_axis"] == "X"
    assert cut["start_mm"] == pytest.approx([110, 50 - 13 - 4])
    assert cut["end_mm"] == pytest.approx([110, 50 + 13 + 4])


def test_cut_geometry_horizontal_top_uses_z():
    s = _section(parent="Top", cut={"orientation": "horizontal", "positionMm": 30}, direction="down")
    cut = cut_geometry(s, "Top", BOUNDS, [100, 50], 2.0)
    assert cut["model_axis"] == "Z"
    assert cut["start_mm"][1] == pytest.approx(50 - 2 * 10)


def test_cut_outside_model_reports_range():
    with pytest.raises(ValueError, match=r"X -20~20.*Y 0~13.*Z 0~40"):
        cut_geometry(_section(cut={"orientation": "vertical", "positionMm": 25}), "Front", BOUNDS, [0, 0], 1)


def _recipe(**section_over):
    r = load_recipe(EXAMPLE)
    r["section_views"] = [_section(**section_over)]
    return r


@pytest.mark.parametrize(
    "mutation",
    [
        {"parent": "Isometric"},
        {"direction": "up"},  # 竖直切线不能朝上
        {"positionMm": [500, 100]},
        {"label": "b"},
    ],
)
def test_invalid_section_recipe_rejected(mutation):
    with pytest.raises(ValueError):
        load_recipe(_recipe(**mutation))


def test_duplicate_label_rejected():
    r = _recipe()
    r["section_views"].append(copy.deepcopy(r["section_views"][0]))
    with pytest.raises(ValueError, match="unique"):
        load_recipe(r)


def test_recipe_without_sections_unchanged():
    assert "section_views" not in load_recipe(EXAMPLE)


class FakeView:
    def __init__(self, name, pos_mm, scale):
        self.Name = name
        self.Position = [pos_mm[0] / 1000, pos_mm[1] / 1000]
        self.ScaleDecimal = scale
        self.UseSheetScale = 1

    def SetName2(self, name):
        self.Name = name


class FakeDrawing:
    def __init__(self):
        self.calls = []

    def ClearSelection2(self, *_):
        self.calls.append("clear")

    def ActivateView(self, name):
        self.calls.append(("activate", name))


def test_build_section_views_with_fake_com():
    recipe = _recipe(scale=1.0)
    drawing = FakeDrawing()
    views = {"Front": FakeView("Front", [180, 187], 2.0)}
    lines = []

    def cut_line(d, parent, start, end):
        lines.append((parent.Name, start, end))

    def section_view(d, label, pos, flip):
        assert label == "B" and pos == [300, 187] and flip is False
        return FakeView("raw", pos, 2.0)

    out = build_section_views(
        drawing, views, recipe, BOUNDS, create_cut_line=cut_line, create_section_view=section_view
    )
    assert lines[0][0] == "Front"
    assert lines[0][1] == pytest.approx([180 + 2 * 5, 187 - 13 - 4])
    assert out[0]["name"] == "Section_B" and "Section_B" in views
    assert out[0]["view_scale"] == 1.0 and out[0]["view_position_mm"] == pytest.approx([300, 187])


def test_flip_for_left_direction():
    recipe = _recipe(direction="left")
    seen = []
    build_section_views(
        FakeDrawing(), {"Front": FakeView("Front", [180, 187], 2.0)}, recipe, BOUNDS,
        create_cut_line=lambda *a: None,
        create_section_view=lambda d, label, pos, flip: seen.append(flip) or FakeView("r", pos, 2.0),
    )
    assert seen == [True]


def test_failed_section_creation_raises():
    with pytest.raises(RuntimeError, match="创建失败"):
        build_section_views(
            FakeDrawing(), {"Front": FakeView("Front", [180, 187], 2.0)}, _recipe(), BOUNDS,
            create_cut_line=lambda *a: None, create_section_view=lambda *a: None,
        )


def test_resolve_bounds_checks_cuts_before_drawing_exists():
    recipe = _recipe(cut={"orientation": "vertical", "positionMm": 99})
    with pytest.raises(ValueError, match="模型范围外"):
        resolve_bounds(recipe, None, read_bounds=lambda m: [[-20, 0, 0], [20, 13, 40]])
    ok = _recipe()
    assert resolve_bounds(ok, None, read_bounds=lambda m: [[-20, 0, 0], [20, 13, 40]]) == [[-20, 0, 0], [20, 13, 40]]


@pytest.mark.parametrize(
    "parent, orient, direction",
    [
        ("Front", "vertical", "right"),
        ("Top", "vertical", "right"),
        ("Right", "horizontal", "down"),
        ("Front", "horizontal", "down"),
    ],
)
def test_cut_runs_same_way_on_every_parent(parent, orient, direction):
    """同一种 orientation 的切线走向与父视图无关，翻转位只由 direction 决定。"""
    section = _section(parent=parent, cut={"orientation": orient, "positionMm": 5 if orient == "vertical" and parent != "Right" else 10}, direction=direction)
    if parent == "Right" and orient == "horizontal":
        section["cut"]["positionMm"] = 5  # Y
    cut = cut_geometry(section, parent, BOUNDS, [100, 50], 2.0)
    if orient == "vertical":
        assert cut["start_mm"][1] < cut["end_mm"][1]
    else:
        assert cut["start_mm"][0] < cut["end_mm"][0]
    flips = []
    build_section_views(
        FakeDrawing(), {parent: FakeView(parent, [180, 187], 2.0)},
        {"section_views": [section]}, BOUNDS,
        create_cut_line=lambda *a: None,
        create_section_view=lambda d, label, pos, flip: flips.append(flip) or FakeView("r", pos, 2.0),
    )
    assert flips == [False]  # right / down 为默认方向


def test_overshoot_and_bounds_crosscheck():
    cut = cut_geometry(_section(), "Front", BOUNDS, [100, 50], 2.0)
    assert cut["end_mm"][1] - cut["start_mm"][1] == pytest.approx(26 + 8)
    near = _recipe()
    near["modelBoundsMm"] = {"min": [-20, 0, 0], "max": [20, 13, 40.2]}
    assert resolve_bounds(near, None, read_bounds=lambda m: [[-20, 0, 0], [20, 13, 40]]) == [[-20, 0, 0], [20, 13, 40]]
    near["modelBoundsMm"]["max"][2] = 45
    with pytest.raises(ValueError, match="实际包围盒"):
        resolve_bounds(near, None, read_bounds=lambda m: [[-20, 0, 0], [20, 13, 40]])
