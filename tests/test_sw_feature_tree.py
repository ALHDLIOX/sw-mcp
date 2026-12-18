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
    def __init__(self, segments, status, normal, ref=None):
        self.ref = ref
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
        reference_entity=lambda sketch: sketch.ref,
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
    sketch2 = FakeFeature("草图2", "ProfileFeature", sketch=FakeSketch(1, 2, [0.0, 0.0, -1.0]))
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
    assert sketch1["placement"] == {
        "kind": "plane", "name": "前视基准面", "source": "inferred", "normal": [0.0, 0.0, 1.0]}
    assert sketch1["segment_count"] == 4
    assert sketch1["fully_defined"] is True and sketch1["constrained_status"] == 3
    # 草图2 的父特征是凸台：面所属特征
    assert sketch2["placement"] == {
        "kind": "face", "feature": "凸台-拉伸1", "source": "inferred", "normal": [0.0, 0.0, -1.0]}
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
    assert first["placement"] == {"kind": "plane", "name": "前视基准面", "source": "inferred"}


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


class FakeComponent:
    def __init__(self, suppressed):
        self.IsSuppressed = suppressed


def test_assembly_top_level_features_without_descending_into_components():
    origin = FakeFeature("原点", "OriginProfileFeature")
    comp1 = FakeFeature("底座<1>", "Reference", sketch=FakeComponent(False))
    # 318 实测：组件特征的 IFeature.IsSuppressed 恒为 False，压缩状态要读组件本身
    comp2 = FakeFeature("轴<1>", "Reference", suppressed=False, sketch=FakeComponent(True))
    mates = FakeFeature("配合", "MateGroup")
    mate1 = FakeFeature("重合1", "MateCoincident")
    link(comp1, mate1)
    link(comp2, mate1)
    asm = FakeModel(chain([origin, comp1, comp2, mates, mate1]), doc_type=2, path="C:/proj/asm.SLDASM")
    result = ft.inspect_features(FakeSw(), asm, ["features", "sketches"], 500, ops=make_ops())
    assert [item["type"] for item in result["features"]] == [
        "OriginProfileFeature", "Reference", "Reference", "MateGroup", "MateCoincident"]
    assert result["features"][1]["suppressed"] is False
    assert result["features"][2]["suppressed"] is True
    assert result["features"][4]["parents"] == ["底座<1>", "轴<1>"]
    assert result["features"][1]["children"] == ["重合1"]
    assert result["sketches"] == []


def test_3d_sketch_has_no_plane():
    sketch = FakeFeature("3D草图1", "3DProfileFeature", sketch=FakeSketch(2, 2, None))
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
    model = part_tree()
    model.GetDependencies2 = lambda *args: None  # 备用接口也空：确实没有依赖，但要写明两个接口都空
    info = ft.inspect_features(FakeSw(deps=None), model, ["dependencies"], 5, ops=make_ops())["dependencies"]
    assert info["total"] == 0 and info["missing_count"] == 0 and info["items"] == []
    assert "核对也为空" in info["note"]


def test_empty_primary_result_is_cross_checked_not_trusted():
    model = part_tree()  # 备用接口返回一个依赖
    sw = FakeSw(deps=[])
    ops = ft.FeatureTreeOps(file_exists=lambda path: True)
    info = ft.inspect_features(sw, model, ["dependencies"], 5, ops=ops)["dependencies"]
    assert info["source"] == "GetDependencies2"
    assert info["total"] == 1
    assert "返回空" in info["note"]
    # 备用接口出错：不当成“没有依赖”，说明结果不可信
    def broken(*args):
        raise RuntimeError("COM")
    model.GetDependencies2 = broken
    info = ft.inspect_features(sw, model, ["dependencies"], 5, ops=ops)["dependencies"]
    assert info["total"] == 0 and "不可信" in info["note"]
    # 主接口有结果时不多调一次
    good = FakeSw(deps=["a.SLDPRT", "C:/proj/a.SLDPRT"])
    model2 = part_tree()
    ft.inspect_features(good, model2, ["dependencies"], 5, ops=ops)
    assert model2.GetDependencies2_calls == []


def test_dependencies_fall_back_to_model_api_when_document_api_fails():
    model = part_tree()
    sw = FakeSw(fail_doc_deps=True)
    ops = ft.FeatureTreeOps(file_exists=lambda path: True)
    info = ft.inspect_features(sw, model, ["dependencies"], 5, ops=ops)["dependencies"]
    assert info["source"] == "GetDependencies2"
    assert "已改用" in info["note"]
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


def _face_sketch_model(parents_of_sketch, ref=None):
    """凸台、一个面上的草图；parents_of_sketch 为草图的父特征。"""
    boss = FakeFeature("凸台-拉伸1", "Extrusion")
    sketch = FakeFeature("草图2", "ProfileFeature", sketch=FakeSketch(3, 3, [0.0, 0.0, 1.0], ref=ref))
    for parent in parents_of_sketch(boss):
        link(parent, sketch)
    return FakeModel(chain([boss, sketch]))


def test_face_sketch_with_constraint_to_plane_is_ambiguous_not_wrong():
    right = FakeFeature("右视基准面", "RefPlane")
    model = _face_sketch_model(lambda boss: [boss, right])
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement["kind"] == "ambiguous" and placement["source"] == "inferred"
    assert placement["candidates"] == [{"name": "凸台-拉伸1", "type": "Extrusion"},
                                       {"name": "右视基准面", "type": "RefPlane"}]
    assert placement["normal"] == [0.0, 0.0, 1.0]


def test_origin_parent_is_ignored_when_inferring():
    origin = FakeFeature("原点", "OriginProfileFeature")
    model = _face_sketch_model(lambda boss: [origin, boss])
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement["kind"] == "face" and placement["feature"] == "凸台-拉伸1"
    only_origin = _face_sketch_model(lambda boss: [origin])
    placement = ft.inspect_features(FakeSw(), only_origin, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement["kind"] == "unknown"


def test_reference_entity_wins_over_parent_inference():
    right = FakeFeature("右视基准面", "RefPlane")
    face = type("Face", (), {})()
    face.GetFeature = FakeFeature("凸台-拉伸1", "Extrusion")
    model = _face_sketch_model(lambda boss: [boss, right], ref=(face, 2))
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement == {"kind": "face", "feature": "凸台-拉伸1", "source": "GetReferenceEntity",
                         "normal": [0.0, 0.0, 1.0]}
    plane = FakeFeature("前视基准面", "RefPlane")
    model = _face_sketch_model(lambda boss: [boss, right], ref=(plane, 4))
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement["kind"] == "plane" and placement["name"] == "前视基准面"
    assert placement["source"] == "GetReferenceEntity"


def test_reference_entity_failure_or_unknown_type_falls_back():
    def boom(_sketch):
        raise RuntimeError("COM")

    model = _face_sketch_model(lambda boss: [boss])
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50,
                                    ops=make_ops(reference_entity=boom))["sketches"][0]["placement"]
    assert placement["kind"] == "face" and placement["source"] == "inferred"
    model = _face_sketch_model(lambda boss: [boss], ref=(object(), 99))
    placement = ft.inspect_features(FakeSw(), model, ["sketches"], 50, ops=make_ops())["sketches"][0]["placement"]
    assert placement["source"] == "inferred"


@pytest.mark.parametrize("status,expected", [(1, None), (2, False), (3, True), (4, False), (5, False),
                                             (6, False), (7, None)])
def test_constrained_status_enum_mapping(status, expected):
    sketch = FakeFeature("草图1", "ProfileFeature", sketch=FakeSketch(2, status, [0.0, 0.0, 1.0]))
    result = ft.inspect_features(FakeSw(), FakeModel([sketch]), ["sketches"], 5, ops=make_ops())
    assert result["sketches"][0]["fully_defined"] is expected
    assert result["sketches"][0]["constrained_status"] == status


def test_one_feature_relation_failure_does_not_fail_the_call():
    model = part_tree()

    def parents(feature):
        if feature.Name == "前视基准面":
            raise RuntimeError("COM exploded")
        return feature.GetParents

    result = ft.inspect_features(FakeSw(), model, ["features", "sketches"], 50, ops=make_ops(parents=parents))
    by_name = {item["name"]: item for item in result["features"]}
    assert by_name["前视基准面"]["parents"] is None
    assert "COM exploded" in by_name["前视基准面"]["error"]
    assert by_name["前视基准面"]["children"] == ["草图1"]  # 子特征照常读
    assert "error" not in by_name["凸台-拉伸1"]
    assert by_name["凸台-拉伸1"]["parents"] == ["草图1"]
    assert len(result["features"]) == 6 and len(result["sketches"]) == 2
    # 子特征失败同理
    result = ft.inspect_features(FakeSw(), part_tree(), ["features"], 50,
                                 ops=make_ops(children=lambda f: (_ for _ in ()).throw(RuntimeError("kids"))))
    assert all(item["children"] is None and "kids" in item["error"] for item in result["features"])


def test_suppression_read_failure_is_none():
    def boom(_feature):
        raise RuntimeError("COM")

    result = ft.inspect_features(FakeSw(), part_tree(), ["features"], 50, ops=make_ops(is_suppressed=boom))
    assert all(item["suppressed"] is None for item in result["features"])


def test_component_suppression_unreadable_is_none_not_feature_flag():
    # 组件对象拿不到时给 None，不退回 IFeature.IsSuppressed（那个值对组件恒为 False）
    comp = FakeFeature("缺失件<1>", "Reference", suppressed=False, sketch=None)
    asm = FakeModel([comp], doc_type=2, path="C:/proj/asm.SLDASM")
    result = ft.inspect_features(FakeSw(), asm, ["features"], 10, ops=make_ops())
    assert result["features"][0]["suppressed"] is None


class _BoundPatch:
    """替换 server 里的连接和绑定判断，不碰真机。"""

    def __init__(self, monkeypatch, server, bound, active, opened=()):
        self.sw = FakeSw(models=list(opened))
        self.activated = []
        monkeypatch.setattr(server, "has_bound_document", lambda: bound)
        monkeypatch.setattr(server, "_active_model_required", lambda: (self.sw, active))
        monkeypatch.setattr(server, "connect_solidworks", lambda **kw: (self.sw, active), raising=False)


def test_server_target_unbound_finds_open_document_by_path_without_activating(monkeypatch):
    import server

    active = FakeModel([], path="C:/proj/a.SLDPRT")
    other = FakeModel([], doc_type=2, path="C:/proj/b.SLDASM")
    patch = _BoundPatch(monkeypatch, server, False, active, opened=[active, other])
    params = server.SolidWorksInspectFeaturesInput(document_path="C:/proj/b.SLDASM")
    sw, model = server._inspect_features_target(params)
    assert model is other and sw is patch.sw
    assert not hasattr(patch.sw, "ActivateDoc3")
    _sw, model = server._inspect_features_target(server.SolidWorksInspectFeaturesInput())
    assert model is active


def test_server_target_bound_only_allows_the_active_document(monkeypatch):
    import server

    active = FakeModel([], path="C:/proj/a.SLDPRT")
    other = FakeModel([], doc_type=2, path="C:/proj/b.SLDASM")
    _BoundPatch(monkeypatch, server, True, active, opened=[active, other])
    for allowed in ("C:/proj/a.SLDPRT", "c:\\proj\\A.sldprt", "a.SLDPRT"):
        _sw, model = server._inspect_features_target(server.SolidWorksInspectFeaturesInput(document_path=allowed))
        assert model is active
    with pytest.raises(RuntimeError, match="已绑定文档"):
        server._inspect_features_target(server.SolidWorksInspectFeaturesInput(document_path="C:/proj/b.SLDASM"))
    with pytest.raises(RuntimeError, match="已绑定文档"):
        server._inspect_features_target(server.SolidWorksInspectFeaturesInput(document_path="b.SLDASM"))


def test_feature_visibility_enums():
    features = [FakeFeature(str(i), "RefPlane") for i in range(4)]
    for i, feature in enumerate(features):
        feature.Visible = i
    for i in (0, 1):
        component = FakeComponent(False)
        component.Visible = i
        features.append(FakeFeature("part", "Reference", sketch=component))
    rows = ft.inspect_features(FakeSw(), FakeModel(chain(features)), ["features"], 50)["features"]
    assert [row["visible"] for row in rows] == ["unknown", "hidden", "shown", "unknown", "hidden", "shown"]


def test_visibility_assembly_and_readback():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from scripts import sw_visibility as vis

    features = chain([FakeFeature(kind, kind) for kind in vis.TYPES])
    part = FakeModel(features)
    part.GetTitle = "part"
    part.Save3 = Mock()
    root = FakeModel([], 2, "C:/root.SLDASM")
    root.Save3 = Mock()
    root.GetComponents = Mock(return_value=[
        SimpleNamespace(Name2=name, GetSuppression2=Mock(return_value=state), IsSuppressed=state in (0, 1, 4),
                        GetModelDoc2=None if name == "missing" else part)
        for name, state in [("a", 2), ("sub/b", 2), ("off", 0), ("missing", 2), ("light", 1), ("fully_light", 4)]])
    for feature in features:
        feature.Visible = 2
        feature.Select2 = lambda append, mark, f=feature: setattr(part, "selected", f) or True
    part.BlankSketch = Mock(side_effect=lambda: setattr(part.selected, "Visible", 1))
    part.BlankRefGeom = Mock(side_effect=lambda: setattr(part.selected, "Visible", 1))
    part.UnblankSketch = Mock(side_effect=lambda: setattr(part.selected, "Visible", 2))
    part.UnBlankRefGeom = Mock(side_effect=lambda: setattr(part.selected, "Visible", 2))
    result = vis.list_visible(root)
    root.GetComponents.assert_called_once_with(False)
    assert len(result["features"]) == 6
    assert result["features"][0]["component_names"] == ["a", "sub/b"]
    assert {s["component_name"]: s["reason"] for s in result["skipped_components"]} == {
        "off": "suppressed", "missing": "unloaded", "light": "lightweight", "fully_light": "lightweight",
    }
    assert not vis.list_visible(root, recursive=False)["features"]
    result = vis.set_visibility(root, hide_all=True)
    assert part.BlankSketch.call_count == 2
    assert part.BlankRefGeom.call_count == 4
    assert len(result["changed"]) == 6 and not result["failed"]
    assert result["modified_documents"] == [part.GetPathName]
    assert "未保存" in result["reminder"]
    assert not vis.list_visible(root)["features"]
    assert not vis.set_visibility(root, hide_all=True)["reminder"]
    vis.set_visibility(root, targets=[dict(document_path=part.GetPathName, feature_name="ProfileFeature")], visible=True)
    part.UnblankSketch.assert_called_once_with()
    part.UnBlankRefGeom.assert_not_called()
    vis.set_visibility(part, targets=[dict(feature_name="RefAxis")], visible=True)
    part.UnBlankRefGeom.assert_called_once_with()
    assert len(vis.list_visible(root)["features"]) == 2
    part.BlankSketch = lambda: None
    result = vis.set_visibility(root, hide_all=True, types=["ProfileFeature"])
    assert result["failed"][0]["visible"] == "shown"
    assert not result["modified_documents"]
    assert not result["reminder"]
    root.Save3.assert_not_called()
    part.Save3.assert_not_called()
