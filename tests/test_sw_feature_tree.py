"""特征树 / 草图 / 文件依赖只读工具（issue #45）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_feature_tree as ft  # noqa: E402
import policy  # noqa: E402


class FakeSketch:
    def __init__(self, segments, status, normal):
        self.GetSketchSegments = [object()] * segments if segments else None
        self.GetConstrainedStatus = status
        self.normal = normal


class FakeFeature:
    def __init__(self, name, type_name, suppressed=False, sketch=None):
        self.Name = name
        self.GetTypeName2 = type_name
        self.IsSuppressed = suppressed
        self.GetParents = None
        self.GetChildren = None
        self.GetNextFeature = None
        self._sketch = sketch

    def GetSpecificFeature2(self):
        return self._sketch


def chain(features):
    for first, second in zip(features, features[1:]):
        first.GetNextFeature = second
    return features


def link(parent, child):
    parent.GetChildren = list(parent.GetChildren or []) + [child]
    child.GetParents = list(child.GetParents or []) + [parent]


class FakeModel:
    def __init__(self, features, doc_type=1, path="C:/proj/part.SLDPRT"):
        self.FirstFeature = features[0] if features else None
        self._type = doc_type
        self.GetPathName = path
        self.GetDependencies2_calls = []

    def GetType(self):
        return self._type

    def GetDependencies2(self, traverse, search, readonly):
        self.GetDependencies2_calls.append((traverse, search, readonly))
        return ["a.SLDPRT", "C:/proj/a.SLDPRT"]


class FakeSw:
    def __init__(self, deps=None, models=(), fail_doc_deps=False):
        self.deps = deps
        self.GetDocuments = list(models)
        self.fail_doc_deps = fail_doc_deps
        self.calls = []

    def GetDocumentDependencies2(self, path, traverse, search, readonly):
        self.calls.append((path, traverse, search, readonly))
        if self.fail_doc_deps:
            raise RuntimeError("boom")
        return self.deps


def make_ops(existing=(), **overrides):
    ops = ft.FeatureTreeOps(
        sketch_normal=lambda sketch: sketch.normal,
        file_exists=lambda path: path in existing,
    )
    for key, value in overrides.items():
        setattr(ops, key, value)
    return ops


def part_tree():
    """原点、前视基准面、草图1（画在前视基准面）、凸台、草图2（画在凸台的面上，空草图）、被压缩的切除。"""
    origin = FakeFeature("原点", "OriginProfileFeature")
    front = FakeFeature("前视基准面", "RefPlane")
    sketch1 = FakeFeature("草图1", "ProfileFeature", sketch=FakeSketch(4, 3, [0.0, 0.0, 1.0]))
    boss = FakeFeature("凸台-拉伸1", "Extrusion")
    sketch2 = FakeFeature("草图2", "ProfileFeature", sketch=FakeSketch(1, 1, [0.0, 0.0, -1.0]))
    cut = FakeFeature("切除-拉伸1", "Cut", suppressed=True)
    link(front, sketch1)
    link(sketch1, boss)
    link(boss, sketch2)
    link(sketch2, cut)
    return FakeModel(chain([origin, front, sketch1, boss, sketch2, cut]))


def test_part_features_in_tree_order_with_suppression_and_relations():
    result = ft.inspect_features(FakeSw(), part_tree(), ["features"], 500, ops=make_ops())
    assert result["truncated"] is False
    assert result["scanned_features"] == 6
    names = [item["name"] for item in result["features"]]
    assert names == ["原点", "前视基准面", "草图1", "凸台-拉伸1", "草图2", "切除-拉伸1"]
    by_name = {item["name"]: item for item in result["features"]}
    assert by_name["凸台-拉伸1"]["type"] == "Extrusion"
    assert by_name["凸台-拉伸1"]["parents"] == ["草图1"]
    assert by_name["凸台-拉伸1"]["children"] == ["草图2"]
    assert by_name["切除-拉伸1"]["suppressed"] is True
    assert by_name["凸台-拉伸1"]["suppressed"] is False
    assert by_name["原点"]["parents"] == [] and by_name["原点"]["children"] == []
    assert [item["index"] for item in result["features"]] == [1, 2, 3, 4, 5, 6]
    assert "sketches" not in result and "dependencies" not in result


def test_sketches_on_plane_and_on_face():
    result = ft.inspect_features(FakeSw(), part_tree(), ["sketches"], 500, ops=make_ops())
    assert "features" not in result
    sketch1, sketch2 = result["sketches"]
    assert sketch1["name"] == "草图1"
    assert sketch1["placement"] == {"kind": "plane", "name": "前视基准面", "normal": [0.0, 0.0, 1.0]}
    assert sketch1["segment_count"] == 4
    assert sketch1["fully_defined"] is True and sketch1["constrained_status"] == 3
    # 草图2 的父特征是凸台：面所属特征
    assert sketch2["placement"] == {"kind": "face", "feature": "凸台-拉伸1", "normal": [0.0, 0.0, -1.0]}
    assert sketch2["segment_count"] == 1
    assert sketch2["fully_defined"] is False


def test_sketch_reads_degrade_to_none_when_com_fails():
    def boom(_sketch):
        raise RuntimeError("COM")

    ops = make_ops(segment_count=boom, constrained_status=boom, sketch_normal=boom)
    result = ft.inspect_features(FakeSw(), part_tree(), ["sketches"], 500, ops=ops)
    first = result["sketches"][0]
    assert first["segment_count"] is None and first["fully_defined"] is None
    assert first["constrained_status"] is None
    assert first["placement"] == {"kind": "plane", "name": "前视基准面"}


def test_max_features_truncates_and_says_so():
    result = ft.inspect_features(FakeSw(), part_tree(), ["features", "sketches"], 3, ops=make_ops())
    assert result["truncated"] is True
    assert result["scanned_features"] == 3
    assert [item["name"] for item in result["features"]] == ["原点", "前视基准面", "草图1"]
    assert [item["name"] for item in result["sketches"]] == ["草图1"]
    exact = ft.inspect_features(FakeSw(), part_tree(), ["features"], 6, ops=make_ops())
    assert exact["truncated"] is False


def test_sketches_only_does_not_read_relations_of_other_features():
    reads = []

    def parents(feature):
        reads.append(feature.Name)
        return feature.GetParents

    ft.inspect_features(FakeSw(), part_tree(), ["sketches"], 500, ops=make_ops(parents=parents))
    assert reads == ["草图1", "草图2"]


def test_assembly_top_level_features_without_descending_into_components():
    origin = FakeFeature("原点", "OriginProfileFeature")
    comp1 = FakeFeature("底座<1>", "Reference")
    comp2 = FakeFeature("轴<1>", "Reference", suppressed=True)
    mates = FakeFeature("配合", "MateGroup")
    mate1 = FakeFeature("重合1", "MateCoincident")
    link(comp1, mate1)
    link(comp2, mate1)
    asm = FakeModel(chain([origin, comp1, comp2, mates, mate1]), doc_type=2, path="C:/proj/asm.SLDASM")
    result = ft.inspect_features(FakeSw(), asm, ["features", "sketches"], 500, ops=make_ops())
    assert [item["type"] for item in result["features"]] == [
        "OriginProfileFeature", "Reference", "Reference", "MateGroup", "MateCoincident"]
    assert result["features"][2]["suppressed"] is True
    assert result["features"][4]["parents"] == ["底座<1>", "轴<1>"]
    assert result["features"][1]["children"] == ["重合1"]
    assert result["sketches"] == []


def test_3d_sketch_has_no_plane():
    sketch = FakeFeature("3D草图1", "3DProfileFeature", sketch=FakeSketch(2, 1, None))
    result = ft.inspect_features(FakeSw(), FakeModel([sketch]), ["sketches"], 10, ops=make_ops())
    assert result["sketches"][0]["placement"] == {"kind": "3d"}
    assert result["sketches"][0]["segment_count"] == 2


def test_dependencies_flag_missing_files():
    deps = ["a.SLDPRT", "C:/proj/a.SLDPRT", "b.SLDPRT", "C:/proj/b.SLDPRT", "c.SLDPRT", ""]
    sw = FakeSw(deps=deps)
    ops = make_ops(existing={"C:/proj/a.SLDPRT"})
    result = ft.inspect_features(sw, part_tree(), ["dependencies"], 500, traverse_dependencies=True, ops=ops)
    info = result["dependencies"]
    assert sw.calls == [("C:/proj/part.SLDPRT", True, True, False)]
    assert info["source"] == "GetDocumentDependencies2"
    assert info["traverse"] is True
    assert info["total"] == 3 and info["missing_count"] == 2
    assert info["items"] == [
        {"name": "a.SLDPRT", "path": "C:/proj/a.SLDPRT", "missing": False},
        {"name": "b.SLDPRT", "path": "C:/proj/b.SLDPRT", "missing": True},
        {"name": "c.SLDPRT", "path": "", "missing": True},
    ]
    assert "features" not in result


def test_dependencies_empty_and_none():
    info = ft.inspect_features(FakeSw(deps=None), part_tree(), ["dependencies"], 5, ops=make_ops())["dependencies"]
    assert info["total"] == 0 and info["missing_count"] == 0 and info["items"] == []


def test_dependencies_fall_back_to_model_api_when_document_api_fails():
    model = part_tree()
    sw = FakeSw(fail_doc_deps=True)
    ops = ft.FeatureTreeOps(file_exists=lambda path: True)
    info = ft.inspect_features(sw, model, ["dependencies"], 5, ops=ops)["dependencies"]
    assert info["source"] == "GetDependencies2"
    assert model.GetDependencies2_calls == [(False, True, False)]
    assert info["items"] == [{"name": "a.SLDPRT", "path": "C:/proj/a.SLDPRT", "missing": False}]


def test_dependencies_reject_odd_array_and_unsaved_document():
    with pytest.raises(RuntimeError, match="成对"):
        ft.inspect_features(FakeSw(deps=["a", "b", "c"]), part_tree(), ["dependencies"], 5, ops=make_ops())
    unsaved = FakeModel([FakeFeature("x", "RefPlane")], path="")
    with pytest.raises(RuntimeError, match="还没保存"):
        ft.inspect_features(FakeSw(deps=[]), unsaved, ["dependencies"], 5, ops=make_ops())


def test_resolve_target_by_path_uses_open_documents_without_activating():
    other = FakeModel([], path="C:/proj/other.SLDPRT")
    wanted = FakeModel([], doc_type=2, path="C:/proj/asm.SLDASM")
    sw = FakeSw(models=[other, wanted])
    assert ft.resolve_target(sw, other, "C:/proj/asm.SLDASM") is wanted
    assert ft.resolve_target(sw, other, "asm.sldasm") is wanted
    assert ft.resolve_target(sw, other, None) is other
    assert not hasattr(sw, "ActivateDoc3")


def test_resolve_target_errors_are_short():
    docs = [FakeModel([], path=f"C:/proj/p{i}.SLDPRT") for i in range(30)]
    sw = FakeSw(models=docs)
    with pytest.raises(RuntimeError, match="未打开") as info:
        ft.resolve_target(sw, None, "C:/proj/missing.SLDPRT")
    assert "p29" not in str(info.value)
    with pytest.raises(RuntimeError, match="没有激活"):
        ft.resolve_target(sw, None, None)
    drawing = FakeModel([], doc_type=3, path="C:/proj/d.SLDDRW")
    with pytest.raises(RuntimeError, match="只支持零件"):
        ft.resolve_target(sw, drawing, None)


def test_tool_registered_read_only_and_input_validation():
    import server

    assert "solidworks_inspect_features" in server.mcp._tool_manager._tools
    assert policy.classify("solidworks_inspect_features")[0] is policy.Effect.READ
    params = server.SolidWorksInspectFeaturesInput()
    assert params.include == ["features"] and params.max_features == 500
    with pytest.raises(ValueError):
        server.SolidWorksInspectFeaturesInput(include=["bogus"])
    with pytest.raises(ValueError):
        server.SolidWorksInspectFeaturesInput(include=[])
    with pytest.raises(ValueError):
        server.SolidWorksInspectFeaturesInput(max_features=0)
