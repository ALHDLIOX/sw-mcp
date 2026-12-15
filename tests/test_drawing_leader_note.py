"""模型坐标目标的投影检查，以及配方 notes 指引线（假 COM，离线）。"""

import copy
from pathlib import Path

import pytest

from scripts.drawing_model_target import (
    ProjectionError,
    resolve_target,
    uses_model_targets,
    view_frame,
)
from scripts.drawing_recipe import load_recipe
from scripts.drawing_section import project_point, section_axes
from scripts import native_drawing

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/peek_bracket_drawing.json"
BOUNDS = ([-20, 0, 0], [20, 13, 40])  # 中心 (0, 6.5, 20)


@pytest.mark.parametrize(
    "parent, orient, direction, right, up",
    [
        ("Front", "vertical", "right", (2, 1), (1, 1)),  # 看向 +X：右=+Z
        ("Front", "vertical", "left", (2, -1), (1, 1)),  # 与 Right 视图一致
        ("Front", "horizontal", "down", (0, 1), (2, -1)),  # 与 Top 视图一致
        ("Front", "horizontal", "up", (0, 1), (2, 1)),
        ("Top", "vertical", "left", (1, -1), (2, -1)),
    ],
)
def test_section_axes(parent, orient, direction, right, up):
    assert section_axes(parent, orient, direction) == (right, up)


def test_section_axes_match_standard_views():
    from scripts.drawing_section import VIEW_AXES

    assert section_axes("Front", "vertical", "left") == VIEW_AXES["Right"]
    assert section_axes("Front", "horizontal", "down") == VIEW_AXES["Top"]


def _recipe(**over):
    r = load_recipe(EXAMPLE)
    r["section_views"] = [
        {"label": "B", "parent": "Front", "cut": {"orientation": "vertical", "positionMm": 0},
         "direction": "right", "positionMm": [300, 187]}
    ]
    r.update(over)
    return r


# 剖视图 B（Position [300,187]，比例 2）里的实体：右=+Z、上=+Y。
CATALOG = [
    {"type": "vertex", "pointMm": [2, 9.5, 30], "object": "v_groove"},
    {"type": "vertex", "pointMm": [2, 6.0, 30], "object": "v_low"},
    {"type": "vertex", "pointMm": [-2, 9.5, 30], "object": "v_removed_side"},
    {"type": "line", "startMm": [5, 0, 0], "endMm": [5, 0, 40], "object": "e_bottom"},
    {"type": "line", "startMm": [5, 13, 0], "endMm": [5, 13, 40], "object": "e_top"},
    {"type": "circle", "centerMm": [3, 9, 10], "radiusMm": 1.25, "axisMm": [1, 0, 0], "object": "c_face_on"},
    {"type": "circle", "centerMm": [3, 9, 12], "radiusMm": 1.25, "axisMm": [0, 1, 0], "object": "c_oblique"},
]
CENTER, SCALE = [300, 187], 2.0


def _resolve(target, **kw):
    return resolve_target(target, "Section_B", _recipe(), CATALOG, BOUNDS, CENTER, SCALE, **kw)


def test_point_target_attaches_to_nearest_vertex_in_section_view():
    got = _resolve({"pointMm": [2, 9.5, 30]})
    assert got["object"] == "v_groove" and got["type"] == "vertex"
    assert got["sheet_mm"] == pytest.approx([300 + 2 * 10, 187 + 2 * 3])
    assert got["distance_mm"] == pytest.approx(0)


def test_point_within_tolerance_picks_nearest_and_tolerance_is_configurable():
    # 偏 0.2 mm 模型 → 0.4 mm 图纸，落在默认 0.5 内；收紧到 0.3 就报错。
    target = {"pointMm": [2, 9.7, 30]}
    assert _resolve(target)["object"] == "v_groove"
    with pytest.raises(ProjectionError, match="容差 0.3 mm"):
        _resolve(target, tolerance_mm=0.3)


def test_removed_side_entities_are_not_candidates():
    # x=-2 在看向 +X 的剖视图里已被切掉：目录里只有它时，投影在重合位置也点不中。
    only_removed = [c for c in CATALOG if c["object"] == "v_removed_side"]
    with pytest.raises(ProjectionError, match="没有可选的实体"):
        resolve_target({"pointMm": [-2, 9.5, 30]}, "Section_B", _recipe(), only_removed, BOUNDS, CENTER, SCALE)


def test_point_on_edge_attaches_to_edge():
    got = _resolve({"pointMm": [5, 13, 25]})
    assert got["object"] == "e_top" and got["type"] == "line"
    assert got["distance_mm"] == pytest.approx(0)


def test_not_found_reports_three_nearest_candidates():
    with pytest.raises(ProjectionError) as exc:
        _resolve({"pointMm": [2, 8.0, 30]})
    err = exc.value
    assert len(err.candidates) == 3
    assert [c["distance_mm"] for c in err.candidates] == sorted(c["distance_mm"] for c in err.candidates)
    assert err.candidates[0]["type"] == "vertex"
    assert "最近的 3 个候选" in str(err) and "图纸距离" in str(err)
    assert set(err.candidates[0]) == {"type", "sheet_mm", "distance_mm"}


def test_oblique_circle_is_not_a_candidate():
    with pytest.raises(ProjectionError) as exc:
        _resolve({"pointMm": [3, 9, 12]})
    assert all(c["sheet_mm"] != pytest.approx([300 + 2 * (12 - 20), 187 + 2 * 2.5]) for c in exc.value.candidates)


def test_face_on_circle_matches_on_circumference():
    # 圆心 (3,9,10) → 图纸 (280, 192)，半径 2.5 mm；圆周上最右点 (282.5, 192)。
    got = _resolve({"pointMm": [3, 9, 10 + 1.25]})
    assert got["object"] == "c_face_on" and got["distance_mm"] == pytest.approx(0)


def test_edge_target_matches_either_direction():
    fwd = _resolve({"edge": {"startMm": [5, 0, 0], "endMm": [5, 0, 40]}})
    rev = _resolve({"edge": {"startMm": [5, 0, 40], "endMm": [5, 0, 0]}})
    assert fwd["object"] == rev["object"] == "e_bottom"


def test_edge_target_not_found_reports_candidates():
    with pytest.raises(ProjectionError, match="模型边") as exc:
        _resolve({"edge": {"startMm": [5, 5, 0], "endMm": [5, 5, 40]}})
    assert {c["type"] for c in exc.value.candidates} == {"line"}
    assert len(exc.value.candidates) == 2


def test_standard_view_uses_project_point():
    frame = view_frame("Front", _recipe())
    assert frame["keep"] is None
    got = resolve_target(
        {"pointMm": [2, 9.5, 30]}, "Front", _recipe(),
        [{"type": "vertex", "pointMm": [2, 9.5, 30], "object": "v"}], BOUNDS, [180, 187], 2.0,
    )
    assert got["sheet_mm"] == pytest.approx(project_point("Front", [2, 9.5, 30], BOUNDS, [180, 187], 2.0))


def test_unknown_or_isometric_view_rejected():
    with pytest.raises(ValueError, match="不支持按模型坐标"):
        view_frame("Isometric", _recipe())


# ---- 配方 schema 与建注释流程 ----

def _leader_recipe(**leader):
    r = _recipe()
    r["notes"] = [{"text": "V 槽 90°，槽底平台宽 3.58", "positionMm": [340, 210],
                   "leader": {"view": "Section_B", "pointMm": [2, 9.5, 30], **leader}}]
    return r


def test_leader_recipe_validates_and_flags_model_targets():
    r = load_recipe(_leader_recipe())
    assert uses_model_targets(r) and not uses_model_targets(load_recipe(EXAMPLE))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["notes"][0]["leader"].update(view="Nope"),
        lambda r: r["notes"][0]["leader"].update(view="Isometric"),
        lambda r: r["notes"][0]["leader"].update(edge={"startMm": [0, 0, 0], "endMm": [1, 0, 0]}),  # 点和边二选一
        lambda r: r["notes"][0]["leader"].pop("pointMm"),
        lambda r: r["notes"][0].update(view="Front", entity={"type": "vertex", "pointMm": [0, 0, 0]}),
        lambda r: r.update(projectionToleranceMm=0),
    ],
)
def test_invalid_leader_recipe_rejected(mutate):
    r = _leader_recipe()
    mutate(r)
    with pytest.raises(ValueError):
        load_recipe(r)


class FakeFormat:
    pass


class FakeAnnotation:
    def __init__(self):
        self.position = self.leader = None

    def SetPosition2(self, x, y, z):
        self.position = (x, y)

    def SetLeader3(self, *args):
        self.leader = args

    def SetLeaderAttachmentPointAtIndex(self, index, x, y, z):
        self.arrow = (index, x, y, z)
        return True

    def GetTextFormat(self, _):
        return FakeFormat()

    def SetTextFormat(self, *_):
        return True


class FakeNote:
    def __init__(self, text):
        self.text, self.annotation = text, FakeAnnotation()

    def GetAnnotation(self):
        return self.annotation

    def GetText(self):
        return self.text


class FakeDrawing:
    def __init__(self):
        self.notes, self.active = [], None

    def ClearSelection2(self, *_):
        pass

    def ActivateView(self, name):
        self.active = name

    def InsertNote(self, text):
        self.notes.append(FakeNote(text))
        return self.notes[-1]


class FakeView:
    def __init__(self, name, pos_mm, scale):
        self.Name, self.Position, self.ScaleDecimal = name, [pos_mm[0] / 1000, pos_mm[1] / 1000], scale
        self.selected = []

    def SelectEntity(self, entity, append):
        self.selected.append((entity, append))
        return True


def _get(obj, name, *args, default=None):
    member = getattr(obj, name)
    return member(*args) if callable(member) else member


def _annotate(recipe, views, **kw):
    out = []
    drawing = FakeDrawing()
    native_drawing._annotate(drawing, views, recipe, CATALOG, _get, BOUNDS, out)
    return drawing, out


def test_leader_note_attaches_to_nearest_entity_in_section_view():
    recipe = load_recipe(_leader_recipe())
    recipe["dimensions"] = []
    section = FakeView("Section_B", CENTER, SCALE)
    drawing, out = _annotate(recipe, {"Front": FakeView("Front", [180, 187], 2), "Section_B": section})
    assert section.selected == [("v_groove", False)]
    note = drawing.notes[0]
    assert note.annotation.leader[0] == 1 and note.annotation.position == pytest.approx((0.34, 0.21))
    assert out == [{"text": "V 槽 90°，槽底平台宽 3.58",
                    "attached": {"view": "Section_B", "type": "vertex", "sheet_mm": [320.0, 193.0], "distance_mm": 0.0},
                    "arrow_sheet_mm": [320.0, 193.0]}]
    # 12-16 真机：箭头要挪到实体上的目标点（图纸米制），否则落在边的起点。
    assert note.annotation.arrow == pytest.approx((0, 0.32, 0.193, 0))


def test_leader_note_projection_failure_raises_with_candidates_and_creates_nothing():
    recipe = load_recipe(_leader_recipe(pointMm=[2, 8.0, 30]))
    recipe["dimensions"] = []
    drawing = FakeDrawing()
    with pytest.raises(ProjectionError, match="最近的 3 个候选"):
        native_drawing._annotate(
            drawing, {"Section_B": FakeView("Section_B", CENTER, SCALE)}, recipe, CATALOG, _get, BOUNDS, []
        )
    assert drawing.notes == []


def test_tolerance_override_from_recipe():
    recipe = load_recipe(_leader_recipe(pointMm=[2, 9.7, 30]))
    recipe["dimensions"] = []
    recipe["projectionToleranceMm"] = 0.3
    with pytest.raises(ProjectionError, match="0.3"):
        _annotate(recipe, {"Section_B": FakeView("Section_B", CENTER, SCALE)})


def test_existing_entity_note_unchanged():
    recipe = load_recipe(EXAMPLE)
    recipe["dimensions"] = []
    recipe["notes"] = [{"text": "X", "positionMm": [65, 245], "view": "Front",
                        "entity": {"type": "vertex", "pointMm": [2, 9.5, 30]}}]
    front = FakeView("Front", [180, 187], 2)
    drawing, out = _annotate(recipe, {"Front": front})
    assert front.selected == [("v_groove", False)] and out == []
    assert drawing.notes[0].annotation.leader[0] == 1


# ---- 平局：前后重合的实体按模型三维距离选 ----

def test_coincident_entities_prefer_nearest_in_model_space():
    # Front 视图：z=0 与 z=40 的两个顶点投影重合；目录里远的排在前。
    catalog = [
        {"type": "vertex", "pointMm": [5, 5, 0], "object": "back"},
        {"type": "vertex", "pointMm": [5, 5, 40], "object": "front"},
    ]
    for z, want in ((40, "front"), (0, "back")):
        got = resolve_target({"pointMm": [5, 5, z]}, "Front", _recipe(), catalog, BOUNDS, [180, 187], 2.0)
        assert got["object"] == want


def test_coincident_edges_prefer_nearest_in_model_space():
    catalog = [
        {"type": "line", "startMm": [-5, 5, 0], "endMm": [5, 5, 0], "object": "back"},
        {"type": "line", "startMm": [-5, 5, 40], "endMm": [5, 5, 40], "object": "front"},
    ]
    edge = {"edge": {"startMm": [5, 5, 40], "endMm": [-5, 5, 40]}}
    assert resolve_target(edge, "Front", _recipe(), catalog, BOUNDS, [180, 187], 2.0)["object"] == "front"


# ---- ModelToViewTransform 交叉核对 ----

def _transform_for(view_name, scale=SCALE, flip_up=False):
    from scripts.drawing_model_target import view_frame

    axes = view_frame(view_name, _recipe())["axes"]

    def tp(view, pts):
        out = []
        for p in pts:
            u = axes[0][1] * p[axes[0][0]] * scale
            v = axes[1][1] * p[axes[1][0]] * scale * (-1 if flip_up else 1)
            out.append([u + 1234, v - 99])  # 任意视图原点：只比相对位移
        return out

    return tp


def test_crosscheck_passes_and_reports_ok():
    from scripts.drawing_model_target import make_crosscheck

    check = make_crosscheck(_recipe(), BOUNDS, _transform_for("Section_B"))
    view = FakeView("Section_B", CENTER, SCALE)
    check(view, "Section_B")
    check(view, "Section_B")
    assert check.report == {"Section_B": "ok"}


def test_crosscheck_mismatch_raises():
    from scripts.drawing_model_target import make_crosscheck

    check = make_crosscheck(_recipe(), BOUNDS, _transform_for("Section_B", flip_up=True))
    with pytest.raises(ValueError, match="ModelToViewTransform 不一致"):
        check(FakeView("Section_B", CENTER, SCALE), "Section_B")


def test_crosscheck_unavailable_is_skipped_not_fatal():
    from scripts.drawing_model_target import make_crosscheck

    def boom(view, pts):
        raise RuntimeError("no api")

    check = make_crosscheck(_recipe(), BOUNDS, boom)
    check(FakeView("Section_B", CENTER, SCALE), "Section_B")
    assert check.report["Section_B"].startswith("skipped")


def test_leader_note_runs_crosscheck_before_creating_note():
    from scripts.drawing_model_target import make_crosscheck

    recipe = load_recipe(_leader_recipe())
    recipe["dimensions"] = []
    drawing = FakeDrawing()
    check = make_crosscheck(recipe, BOUNDS, _transform_for("Section_B", flip_up=True))
    with pytest.raises(ValueError, match="不一致"):
        native_drawing._annotate(
            drawing, {"Section_B": FakeView("Section_B", CENTER, SCALE)}, recipe, CATALOG, _get, BOUNDS, [], check
        )
    assert drawing.notes == []


def test_failure_candidates_skip_coincident_duplicates():
    # 12-16 真机：正交视图里前后重合的顶点投影到同一处，候选曾经三个都是同一个点。
    from scripts.drawing_model_target import _fail

    same = {"type": "vertex", "sheet_mm": [210.0, 175.0]}
    ranked = [(2.0, same), (2.0, dict(same)), (2.0, dict(same)), (7.0, {"type": "line", "sheet_mm": [210.0, 260.0]})]
    with pytest.raises(ProjectionError) as exc:
        _fail("点", 0.5, ranked)
    assert [c["type"] for c in exc.value.candidates] == ["vertex", "line"]


def test_transform_points_flags_com_methods(monkeypatch):
    # 12-16 真机（SW 2024）：不 _FlagAsMethod 时 CreatePoint 按默认 DISPID 调用报 Member not found。
    import sys
    import types

    from scripts import drawing_model_target as dmt

    flagged = []

    class Com:
        def _FlagAsMethod(self, name):
            flagged.append(name)

    class Point(Com):
        def __init__(self, xyz):
            self.xyz = xyz

        def MultiplyTransform(self, t):
            out = Point([v * t["scale"] + o for v, o in zip(self.xyz, t["origin"])])
            out.ArrayData = out.xyz
            return out

    class Utility(Com):
        def CreatePoint(self, arr):
            return Point(list(arr))

    class Sw:
        def GetMathUtility(self):
            return Utility()

    view = types.SimpleNamespace(ModelToViewTransform={"scale": 2.0, "origin": [0.2, 0.19, 0.04]})
    fake_client = types.SimpleNamespace(VARIANT=lambda _vt, value: value)
    monkeypatch.setitem(sys.modules, "pythoncom", types.SimpleNamespace(VT_ARRAY=0x2000, VT_R8=5))
    monkeypatch.setitem(sys.modules, "win32com", types.SimpleNamespace(client=fake_client))
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    fake_connect = types.ModuleType("scripts.sw_connect")

    def get_com_member(obj, name, *args):
        value = getattr(obj, name)
        return value(*args) if callable(value) else value

    fake_connect.get_com_member = get_com_member
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", fake_connect)
    got = dmt.default_transform_points(Sw(), view, [[30, 15, 0]])
    assert got == [pytest.approx([260.0, 220.0])]
    assert "CreatePoint" in flagged and "MultiplyTransform" in flagged
