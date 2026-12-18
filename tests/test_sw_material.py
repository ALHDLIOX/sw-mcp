"""Offline material library, COM binding and assignment checks."""
from types import SimpleNamespace as NS

import pytest
from offline_com import offline_com

with offline_com():
    from scripts import sw_connect, sw_document_data, sw_material, sw_measure, sw_review, sw_weldment


EXACT = "AISI Type 316L stainless steel"
DB = "SOLIDWORKS Materials"


@pytest.fixture
def library(tmp_path):
    path = tmp_path / f"{DB}.sldmat"
    path.write_text(f'<db xmlns="urn:test"><material name="{EXACT}"/><material name="A-B"/>'
                    '<material name="AB"/></db>')
    return path


class Part:
    GetType = 1
    GetTitle = "sample"
    GetPathName = ""
    FirstFeature = None
    MaterialIdName = "old|steel"
    Extension = NS(CreateMassProperty=NS(Mass=1, Volume=0.001))
    writes = 0

    def SetMaterialPropertyName2(self, config, path, name):
        self.writes += 1
        self.MaterialIdName = f"{path}|{name}"

    def EditRebuild3(self):
        self.Extension = NS(CreateMassProperty=NS(Mass=2, Volume=0.001))


def test_library_and_rebuild(library):
    sw = NS(GetMaterialDatabases=lambda: (str(library),))
    assert sw_material.resolve_material(library, "A-B") == "A-B"
    assert sw_material.resolve_material(library, EXACT) == EXACT
    part = Part()
    for invalid in ("a b", "unknown"):
        with pytest.raises(ValueError, match="候选"):
            sw_material.set_material(sw, part, invalid)
    assert not part.writes
    result = sw_material.set_material(sw, part, "AISI 316L Stainless Steel")
    assert result["material_name"] == EXACT
    assert result["material_database"] == str(library)
    assert result["mass_g"] == 2000 and result["mass_kg"] == 2
    assert result["density_kg_m3"] == 2000


def test_silent_failure(library):
    part = Part()
    part.SetMaterialPropertyName2 = lambda *args: None
    with pytest.raises(RuntimeError, match="回读"):
        sw_material.set_material(None, part, EXACT, str(library))
    part.GetType = 2
    with pytest.raises(ValueError, match="零件"):
        sw_material.set_material(None, part, EXACT, str(library))
    assert sw_measure.collect_mass_properties(part)["material_name"] is None


@pytest.mark.parametrize("dynamic", [True, False])
def test_bindings(dynamic, monkeypatch):
    def invoke(*args):
        values = (EXACT, DB) if args[0] == "" else (0, "raw", "resolved", True, False)
        outputs = args[1:] if len(values) == 2 else args[2:]
        if dynamic:
            for out, value in zip(outputs, values[1:], strict=True):
                assert out.kind & 16384
                out.value = value
            return values[0]
        if outputs:
            raise TypeError("Type mismatch")
        return values

    part = Part()
    part.MaterialIdName = None
    part.Extension = NS(CustomPropertyManager=lambda config: part)
    proxy = NS() if dynamic else part
    proxy.Get6 = proxy.GetMaterialPropertyName2 = invoke
    if dynamic:
        part._oleobj_ = object()
        monkeypatch.setattr(sw_connect, "win32com_client", NS(dynamic=NS(DumbDispatch=lambda ole: proxy)))
    for result in (sw_measure.collect_mass_properties(part), sw_review.collect_model_summary(part)):
        assert result["material_name"] == EXACT
        assert result["material_database"] == DB
    for read in (sw_document_data.read_custom_property, sw_weldment._read_property):
        result = read(part, "test")
        assert result["raw"] == "raw" and result["resolved"] == "resolved"
        assert result["was_resolved"]


def test_configuration_and_conflicting_readback(library):
    part = Part()
    part.ConfigurationManager = NS(ActiveConfiguration=NS(Name="original"))
    switches = []
    part.ShowConfiguration2 = lambda name: switches.append(name) or True
    part.GetMaterialPropertyName2 = lambda config: ("old", DB)
    with pytest.raises(RuntimeError, match="回读"):
        sw_material.set_material(None, part, EXACT, str(library), "target")
    assert switches == ["target", "original"]


def test_installation_path(library):
    directory = library.parent / "lang" / "chinese-simplified" / "sldmaterials"
    directory.mkdir(parents=True)
    path = library.rename(directory / library.name)
    sw = NS(GetExecutablePath=str(library.parent / "SLDWORKS.exe"))
    assert sw_material.find_database(sw, DB) == path
