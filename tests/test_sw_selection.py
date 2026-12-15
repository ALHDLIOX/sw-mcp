"""读取当前选择（issue #30）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_selection as sel  # noqa: E402
import policy  # noqa: E402

# 部件在装配体里：绕 Z 转 90°（行向量约定）并平移 (0.1, 0.2, 0.3) m
ROT90 = [0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
ARRAY = ROT90 + [0.1, 0.2, 0.3, 1.0, 0.0, 0.0, 0.0]


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def component(name="Part-1<1>"):
    return Obj(Name2=name, GetPathName=f"C:/{name}.SLDPRT", Transform2=Obj(ArrayData=ARRAY))


def cyl_face():
    surface = Obj(IsCylinder=lambda: True, IsCone=lambda: False, IsPlane=lambda: False,
                  CylinderParams=lambda: [0.01, 0.0, 0.0, 1.0, 0.0, 0.0, 0.005])
    return Obj(GetSurface=lambda: surface, GetFeature=lambda: Obj(Name="Boss-Extrude1"))


def plane_face():
    surface = Obj(IsCylinder=lambda: False, IsCone=lambda: False, IsPlane=lambda: True,
                  PlaneParams=lambda: [0.0, 0.0, 1.0, 0.0, 0.0, 0.02])
    return Obj(GetSurface=lambda: surface, GetFeature=lambda: Obj(Name="Cut-Extrude1"))


def line_edge():
    curve = Obj(IsLine=lambda: True, IsCircle=lambda: False)
    return Obj(GetCurve=lambda: curve, GetStartVertex=lambda: Obj(GetPoint=lambda: [0.0, 0.0, 0.0]),
               GetEndVertex=lambda: Obj(GetPoint=lambda: [0.05, 0.0, 0.0]), GetFeature=lambda: None)


def arc_edge():
    curve = Obj(IsLine=lambda: False, IsCircle=lambda: True,
                CircleParams=lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.004])
    return Obj(GetCurve=lambda: curve, GetStartVertex=lambda: Obj(GetPoint=lambda: [0.004, 0.0, 0.0]),
               GetEndVertex=lambda: Obj(GetPoint=lambda: [0.0, 0.004, 0.0]))


def make_model(entries):
    """entries: [(type, obj, component, point_m)]，索引从 1 开始。"""
    ops = sel.SelectionOps(
        count=lambda mgr: len(entries),
        type_of=lambda mgr, i: entries[i - 1][0],
        object_of=lambda mgr, i: entries[i - 1][1],
        component_of=lambda mgr, i: entries[i - 1][2],
        point_of=lambda mgr, i: entries[i - 1][3],
    )
    return Obj(SelectionManager=Obj()), ops


def test_mixed_selection_fields_and_units():
    comp = component()
    model, ops = make_model([
        (2, cyl_face(), comp, [0.1, 0.25, 0.3]),
        (2, plane_face(), comp, None),
        (1, line_edge(), comp, [0.1, 0.2, 0.3]),
        (20, comp, comp, None),
    ])
    result = sel.get_selection(model, ops=ops)
    assert result["count"] == 4 and result["truncated"] is False
    cyl, plane, edge, whole = result["items"]
    assert cyl["type"] == 2 and cyl["type_name"] == "face"
    assert cyl["component"] == {"name": "Part-1<1>", "path": "C:/Part-1<1>.SLDPRT"}
    assert cyl["selection_point_mm"] == [100.0, 250.0, 300.0]
    g = cyl["geometry"]
    assert g["surface"] == "cylinder" and g["radius_mm"] == 5.0
    # 点 (10,0,0)mm 绕 Z 转 90° 得 (0,10,0)，再平移 (100,200,300)
    assert g["axis_point_mm"] == pytest.approx([100.0, 210.0, 300.0])
    # 轴向 +X 转成 +Y
    assert g["axis_direction"] == pytest.approx([0.0, 1.0, 0.0])
    assert cyl["feature"] == "Boss-Extrude1"
    assert plane["geometry"]["surface"] == "plane"
    assert plane["geometry"]["normal"] == pytest.approx([0.0, 0.0, 1.0])
    assert plane["geometry"]["point_mm"] == pytest.approx([100.0, 200.0, 320.0])
    assert plane["selection_point_mm"] is None
    assert edge["type_name"] == "edge" and edge["geometry"]["curve"] == "line"
    assert edge["geometry"]["start_mm"] == pytest.approx([100.0, 200.0, 300.0])
    assert edge["geometry"]["end_mm"] == pytest.approx([100.0, 250.0, 300.0])
    assert edge["feature"] is None
    assert whole["type_name"] == "component" and whole["geometry"] is None
    assert whole["component"]["name"] == "Part-1<1>"


def test_arc_edge_and_part_document_without_component():
    model, ops = make_model([(1, arc_edge(), None, [0.0, 0.0, 0.0])])
    item = sel.get_selection(model, ops=ops)["items"][0]
    assert item["component"] is None
    g = item["geometry"]
    assert g["curve"] == "arc" and g["radius_mm"] == 4.0
    assert g["center_mm"] == [0.0, 0.0, 0.0]  # 无组件：不做变换
    assert g["start_mm"] == [4.0, 0.0, 0.0]


def test_unknown_type_gives_number_only():
    model, ops = make_model([(99, Obj(), None, None)])
    item = sel.get_selection(model, ops=ops)["items"][0]
    assert item["type"] == 99 and item["type_name"] is None and item["geometry"] is None


def test_empty_selection():
    model, ops = make_model([])
    assert sel.get_selection(model, ops=ops) == {"count": 0, "items": [], "truncated": False}


def test_one_item_error_does_not_break_others():
    comp = component()
    bad = Obj(GetSurface=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    model, ops = make_model([(2, cyl_face(), comp, None), (2, bad, comp, None), (1, line_edge(), comp, None)])
    items = sel.get_selection(model, ops=ops)["items"]
    assert "error" not in items[0] and "error" not in items[2]
    assert items[1]["index"] == 2 and "boom" in items[1]["error"]


def test_max_items_truncates():
    comp = component()
    model, ops = make_model([(20, comp, comp, None)] * 5)
    result = sel.get_selection(model, max_items=2, ops=ops)
    assert result["count"] == 5 and len(result["items"]) == 2 and result["truncated"] is True


def test_transform_helpers():
    assert sel.transform_point(ARRAY, [1.0, 0.0, 0.0]) == pytest.approx([0.1, 1.2, 0.3])
    assert sel.transform_vector(ARRAY, [0.0, 1.0, 0.0]) == pytest.approx([-1.0, 0.0, 0.0])
    assert math.isclose(sel.transform_point([1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 2.0], [1, 1, 1])[0], 2.0)


def test_policy_registers_read_only():
    effect, _reason = policy.classify("solidworks_get_selection")
    assert effect == policy.Effect.READ
