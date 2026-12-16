"""#14 命名驱动尺寸：sw_part 辅助函数的无 COM 测试。"""
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def fake_get_com_member(obj, attr_name, *args):
    member = getattr(obj, attr_name)
    return member(*args) if args or callable(member) else member


class FakeVariant:
    def __init__(self, *_args):
        pass


if "sw_part" not in sys.modules:
    sys.modules.setdefault("sw_connect", types.SimpleNamespace(get_com_member=fake_get_com_member))
    sys.modules.setdefault("sw_preflight", types.SimpleNamespace(
        import_com_dependencies=lambda: (types.SimpleNamespace(VT_DISPATCH=9), types.SimpleNamespace(), FakeVariant)))

import sw_part  # noqa: E402


class Point:
    def __init__(self, x, y):
        self.X, self.Y = x, y


class Segment:
    def __init__(self, x1, y1, x2, y2, construction=False, selectable=True):
        self.ends = (x1, y1, x2, y2)
        self.ConstructionGeometry = construction
        self.selectable = selectable

    def GetStartPoint2(self):
        return Point(*self.ends[:2])

    def GetEndPoint2(self):
        return Point(*self.ends[2:])

    def Select4(self, append, _callout):
        return self.selectable


class Dimension:
    def __init__(self, value_m, sketch="草图1", driven_state=2, reject_name=False):
        self._name = "D1"
        self.sketch = sketch
        self.SystemValue = value_m
        self.DrivenState = driven_state
        self.reject_name = reject_name

    @property
    def Name(self):
        return self._name

    @Name.setter
    def Name(self, value):
        if self.reject_name:
            raise RuntimeError("名称已存在")
        self._name = value

    @property
    def FullName(self):
        return f"{self._name}@{self.sketch}@零件1.Part"


class Display:
    def __init__(self, dimension):
        self.dimension = dimension

    def GetDimension2(self, _index):
        return self.dimension


class Model:
    def __init__(self, dimensions=(), parameters=None):
        self.queue = list(dimensions)
        self.parameters = parameters or {}
        self.added = []
        self.cleared = 0

    def ClearSelection2(self, _all):
        self.cleared += 1

    def AddDimension2(self, x, y, z):
        self.added.append((x, y, z))
        return Display(self.queue.pop(0)) if self.queue else None

    def Parameter(self, name):
        return self.parameters.get(name)


class Sw:
    def __init__(self, toggle):
        self.toggle = toggle
        self.sets = []

    def GetUserPreferenceToggle(self, which):
        assert which == sw_part.SW_INPUT_DIM_VAL_ON_CREATE
        return self.toggle

    def SetUserPreferenceToggle(self, which, value):
        assert which == sw_part.SW_INPUT_DIM_VAL_ON_CREATE
        self.sets.append(value)
        self.toggle = value


def corner_rect():
    # CreateCornerRectangle(-20,-10)→(20,10)：上、右、下、左四条边，外加一条构造线干扰
    return (Segment(-0.02, 0.01, 0.02, 0.01), Segment(0.02, 0.01, 0.02, -0.01),
            Segment(0.02, -0.01, -0.02, -0.01), Segment(-0.02, -0.01, -0.02, 0.01),
            Segment(-0.03, 0.05, 0.03, 0.05, construction=True))


def test_prompt_off_turns_toggle_off_and_restores_it():
    sw = Sw(True)
    with sw_part.dimension_prompt_off(sw) as original:
        assert original is True and sw.toggle is False
    assert sw.toggle is True and sw.sets == [False, True]
    # 出错也恢复
    sw = Sw(True)
    with pytest.raises(RuntimeError):
        with sw_part.dimension_prompt_off(sw):
            raise RuntimeError("boom")
    assert sw.toggle is True
    # 事先读好的原值直接用，不再读
    sw = Sw(True)
    sw.GetUserPreferenceToggle = None
    with sw_part.dimension_prompt_off(sw, True):
        assert sw.toggle is False
    assert sw.toggle is True
    # 读原值失败：抛错，不改选项
    sw = Sw(True)

    def boom(_which):
        raise RuntimeError("读不到")
    sw.GetUserPreferenceToggle = boom
    with pytest.raises(RuntimeError):
        sw_part.read_dimension_prompt(sw)
    with pytest.raises(RuntimeError):
        with sw_part.dimension_prompt_off(sw):
            pass
    assert sw.sets == []
    # 原来就关着：不动
    sw = Sw(False)
    with sw_part.dimension_prompt_off(sw):
        pass
    assert sw.sets == []


@pytest.mark.parametrize("bad", ["", "  ", "W@草图1", "x" * 61])
def test_dimension_name_rejects_bad_names(bad):
    with pytest.raises(ValueError):
        sw_part.check_dimension_name(bad)


def test_rectangle_sides_picks_top_and_left_and_skips_construction():
    top, left = sw_part.rectangle_sides(corner_rect())
    assert top[1] == (-0.02, 0.01, 0.02, 0.01)
    assert left[1] == (-0.02, -0.01, -0.02, 0.01)


def test_rectangle_gets_named_width_and_height():
    model = Model([Dimension(0.04), Dimension(0.02)])
    result = sw_part.add_profile_named_dimensions(
        model, "corner_rectangle", corner_rect(), {"width": "W", "height": "H"})
    assert result["width"] == {"name": "W", "full_name": "W@草图1", "value_mm": 40.0, "driving": True, "renamed": True}
    assert result["height"]["full_name"] == "H@草图1" and result["height"]["value_mm"] == 20.0
    # 宽标在上边上方，高标在左边左侧
    (wx, wy, _), (hx, hy, _) = model.added
    assert wx == pytest.approx(0.0) and wy > 0.01
    assert hx < -0.02 and hy == pytest.approx(0.0)


def test_driven_and_rename_failure_are_reported():
    model = Model([Dimension(0.04, driven_state=1), Dimension(0.02, reject_name=True)])
    result = sw_part.add_profile_named_dimensions(
        model, "rectangle", corner_rect(), {"width": "W", "height": "H"})
    assert result["width"]["driving"] is False
    assert result["height"]["renamed"] is False and "名称已存在" in result["height"]["error"]
    assert result["height"]["full_name"] == "D1@草图1"


def test_selection_or_add_failure_does_not_stop_other_dimensions():
    sides = list(corner_rect())
    sides[0] = Segment(-0.02, 0.01, 0.02, 0.01, selectable=False)  # 上边选不中
    model = Model([Dimension(0.02)])
    result = sw_part.add_profile_named_dimensions(model, "rectangle", sides, {"width": "W", "height": "H"})
    assert "选不中" in result["width"]["error"]
    assert result["height"]["renamed"] is True
    # AddDimension2 返回 None
    result = sw_part.add_profile_named_dimensions(Model(), "rectangle", corner_rect(), {"width": "W"})
    assert "没有为" in result["width"]["error"]


def test_circle_diameter_text_outside_the_circle():
    model = Model([Dimension(0.01)])
    circle = Segment(0, 0, 0, 0)
    result = sw_part.add_profile_named_dimensions(
        model, "circle", circle, {"diameter": "D"}, center=(0.01, 0.0), radius=0.005)
    assert result["diameter"]["full_name"] == "D@草图1" and result["diameter"]["value_mm"] == 10.0
    x, y, _ = model.added[0]
    assert x > 0.015 and y > 0.005


def test_feature_depth_dimension_renamed():
    depth = Dimension(0.01, sketch="Body")
    model = Model(parameters={"D1@Body": depth})
    assert sw_part.name_feature_dimension(model, "Body", "T")["full_name"] == "T@Body"
    missing = sw_part.name_feature_dimension(model, "Other", "T")
    assert "D1@Other" in missing["error"]
