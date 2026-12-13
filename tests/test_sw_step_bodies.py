"""读 STEP 的共用部分（sw_step_bodies）与两个工具共用后的一致性：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_import_step as imp  # noqa: E402
from scripts import sw_replace_body as rb  # noqa: E402
from scripts import sw_step_bodies as sb  # noqa: E402
from tests.test_sw_replace_body import FakeStepDoc, Rig  # noqa: E402


def fake_option_ops(prefs, state_path):
    return sb.OptionOps(
        resolve_option=lambda name, fallback: {"swMultiCAD_Enable3DInterconnect": 691,
                                               "swImportMultBodyAsPartData": 220,
                                               "swImportNeutralAssemblyStructureMapping": 579}.get(name, fallback),
        get_toggle=lambda sw, i: prefs[i], set_toggle=lambda sw, i, v: prefs.__setitem__(i, v),
        get_int=lambda sw, i: prefs[i], set_int=lambda sw, i, v: prefs.__setitem__(i, v),
        state_path=lambda: str(state_path))


def test_both_tools_share_the_same_functions():
    # 两边不再各抄一份：同一个对象
    assert rb.read_body_metrics is sb.read_body_metrics and imp.read_body_metrics is sb.read_body_metrics
    assert rb.solid_bodies is sb.solid_bodies and imp.solid_bodies is sb.solid_bodies
    assert rb.ReplaceOps().create_feature is sb.create_feature_from_body and imp.ImportOps().create_feature is sb.create_feature_from_body
    assert rb.ReplaceOps().delete_feature is sb.delete_feature and imp.ImportOps().delete_feature is sb.delete_feature
    assert imp.IMPORT_OPTIONS is sb.IMPORT_OPTIONS and issubclass(imp.ImportOps, sb.OptionOps)
    assert issubclass(rb.ReplaceBodyError, sb.StepBodiesError) and issubclass(imp.ImportStepError, sb.StepBodiesError)


def test_default_replace_load_goes_through_the_shared_option_handling(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    prefs = {691: True, 220: False, 579: 7}
    seen = {}
    plain_load = rig.ops.load_step

    def raw(sw, path):
        seen["during"] = dict(prefs)
        return plain_load(sw, path)

    monkeypatch.setattr(sb, "load_step_raw", raw)
    rig.ops.option_ops = fake_option_ops(prefs, tmp_path / "state.json")
    rig.ops.load_step = None
    rig.ops.__post_init__()
    result = rig.run()
    assert result["status"] == "ok"
    assert seen["during"] == {691: False, 220: True, 579: 2}  # 与 solidworks_import_step_into_active 读 STEP 时一样
    assert prefs == {691: True, 220: False, 579: 7} and not (tmp_path / "state.json").exists()
    assert result["options"]["restored"]["3D Interconnect"] == {"original": True, "during_import": False, "now": True}


def test_replace_reports_options_that_did_not_come_back_even_on_failure(tmp_path, monkeypatch):
    rig = Rig(tmp_path, step_doc=FakeStepDoc(bodies=[]))  # STEP 里读不到实体：load_step 阶段失败
    prefs = {691: True, 220: False, 579: 7}
    plain_load = rig.ops.load_step
    monkeypatch.setattr(sb, "load_step_raw", plain_load)
    ops = fake_option_ops(prefs, tmp_path / "state.json")
    real = ops.set_toggle
    calls = {"n": 0}

    def sticky(sw, option_id, value):
        calls["n"] += 1
        if option_id == 691 and calls["n"] > 2:
            return
        real(sw, option_id, value)

    ops.set_toggle = sticky
    rig.ops.option_ops, rig.ops.load_step = ops, None
    rig.ops.__post_init__()
    result = rig.run()
    assert result["status"] == "error" and result["stage"] == "load_step"
    assert any("3D Interconnect" in w and "原值 True" in w for w in result["warnings"])
    assert (tmp_path / "state.json").exists()  # 没恢复干净：留着，下次调用先恢复


def test_metrics_are_rounded_and_compared_the_same_way_for_both_tools():
    body = SimpleNamespace(GetMassProperties=lambda d: [0, 0, 0, 1.23456789e-4, 0, 0],
                           GetBodyBox=lambda: [0, 0, 0, 0.1, 0.05, 0.02], GetFaceCount=lambda: 12)
    metrics = sb.read_body_metrics(body)
    assert metrics["volume_mm3"] == pytest.approx(123456.789, abs=1e-6) and metrics["bbox_max_mm"] == [100.0, 50.0, 20.0]
    assert sb.compare_single_bodies(metrics, dict(metrics))["problems"] == []
    other = {**metrics, "face_count": 13}
    assert any("面数" in p for p in sb.compare_single_bodies(metrics, other)["problems"])


def make_sw(docs_):
    closed = []

    def close_doc(name):
        closed.append(name)
        for doc in docs_:
            if name in (doc.GetTitle(), doc.GetPathName()) and (name == doc.GetTitle() or doc.GetPathName()):
                docs_.remove(doc)
                break

    return SimpleNamespace(CloseDoc=close_doc, GetDocuments=lambda: list(docs_)), closed


def doc(title, path=""):
    return SimpleNamespace(GetTitle=lambda: title, GetPathName=lambda: path)


@pytest.mark.parametrize("temp_title,other_titles,expected", [
    ("model.SLDPRT", [], "model.SLDPRT"),          # 唯一且与目标不同名：按标题关
    ("P117.SLDPRT", [], "C:/s/P117.step"),         # 与目标同名：不按标题，只试 STEP 路径
    ("model.SLDPRT", ["model.SLDASM"], "C:/s/P117.step"),  # 标题（去扩展名）不唯一：同样不按标题
])
def test_close_temp_document_rule(temp_title, other_titles, expected):
    target = doc("P117", "C:/w/P117.SLDPRT")
    temp = doc(temp_title)
    others = [doc(t, "C:/x/" + t) for t in other_titles]
    sw, closed = make_sw([target, temp] + others)
    sb.close_temp_document(sw, temp, "C:/s/P117.step", "C:/w/P117.SLDPRT")
    assert closed == [expected]


def test_close_temp_document_with_path_uses_the_path():
    target, temp = doc("P117", "C:/w/P117.SLDPRT"), doc("a", "C:/t/a.SLDPRT")
    sw, closed = make_sw([target, temp])
    sb.close_temp_document(sw, temp, "C:/s/a.step", "C:/w/P117.SLDPRT")
    assert closed == ["C:/t/a.SLDPRT"]


def test_close_and_verify_reports_collateral_closes():
    target, temp, bystander = doc("P117", "C:/w/P117.SLDPRT"), doc("m"), doc("Other", "C:/o/Other.SLDPRT")
    docs_ = [target, temp, bystander]
    sw, _ = make_sw(docs_)

    def close_two():
        docs_.remove(temp)
        docs_.remove(bystander)

    ok, note = sb.close_and_verify(sw, temp, close_two, lambda: True)
    assert ok is False and "多关了别的文档" in note and "Other" in note
