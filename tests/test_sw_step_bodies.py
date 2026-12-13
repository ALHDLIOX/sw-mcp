"""读 STEP 的共用部分（sw_step_bodies）与两个工具共用后的一致性：假 COM，不连 SolidWorks。"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import uuid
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


def fake_option_ops(prefs, state_path, lock=None):
    return sb.OptionOps(
        lock=lock or contextlib.nullcontext,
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


class RetitleDoc:
    """没路径的临时文档：SetTitle2 能改标题（318 实测），``accept=False`` 模拟改不了。"""

    def __init__(self, title, accept=True, readback=None):
        self.title, self.accept, self.readback = title, accept, readback

    def GetTitle(self):
        return self.title

    def GetPathName(self):
        return ""

    def SetTitle2(self, title):
        if not self.accept:
            return False
        self.title = self.readback or title
        return True


def test_pathless_temp_same_name_as_target_is_retitled_then_closed():
    # #58 的同名情况（P117.step / P117.SLDPRT）：换成唯一标题后按它关，不再只能报“没关掉”
    target, temp = doc("P117", "C:/w/P117.SLDPRT"), RetitleDoc("P117.SLDPRT")
    sw, closed = make_sw([target, temp])
    ok, note = sb.close_and_verify(
        sw, temp, lambda: sb.close_temp_document(sw, temp, "C:/s/P117.step", "C:/w/P117.SLDPRT"),
        lambda: target in sw.GetDocuments())
    assert ok is True and note is None
    assert len(closed) == 1 and closed[0].startswith(sb.TEMP_TITLE_PREFIX)
    assert sw.GetDocuments() == [target]


@pytest.mark.parametrize("temp", [RetitleDoc("P117.SLDPRT", accept=False), RetitleDoc("P117.SLDPRT", readback="P117.SLDPRT")])
def test_retitle_refused_or_not_read_back_falls_back_to_the_old_rule(temp):
    target = doc("P117", "C:/w/P117.SLDPRT")
    sw, closed = make_sw([target, temp])
    sb.close_temp_document(sw, temp, "C:/s/P117.step", "C:/w/P117.SLDPRT")
    assert closed == ["C:/s/P117.step"]  # 同名：仍不按标题关


def test_retitled_but_not_closed_is_reported_with_the_new_title():
    target, temp = doc("P117", "C:/w/P117.SLDPRT"), RetitleDoc("P117.SLDPRT")
    docs_ = [target, temp]
    sw = SimpleNamespace(CloseDoc=lambda name: None, GetDocuments=lambda: list(docs_))  # 关闭没生效
    ok, note = sb.close_and_verify(
        sw, temp, lambda: sb.close_temp_document(sw, temp, "C:/s/P117.step", "C:/w/P117.SLDPRT"), lambda: True)
    assert ok is False and "没有关掉" in note and sb.TEMP_TITLE_PREFIX in note


def test_close_and_verify_reports_collateral_closes():
    target, temp, bystander = doc("P117", "C:/w/P117.SLDPRT"), doc("m"), doc("Other", "C:/o/Other.SLDPRT")
    docs_ = [target, temp, bystander]
    sw, _ = make_sw(docs_)

    def close_two():
        docs_.remove(temp)
        docs_.remove(bystander)

    ok, note = sb.close_and_verify(sw, temp, close_two, lambda: True)
    assert ok is False and "多关了别的文档" in note and "Other" in note


# ---- 跨进程锁、状态文件时效、遗留恢复失败 ------------------------------------

def _test_lock(path, timeout):
    # Windows 走命名 Mutex：用本测试专用的名字，别和 318 上正在跑的服务撞；其它平台走锁文件
    name = f"Local\\sw-mcp-test-{uuid.uuid4().hex}"
    return lambda: sb.ImportLock(name=name, path=path, timeout=timeout)


@contextlib.contextmanager
def _held_elsewhere(make_lock):
    """在另一个线程里持锁（模拟另一个进程）：Windows 的 Mutex 在同一线程里可重入，同线程测不出互斥。"""
    entered, release = threading.Event(), threading.Event()

    def hold():
        with make_lock():
            entered.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(10)
    try:
        yield
    finally:
        release.set()
        thread.join(10)


def test_import_lock_blocks_a_second_holder_and_releases(tmp_path):
    path = str(tmp_path / "lock")
    make = _test_lock(path, 0.2)
    with _held_elsewhere(make):
        with pytest.raises(sb.StepBodiesError, match="另一个导入正在进行"):
            with make():
                pass
    with make():  # 释放后可以再拿
        pass
    assert not os.path.exists(path)


@pytest.mark.skipif(os.name == "nt", reason="Windows 走命名 Mutex，前任异常退出由系统交还（WAIT_ABANDONED），没有锁文件")
def test_import_lock_clears_a_stale_lock_from_a_dead_process(tmp_path):
    path = tmp_path / "lock"
    path.write_text("999999999")  # 不存在的进程号
    with sb.ImportLock(path=str(path), timeout=0.2):
        assert path.read_text() == str(os.getpid())


def test_busy_lock_leaves_options_and_state_untouched(tmp_path):
    prefs = {691: True, 220: False, 579: 7}
    state = tmp_path / "state.json"
    make = _test_lock(str(tmp_path / "lock"), 0.1)
    ops = fake_option_ops(prefs, state, lock=make)
    loaded = []
    with _held_elsewhere(make):  # 另一个进程正在导入
        with pytest.raises(sb.StepBodiesError, match="另一个导入正在进行"):
            sb.load_step_with_options(None, "x.step", ops, False, {}, load=lambda sw, p: loaded.append(p))
    assert loaded == [] and prefs == {691: True, 220: False, 579: 7} and not state.exists()


def test_lock_is_held_across_the_whole_load(tmp_path):
    events = []

    class Recording:
        def __enter__(self):
            events.append("lock")

        def __exit__(self, *_):
            events.append("unlock")

    prefs = {691: True, 220: False, 579: 7}
    ops = fake_option_ops(prefs, tmp_path / "state.json", lock=Recording)
    sb.load_step_with_options(None, "x.step", ops, False, {}, load=lambda sw, p: events.append("load") or object())
    assert events == ["lock", "load", "unlock"]


def test_stale_state_file_does_not_block_and_lists_the_original_values(tmp_path):
    prefs = {691: False, 220: True, 579: 2}
    state = tmp_path / "state.json"
    ops = fake_option_ops(prefs, state)
    ops.now = lambda: 10 * 24 * 3600.0
    state.write_text(json.dumps({"written_at": 1.0, "saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False},
        {"label": "按零件导入多实体", "id": 220, "kind": "toggle", "original": False, "set": True}]}), encoding="utf-8")
    report = {}
    loaded = []
    sb.load_step_with_options(None, "x.step", ops, False, report, load=lambda sw, p: loaded.append(p) or object())
    assert loaded == ["x.step"]  # 不再拒绝执行
    leftover = report["leftover"]
    assert leftover["restored"] == [] and leftover["failed"] == []
    assert any("3D Interconnect：原值 True，导入时设 False，现在 False" in line for line in leftover["stale"])
    backup = leftover["stale_backup"]
    assert backup.startswith(str(state)) and Path(backup).exists() and not state.exists()  # 改名备份，不再拦下一次
    notes = sb.option_warnings(report)
    assert any("没有自动恢复" in n and backup in n and "原值 True" in n for n in notes)
    assert prefs == {691: False, 220: True, 579: 2}  # 旧记录的原值不被自动改回；本次导入把当时的值原样恢复


def test_stale_state_file_with_nothing_left_at_import_values_is_just_cleared(tmp_path):
    prefs = {691: True, 220: False, 579: 7}  # 用户已经改回去了，没有需要人判断的东西
    state = tmp_path / "state.json"
    ops = fake_option_ops(prefs, state)
    ops.now = lambda: 10 * 24 * 3600.0
    state.write_text(json.dumps({"written_at": 1.0, "saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False}]}), encoding="utf-8")
    assert sb.recover_leftover_options(None, ops) == {"restored": [], "failed": []}
    assert not state.exists() and list(tmp_path.glob("state.json.stale-*")) == []


def test_unreadable_state_file_is_shelved_and_does_not_block(tmp_path):
    state = tmp_path / "state.json"
    ops = fake_option_ops({691: True, 220: False, 579: 7}, state)
    state.write_text("not json", encoding="utf-8")
    report = sb.recover_leftover_options(None, ops)
    assert report["stale"] and Path(report["stale_backup"]).read_text(encoding="utf-8") == "not json"
    assert not state.exists()


@pytest.mark.parametrize("code,expected", [(0, None), (0x80, None), (0x102, "另一个导入正在进行"), (0xFFFFFFFF, "等待导入选项互斥锁出错")])
def test_wait_result_is_classified(code, expected):
    error = sb.ImportLock(path="x").wait_error(code)
    assert (error is None) if expected is None else (expected in str(error))
    if code == 0xFFFFFFFF:
        assert "另一个导入正在进行" not in str(error)  # WAIT_FAILED 不能报成“忙”


def test_failed_leftover_recovery_stops_the_import(tmp_path):
    prefs = {691: False, 220: True, 579: 2}
    state = tmp_path / "state.json"
    ops = fake_option_ops(prefs, state)
    state.write_text(json.dumps({"written_at": ops.now(), "saved": [
        {"label": "3D Interconnect", "id": 691, "kind": "toggle", "original": True, "set": False}]}), encoding="utf-8")
    ops.set_toggle = lambda sw, i, v: None  # 写不回去
    loaded, report = [], {}
    with pytest.raises(sb.StepBodiesError, match="没能恢复"):
        sb.load_step_with_options(None, "x.step", ops, False, report, load=lambda sw, p: loaded.append(p))
    assert loaded == [] and report["leftover"]["failed"] and state.exists()  # 没在错的“原值”上再改一轮，旧记录还在
    assert json.loads(state.read_text(encoding="utf-8"))["saved"][0]["original"] is True
