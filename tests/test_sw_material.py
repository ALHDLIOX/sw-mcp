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
        return True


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


@pytest.mark.parametrize("dynamic,windows_shape", [(True, True), (True, False), (False, False)])
def test_bindings(dynamic, windows_shape, monkeypatch):
    if windows_shape:
        def variant(kind, value):
            return NS(varianttype=kind, value=value)

        for module in (sw_connect, sw_document_data, sw_weldment):
            monkeypatch.setattr(module, "VARIANT", variant)

    def invoke(*args):
        values = (EXACT, DB) if args[0] == "" else (0, "raw", "resolved", True, False)
        outputs = args[1:] if len(values) == 2 else args[2:]
        if dynamic:
            for out, value in zip(outputs, values[1:], strict=True):
                assert getattr(out, "varianttype", getattr(out, "kind", None)) & 16384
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


@pytest.mark.parametrize("suffix", ["", "|277"])
@pytest.mark.parametrize("both", [False, True])
def test_material_id_formats(tmp_path, suffix, both):
    name = "1.0038 (S235JR)"
    path = tmp_path / "MY MATERIALS.sldmat"
    path.write_text(f'<db><material name="{name}"/></db>')
    part = Part()
    part.MaterialIdName = f"MY MATERIALS|{name}{suffix}"
    part.SetMaterialPropertyName2 = lambda *args: None
    if both:
        part.GetMaterialPropertyName2 = lambda config: (name, "MY MATERIALS")
    result = sw_material.set_material(None, part, name, str(path))
    for report in (result, sw_review.collect_model_summary(part), sw_measure.collect_mass_properties(part)):
        assert report["material_name"] == name
        assert report["material_database"] == "MY MATERIALS"


def test_unknown_database_stays_unknown(library):
    part = Part()
    part.MaterialIdName = EXACT
    part.SetMaterialPropertyName2 = lambda *args: None
    assert sw_material.set_material(None, part, EXACT, str(library))["material_database"] is None


@pytest.mark.parametrize("failure", ["false", "exception", "raw", "configured"])
def test_rebuild_failure_or_conflict(library, failure, monkeypatch):
    part = Part()
    part.ConfigurationManager = NS(ActiveConfiguration=NS(Name="original"))
    switches = []
    part.ShowConfiguration2 = lambda name: switches.append(name) or True
    calls = []

    def read(config):
        calls.append(config)
        return EXACT, "Other" if failure == "configured" and len(calls) > 1 else DB

    def rebuild():
        if failure == "exception":
            raise RuntimeError("rebuild exception")
        if failure == "raw":
            part.MaterialIdName = f"Other|{EXACT}|277"
        return failure != "false"

    part.GetMaterialPropertyName2 = read
    part.EditRebuild3 = rebuild
    monkeypatch.setattr(sw_measure, "collect_mass_properties", lambda *a, **kw: pytest.fail("stale mass"))
    with pytest.raises(RuntimeError, match="重建失败|rebuild exception|回读"):
        sw_material.set_material(None, part, EXACT, str(library), "target")
    assert switches == ["target", "original"]
    assert calls == ["target"] * (2 if failure in ("raw", "configured") else 1)


@pytest.mark.parametrize("first", [None, TypeError(), 0x80020005, 0x8002000E, 0x8002000F])
def test_real_errors_survive_binding_retry(first, library):
    calls = []
    error = RuntimeError("server unavailable")
    error.hresult = -2147023174

    def invoke(*args):
        calls.append(args)
        if first is not None and len(calls) == 1:
            if isinstance(first, TypeError):
                raise first
            mismatch = RuntimeError("signature")
            mismatch.hresult = first - 2**32
            raise mismatch
        raise error

    part = Part()
    part.Get6 = part.GetMaterialPropertyName2 = invoke
    part.Extension = NS(CustomPropertyManager=lambda config: part)
    for read in (sw_document_data.read_custom_property, sw_weldment._read_property,
                 lambda obj, name: sw_material.set_material(None, obj, name, str(library))):
        calls.clear()
        with pytest.raises(RuntimeError) as caught:
            read(part, EXACT)
        assert caught.value is error
        assert len(calls) == (1 if first is None else 2)


def test_raw_read_failure_is_fatal_only_on_write(library):
    part = Part()

    def unavailable():
        raise RuntimeError("raw read failed")

    part.MaterialIdName = unavailable
    part.SetMaterialPropertyName2 = lambda *args: None
    part.GetMaterialPropertyName2 = lambda config: (EXACT, DB)
    assert sw_material.read_material(part) == (EXACT, DB)
    with pytest.raises(RuntimeError, match="raw read failed"):
        sw_material.set_material(None, part, EXACT, str(library))


def test_same_filename_different_paths(library):
    assert not sw_material._same_database("D:/new/Steels.sldmat", "C:/old/Steels.sldmat")
    other = library.parent / "other" / library.name
    other.parent.mkdir()
    other.write_bytes(library.read_bytes())
    sw = NS(GetMaterialDatabases=[library, other, library])
    with pytest.raises(ValueError, match="完整路径"):
        sw_material.find_database(sw, DB)
    part = Part()
    part.GetMaterialPropertyName2 = lambda config: (EXACT, str(other))
    with pytest.raises(RuntimeError, match="回读"):
        sw_material.set_material(sw, part, EXACT, str(library))


@pytest.mark.parametrize("success", [True, False])
def test_boolean_rebuild_property(library, monkeypatch, success):
    events = []

    class PropertyPart(Part):
        def GetMaterialPropertyName2(self, config, database):
            events.append("read")
            database.value = DB
            return EXACT

        @property
        def EditRebuild3(self):
            events.append("rebuild")
            return success

    def measure(model, **kwargs):
        events.append("measure")
        return {}

    monkeypatch.setattr(sw_measure, "collect_mass_properties", measure)
    if success:
        sw_material.set_material(None, PropertyPart(), EXACT, str(library))
        assert events == ["read", "rebuild", "read", "measure"]
    else:
        with pytest.raises(RuntimeError, match="重建失败"):
            sw_material.set_material(None, PropertyPart(), EXACT, str(library))
        assert events == ["read", "rebuild"]


@pytest.mark.parametrize("errors,expected_status", [([], "ok"), (["Mass 读取失败"], "warn")])
def test_mcp_set_material_normalizes_null_mass_status(monkeypatch, errors, expected_status):
    import sys
    from pathlib import Path

    mcp_dir = str(Path(__file__).resolve().parents[1] / "mcp-server")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import server

    part = Part()
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, *a, **k: op())
    monkeypatch.setattr(server, "_active_model_required", lambda: (None, part))
    monkeypatch.setattr(server, "_model_summary", lambda m: {"title": m.GetTitle})
    monkeypatch.setattr(
        server,
        "set_material",
        lambda sw, model, material, database, configuration: {
            "status": None,
            "material_name": EXACT,
            "material_database": DB,
            "errors": list(errors),
        },
        raising=False,
    )
    payload = server.solidworks_set_material(server.SolidWorksMaterialInput(material=EXACT))
    assert payload["status"] == expected_status
    assert payload["material_name"] == EXACT
    assert payload["document"]["title"] == "sample"
