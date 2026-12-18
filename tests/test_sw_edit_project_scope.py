"""Unit tests for project-centric dimension discovery and document budgeting."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from sw_connect import count_top_level_documents, top_level_documents  # noqa: E402
from sw_edit import delete_feature, list_dimensions  # noqa: E402


class FakeParameter:
    def __init__(self, value_mm):
        self.SystemValue = value_mm / 1000.0


class FakeDisplayDimension:
    def __init__(self, name):
        self._name = name

    def GetNameForSelection(self):
        return self._name


class FakeFeature:
    def __init__(self, name, type_name, dimensions=(), next_feature=None):
        self.Name = name
        self._type = type_name
        self._dimensions = list(dimensions)
        self._next = next_feature

    def GetTypeName2(self):
        return self._type

    def GetFirstDisplayDimension(self):
        return self._dimensions[0] if self._dimensions else None

    def GetNextDisplayDimension(self, current):
        index = self._dimensions.index(current)
        return self._dimensions[index + 1] if index + 1 < len(self._dimensions) else None

    def GetNextFeature(self):
        return self._next


class FakeModel:
    def __init__(self, features, values):
        self._first = features[0]
        self._values = values

    def FirstFeature(self):
        return self._first

    def Parameter(self, name):
        return FakeParameter(self._values[name]) if name in self._values else None


def test_list_dimensions_dedupes_absorbed_sketch_dimensions_and_skips_folders():
    sketch = FakeFeature(
        "草图1",
        "ProfileFeature",
        [FakeDisplayDimension("D1@草图1"), FakeDisplayDimension("D2@草图1")],
    )
    extrude = FakeFeature(
        "凸台-拉伸1",
        "Extrusion",
        [
            FakeDisplayDimension("D1@凸台-拉伸1"),
            FakeDisplayDimension("D1@草图1"),
        ],
    )
    folder = FakeFeature("实体", "SolidBodyFolder", [FakeDisplayDimension("D1@草图1")])
    sketch._next = extrude
    extrude._next = folder
    model = FakeModel(
        [sketch, extrude, folder],
        {"D1@草图1": 60.0, "D2@草图1": 40.0, "D1@凸台-拉伸1": 8.0},
    )

    result = list_dimensions(model)

    assert result["truncated"] is False
    assert [item["name"] for item in result["dimensions"]] == [
        "D1@草图1",
        "D2@草图1",
        "D1@凸台-拉伸1",
    ]
    assert result["dimensions"][2]["value_mm"] == 8.0


class FakeComponent:
    def __init__(self, path, model=None):
        self._path = path
        self._model = model

    def GetPathName(self):
        return self._path

    def GetModelDoc2(self):
        return self._model


class FakeDocument:
    def __init__(self, path, doc_type, components=()):
        self._path = path
        self._type = doc_type
        self._components = list(components)

    def GetPathName(self):
        return self._path

    def GetType(self):
        return self._type

    def GetComponents(self, top_level_only):
        return list(self._components)


class FakeApp:
    def __init__(self, documents):
        self._documents = documents

    def GetDocuments(self):
        return list(self._documents)


def test_top_level_documents_excludes_assembly_components():
    part = FakeDocument(r"C:\project\base.SLDPRT", 1)
    assembly = FakeDocument(
        r"C:\project\project.SLDASM",
        2,
        [FakeComponent(r"C:\project\base.SLDPRT", part)],
    )
    sw = FakeApp([assembly, part])

    assert count_top_level_documents(sw) == 1
    assert [doc.GetPathName() for doc in top_level_documents(sw)] == [r"C:\project\project.SLDASM"]


class DeleteModel:
    def __init__(self):
        self.Extension = self
        self.sketch = FakeFeature("S", "3DProfileFeature")
        self.sketch.GetChildren = lambda: ()
        self.fillet = FakeFeature("Round", "Fillet")
        self.leave_sketch = False
        self.cut = FakeFeature("Cut1", "RevCut")
        self.cut.GetFirstSubFeature = lambda: self.sketch
        self.items = [self.sketch, self.cut, self.fillet, FakeFeature("Other", "ProfileFeature")]
        self.calls = []
        for item in self.items:
            item.Select2 = lambda *args, target=item: self.select(target)

    def select(self, item):
        self.selected = item
        return True

    def FirstFeature(self):
        for i, item in enumerate(self.items):
            item._next = self.items[i + 1] if i + 1 < len(self.items) else None
        return self.items[0]

    def ClearSelection2(self, clear):
        self.selected = None

    def EditRebuild3(self):
        return True

    def DeleteSelection2(self, flags):
        self.calls.append(flags)
        self.items.remove(self.selected)
        if flags & 1:
            self.items.remove(self.fillet)
        if flags & 2 and not self.leave_sketch:
            self.items.remove(self.sketch)
        return True

    def EditDelete(self):
        self.calls.append(self.selected.Name)
        self.items.remove(self.selected)
        return True


@pytest.mark.parametrize("absorbed,children,call", [
    (False, False, "Cut1"),
    (False, True, 1),
    (True, False, 2),
    (True, True, 3),
])
def test_delete_revcut_options(absorbed, children, call):
    model = DeleteModel()
    result = delete_feature(model, "Cut1", delete_absorbed=absorbed, delete_children=children)
    assert result["success"] and model.calls == [call]
    assert (model.fillet not in model.items) == children
    assert (model.sketch not in model.items) == absorbed
    assert result["deleted_sketches"] == (["S"] if absorbed else [])
    assert result["deleted_features"] == ["Cut1"] + (["S"] if absorbed else []) + (["Round"] if children else [])


@pytest.mark.parametrize("sharing", ["none", "absorbed", "reference"])
def test_residual_sketch(sharing):
    model = DeleteModel()
    model.leave_sketch = True
    if sharing == "absorbed":
        model.fillet.GetFirstSubFeature = lambda: model.sketch
    elif sharing == "reference":
        model.sketch.GetChildren = lambda: (model.fillet,)
    result = delete_feature(model, "Cut1", delete_absorbed=True)
    shared = sharing != "none"
    assert result["success"] and result["sketch_kept"] == shared
    assert result["retained_shared_sketches"] == (["S"] if shared else [])
    assert result["deleted_sketches"] == ([] if shared else ["S"])
    assert result["failed_sketches"] == []
    assert model.calls == ([2] if shared else [2, "S"])


def test_unverified_references_prevent_cleanup():
    model = DeleteModel()
    model.leave_sketch = True
    del model.sketch.GetChildren
    result = delete_feature(model, "Cut1", delete_absorbed=True)
    assert not result["success"] and result["failed_sketches"] == ["S"]
    assert model.calls == [2]


@pytest.mark.parametrize("kind", ["Blend", "BlendCut", "ProfileFeature", "3DProfileFeature"])
def test_direct_delete_classification(kind):
    model = DeleteModel()
    model.items[-1]._type = kind
    result = delete_feature(model, "Other")
    assert result["success"] and result["deleted_features"] == ["Other"]
    assert result["deleted_sketches"] == (["Other"] if kind.endswith("ProfileFeature") else [])


def test_rollback_keeps_sketch():
    model = DeleteModel()
    with pytest.raises(ValueError, match="草图"):
        delete_feature(model, "S", allow_sketch=False)
    result = delete_feature(model, "Cut1", allow_sketch=False)
    assert result["success"] and result["sketch_kept"]
    assert result["deleted_sketches"] == []
    assert model.calls == ["Cut1"]


def test_failed_flagged_delete():
    model = DeleteModel()
    model.DeleteSelection2 = lambda flags: False
    result = delete_feature(model, "Cut1", delete_absorbed=True)
    assert not result["success"] and not result["deleted"]
    assert result["error"] and not model.calls


def test_mcp_delete_defaults(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server

    params = server.SolidWorksDeleteFeatureInput(feature_name="Cut1")
    assert params.delete_absorbed and not params.delete_children
