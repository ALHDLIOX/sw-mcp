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


def test_section_reports_real_name_when_rename_refused():
    # 12-16 真机（SW 2024）：剖视 SetName2 返回 False，名字保持 "Section View B-B"。
    class FixedName(FakeView):
        def SetName2(self, name):
            return False

    views = {"Front": FakeView("Front", [180, 187], 2.0)}
    out = build_section_views(
        FakeDrawing(), views, _recipe(scale=1.0), BOUNDS,
        create_cut_line=lambda *a: None,
        create_section_view=lambda d, label, pos, flip: FixedName("Section View B-B", pos, 2.0),
    )
    assert out[0]["name"] == "Section_B" and out[0]["sw_view_name"] == "Section View B-B"
    assert "Section_B" in views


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


def _fake_sw_connect(monkeypatch):
    import sys
    import types

    fake = types.ModuleType("scripts.sw_connect")

    def get_com_member(obj, name, *args):
        value = getattr(obj, name)
        return value(*args) if callable(value) else value

    fake.get_com_member = get_com_member
    fake.create_empty_dispatch_variant = lambda: "EMPTY_DISPATCH"
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", fake)


def test_default_cut_line_uses_view_sketch_space(monkeypatch):
    """12-16 真机：视图草图以 Position 为原点、按模型尺寸（÷比例）；Select4 传空 Dispatch。"""
    from scripts.drawing_section import default_create_cut_line

    _fake_sw_connect(monkeypatch)
    calls = []

    class Segment:
        def Select4(self, append, data):
            calls.append(("select", append, data))
            return True

    class Sketch:
        def InsertSketch(self, flag):
            calls.append(("insert", flag))

        def CreateLine(self, *xyz):
            calls.append(("line", xyz))
            return Segment()

    class Drawing:
        SketchManager = Sketch()

        def ActivateView(self, name):
            calls.append(("activate", name))

        def ClearSelection2(self, flag):
            pass

    parent = types_ns(Name="Front", Position=(0.2, 0.19), ScaleDecimal=2.0)
    default_create_cut_line(Drawing(), parent, [170, 156], [170, 224])
    line = next(c[1] for c in calls if c[0] == "line")
    assert line == pytest.approx((-0.015, -0.017, 0, -0.015, 0.017, 0))
    assert ("select", False, "EMPTY_DISPATCH") in calls


def test_default_section_view_flip_is_change_direction(monkeypatch):
    from scripts.drawing_section import default_create_section_view

    _fake_sw_connect(monkeypatch)
    seen = []

    class Drawing:
        def CreateSectionViewAt5(self, *args):
            seen.append(args)
            return "view"

    default_create_section_view(Drawing(), "A", [300, 100], True)
    default_create_section_view(Drawing(), "A", [300, 100], False)
    assert [a[4] for a in seen] == [4, 0]  # swCreateSectionView_ChangeDirection；1 是 NotAligned


def types_ns(**kw):
    import types

    return types.SimpleNamespace(**kw)


def test_section_moved_by_alignment_is_reported():
    """12-16 真机：对齐的剖视被 SolidWorks 挪回父视图同高处时要报错，不能悄悄压住别的视图。"""
    with pytest.raises(RuntimeError, match="对齐"):
        build_section_views(
            FakeDrawing(), {"Front": FakeView("Front", [180, 187], 2.0)}, _recipe(), BOUNDS,
            create_cut_line=lambda *a: None,
            create_section_view=lambda d, label, pos, flip: FakeView("r", [pos[0], pos[1] - 80], 2.0),
        )
