"""配方 dimensions 的模型坐标目标：点到点、点到边、horizontal/vertical/aligned（假 COM，离线）。"""

import math
from pathlib import Path

import pytest

from scripts import native_drawing
from scripts.drawing_model_target import ProjectionError
from scripts.drawing_recipe import load_recipe

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/peek_bracket_drawing.json"
BOUNDS = ([-30, 0, 0], [30, 40, 60])  # 中心 (0, 20, 30)
CENTER, SCALE = [300, 187], 2.0  # 剖视图 Section_B（竖直切线 x=0，看向 +X：右=+Z 上=+Y）


def _vertex(name, x, y, z):
    return {"type": "vertex", "pointMm": [x, y, z], "object": name}


# P117 类场景：B-B 剖视里槽底平台两端点与顶面边，竖直距离 24.3。
CATALOG = [
    _vertex("p_low", 3, 5.0, 20),
    _vertex("p_high", 3, 29.3, 20),
    _vertex("p_far", 3, 29.3, 41.58),  # 与 p_high 同高，水平 21.58
    _vertex("p_removed", -3, 12.0, 45),  # 切掉的一侧
    {"type": "line", "startMm": [3, 40, 0], "endMm": [3, 40, 60], "object": "e_top"},
    {"type": "line", "startMm": [3, 0, 0], "endMm": [3, 0, 60], "object": "e_bottom"},
]


def _recipe(*dims, tol=None):
    r = load_recipe(EXAMPLE)
    r["section_views"] = [
        {"label": "B", "parent": "Front", "cut": {"orientation": "vertical", "positionMm": 0},
         "direction": "right", "positionMm": [300, 187]}
    ]
    r["dimensions"] = list(dims)
    r["notes"] = []
    if tol is not None:
        r["projectionToleranceMm"] = tol
    return r


def _dim(kind, targets, expected, id="D1", view="Section_B"):
    return {"id": id, "view": view, "kind": kind, "targets": targets, "positionMm": [330, 190], "expectedMm": expected}


P = lambda x, y, z: {"pointMm": [x, y, z]}  # noqa: E731
E = lambda a, b: {"edge": {"startMm": a, "endMm": b}}  # noqa: E731


class FakeFormat:
    pass


class FakeAnnotation:
    def GetTextFormat(self, _):
        return FakeFormat()

    def SetTextFormat(self, *_):
        return True


class FakeNative:
    def __init__(self, value_m):
        self.SystemValue, self.Name = value_m, None


class FakeDisplayDim:
    def __init__(self, value_m):
        self.native = FakeNative(value_m)

    def GetDimension2(self, _):
        return self.native

    def GetAnnotation(self):
        return FakeAnnotation()

    def SetText(self, *_):
        pass


def _model_xyz(obj):
    for c in CATALOG:
        if c["object"] == obj:
            return c


class FakeDrawing:
    """按选中的实体算尺寸值（水平/竖直/对齐），验证选到了对的实体。"""

    def __init__(self, ends):
        self.view = None
        self.calls = []
        self.sheet_axes = ends  # 视图里 (右轴, 上轴) 取模型坐标的下标

    def ClearSelection2(self, *_):
        pass

    def ActivateView(self, name):
        self.calls.append(("activate", name))

    def _make(self, kind):
        pts = []
        for obj in self.view.selected:
            c = _model_xyz(obj)
            if c["type"] == "vertex":
                pts.append(c["pointMm"])
            else:
                pts.append([(a + b) / 2 for a, b in zip(c["startMm"], c["endMm"])])
        r, u = self.sheet_axes
        dx, dy = abs(pts[1][r] - pts[0][r]), abs(pts[1][u] - pts[0][u])
        value = {"horizontal": dx, "vertical": dy, "aligned": math.hypot(dx, dy)}[kind]
        return FakeDisplayDim(value / 1000)

    def AddHorizontalDimension2(self, *_):
        return self._make("horizontal")

    def AddVerticalDimension2(self, *_):
        return self._make("vertical")

    def AddDimension2(self, *_):
        return self._make("aligned")


class FakeView:
    def __init__(self, name, pos_mm, scale, drawing):
        self.Name, self.Position, self.ScaleDecimal = name, [pos_mm[0] / 1000, pos_mm[1] / 1000], scale
        self.selected, self.drawing = [], drawing

    def SelectEntity(self, entity, append):
        if not append:
            self.selected = []
        self.selected.append(entity)
        self.drawing.view = self
        return True


def _get(obj, name, *args, default=None):
    member = getattr(obj, name)
    return member(*args) if callable(member) else member


def _run(recipe):
    drawing = FakeDrawing((2, 1))  # 剖视图：右=Z 上=Y
    view = FakeView("Section_B", CENTER, SCALE, drawing)
    out = native_drawing._annotate(drawing, {"Section_B": view}, recipe, CATALOG, _get, BOUNDS, [])
    return out


def test_vertical_point_to_point_in_section_view_p117_24_3():
    out = _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 29.3, 20)], 24.3)))
    assert out[0]["id"] == "D1" and out[0]["value_mm"] == pytest.approx(24.3)
    assert [t["type"] for t in out[0]["targets"]] == ["vertex", "vertex"]
    assert out[0]["targets"][0]["sheet_mm"] == pytest.approx([300 + 2 * (20 - 30), 187 + 2 * (5 - 20)])


def test_horizontal_and_aligned_point_to_point():
    out = _run(_recipe(
        _dim("horizontal", [P(3, 29.3, 20), P(3, 29.3, 41.58)], 21.58, id="H"),
        _dim("aligned", [P(3, 5.0, 20), P(3, 29.3, 41.58)], math.hypot(24.3, 21.58), id="A"),
    ))
    assert [round(o["value_mm"], 3) for o in out] == [21.58, round(math.hypot(24.3, 21.58), 3)]


def test_point_to_edge_selects_vertex_and_line():
    out = _run(_recipe(_dim("vertical", [P(3, 29.3, 20), E([3, 40, 0], [3, 40, 60])], 10.7)))
    # 假 COM 取边中点：竖直距离 40-29.3
    assert out[0]["value_mm"] == pytest.approx(10.7)
    assert [t["type"] for t in out[0]["targets"]] == ["vertex", "line"]


def test_edge_to_edge_distance():
    out = _run(_recipe(_dim("vertical", [E([3, 0, 60], [3, 0, 0]), E([3, 40, 0], [3, 40, 60])], 40)))
    assert out[0]["value_mm"] == pytest.approx(40)


def test_point_target_never_picks_an_edge_even_if_closer():
    # 点在顶边上、离顶点 >0.5：点目标只认顶点，所以报错而不是附着到边上。
    with pytest.raises(ProjectionError, match="尺寸 D1"):
        _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 40, 30)], 35)))


def test_projection_failure_names_dimension_and_lists_candidates():
    with pytest.raises(ProjectionError) as exc:
        _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 28.0, 20)], 23)))
    err = exc.value
    assert "尺寸 D1" in str(err) and "最近的 3 个候选" in str(err)
    assert len(err.candidates) == 3 and err.candidates[0]["distance_mm"] == pytest.approx(2.6)


def test_removed_side_vertex_not_selectable():
    with pytest.raises(ProjectionError):
        _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(-3, 12.0, 45)], 7)))


def test_same_entity_twice_rejected():
    with pytest.raises(ValueError, match="同一个实体"):
        _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 5.0, 20)], 1)))


def test_value_mismatch_still_caught_by_expected_mm():
    with pytest.raises(RuntimeError, match="expected 25"):
        _run(_recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 29.3, 20)], 25)))


def test_tolerance_is_configurable():
    dim = _dim("vertical", [P(3, 5.0, 20), P(3, 29.55, 20)], 24.3)  # 0.25 mm 模型 → 0.5 图纸
    _run(_recipe(dim, tol=0.6))
    with pytest.raises(ProjectionError, match="容差 0.3 mm"):
        _run(_recipe(dim, tol=0.3))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(kind="diameter"),  # 直径要圆实体，不支持模型坐标
        lambda d: d.update(view="Isometric"),
        lambda d: d.update(view="Nope"),
        lambda d: d.update(entities=[{"type": "vertex", "pointMm": [0, 0, 0]}]),  # entities 与 targets 二选一
        lambda d: d.update(targets=[]),
        lambda d: d.update(targets=[P(0, 0, 0), P(1, 1, 1), P(2, 2, 2)]),
        lambda d: d.update(targets=[{"pointMm": [0, 0, 0], "edge": {"startMm": [0, 0, 0], "endMm": [1, 0, 0]}}]),
    ],
)
def test_invalid_target_dimension_rejected(mutate):
    r = _recipe(_dim("vertical", [P(3, 5.0, 20), P(3, 29.3, 20)], 24.3))
    mutate(r["dimensions"][0])
    with pytest.raises(ValueError):
        load_recipe(r)


def test_valid_target_dimension_loads_and_aligned_kind_accepted():
    r = load_recipe(_recipe(_dim("aligned", [P(3, 5.0, 20), P(3, 29.3, 20)], 24.3)))
    assert r["dimensions"][0]["kind"] == "aligned"


def test_entity_dimension_path_unchanged():
    # 原有 entities 路径：尺寸方法映射和选择方式不变。
    assert native_drawing.DIMENSION_METHODS["horizontal"] == "AddHorizontalDimension2"
    recipe = load_recipe(EXAMPLE)
    assert all("targets" not in d for d in recipe["dimensions"])


def test_entity_dimension_runs_through_annotate_unchanged():
    recipe = _recipe({
        "id": "ENT", "view": "Front", "kind": "vertical", "positionMm": [330, 190], "expectedMm": 24.3,
        "entities": [{"type": "vertex", "pointMm": [3, 5.0, 20]}, {"type": "vertex", "pointMm": [3, 29.3, 20]}],
    })
    drawing = FakeDrawing((0, 1))
    front = FakeView("Front", [180, 187], 2.0, drawing)
    out = native_drawing._annotate(drawing, {"Front": front}, recipe, CATALOG, _get)
    assert out == [{"id": "ENT", "value_mm": pytest.approx(24.3)}]  # 没有 targets 键
    assert front.selected == ["p_low", "p_high"]


# ---- 审查意见：预检、图框内位置、同实体判断、示例配方完整走一遍 ----

SECTION_EXAMPLE = Path(__file__).resolve().parents[1] / "examples/peek_bracket_section.json"


def test_target_dimension_position_must_be_inside_frame():
    dim = _dim("vertical", [P(3, 5.0, 20), P(3, 29.3, 20)], 24.3)
    dim["positionMm"] = [500, 100]
    with pytest.raises(ValueError, match="A3 frame"):
        load_recipe(_recipe(dim))


def test_same_entity_judged_by_coordinates_not_object_identity():
    # 真机上同一顶点经不同边取到的是不同的 COM 包装对象（is 为假）。
    class Wrapper:
        pass

    catalog = [
        {"type": "vertex", "pointMm": [3, 5.0, 20], "object": Wrapper()},
        {"type": "vertex", "pointMm": [3, 5.0, 20], "object": Wrapper()},
    ]
    drawing = FakeDrawing((2, 1))
    view = FakeView("Section_B", CENTER, SCALE, drawing)
    with pytest.raises(ValueError, match="同一个实体"):
        native_drawing._resolve_dimension_targets(
            _dim("vertical", [P(3, 5.0, 20), P(3, 5.0, 20)], 1), view, _recipe(), catalog, BOUNDS
        )


def test_shipped_example_recipe_passes_generate_drawing_precheck(tmp_path, monkeypatch):
    """用 PR 自带的示例配方走 generate_drawing：预检（含 targets 尺寸）、包围盒、剖视校验都要过，
    到 new_drawing 才停（停在这里说明预检没有 KeyError）。"""
    import sys
    import types

    recipe = load_recipe(SECTION_EXAMPLE)
    assert any("targets" in d for d in recipe["dimensions"])  # 示例确实带 targets
    catalog = []
    for item in [*recipe["dimensions"], *recipe["notes"]]:
        for e in item.get("entities", []) + ([item["entity"]] if item.get("entity") else []):
            if e["type"] == "vertex":
                catalog.append({**e, "object": object()})
            elif e["type"] == "line":
                catalog.append({**e, "object": object()})
            else:
                catalog.append({**e, "object": object()})
    monkeypatch.setattr(native_drawing, "_catalog", lambda model, get: catalog)

    class Stop(Exception):
        pass

    class Model:
        def GetPartBox(self, _):
            return (-0.02, 0.0, 0.0, 0.02, 0.013, 0.04)

    class Session:
        def __init__(self, **_):
            self.sw = object()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def open(self, *a, **k):
            return Model()

        def new_drawing(self):
            raise Stop("reached new_drawing")

    fakes = {
        "scripts.sw_drawing": types.ModuleType("scripts.sw_drawing"),
        "scripts.sw_drawing_review": types.ModuleType("scripts.sw_drawing_review"),
        "scripts.sw_review": types.ModuleType("scripts.sw_review"),
        "scripts.sw_connect": types.ModuleType("scripts.sw_connect"),
        "scripts.sw_session": types.ModuleType("scripts.sw_session"),
    }
    fakes["scripts.sw_drawing_review"].review_drawing_artifacts = lambda *a, **k: {}
    fakes["scripts.sw_review"].inspect_pdf_text_layout = lambda *a, **k: {}
    fakes["scripts.sw_connect"].get_com_member = _get
    fakes["scripts.sw_session"].SolidWorksSession = Session
    import scripts

    for name, mod in fakes.items():
        monkeypatch.setitem(sys.modules, name, mod)
        monkeypatch.setattr(scripts, name.split(".")[1], mod, raising=False)
    model_file = tmp_path / "bracket.sldprt"
    model_file.write_text("x")
    result = native_drawing.generate_drawing(SECTION_EXAMPLE, tmp_path / "out", source_model=model_file)
    assert result["status"] == "failed" and result["error"] == "reached new_drawing", result.get("traceback")
