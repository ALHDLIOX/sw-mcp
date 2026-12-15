"""review_active 超时、降级、取消（issue #4）的离线测试：假 COM、假时钟，不连 SolidWorks。"""
from __future__ import annotations

import importlib
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_review_budget as budget_mod  # noqa: E402
from scripts.sw_review_budget import ReviewBudget, plan_degradation  # noqa: E402
import server  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def review(monkeypatch):
    """导入 sw_review，COM 依赖换成占位（Mac 上没有 pywin32）；用完清掉，不污染别的用例。"""
    stub = types.ModuleType("scripts.sw_preflight")
    stub.import_com_dependencies = lambda: (object(), object(), object())
    stub.ensure_solidworks_installed = lambda: None
    saved = {n: sys.modules.get(n) for n in ("scripts.sw_preflight", "scripts.sw_connect", "scripts.sw_review")}
    for name in ("scripts.sw_connect", "scripts.sw_review"):
        sys.modules.pop(name, None)
    sys.modules["scripts.sw_preflight"] = stub
    module = importlib.import_module("scripts.sw_review")
    yield module
    for name, old in saved.items():
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


class FakeModel:
    """假零件：GetBodies2 返回 body_count 个实体；其余 COM 成员都是空操作。"""

    def __init__(self, body_count=1):
        self.body_count = body_count

    def GetType(self):
        return 1

    def GetBodies2(self, body_type, visible_only):
        return [object()] * self.body_count

    def ForceRebuild3(self, top_only):
        return True


@pytest.fixture
def slow(review, monkeypatch, tmp_path):
    """每一步（预览、摘要、几何）耗 100 秒假时间，并记录调用。"""
    clock = Clock()
    calls = []

    def save_preview(model, path, view="isometric", width=1600, height=1000, zoom_fn=None):
        calls.append(("preview", view, width, height))
        clock.now += 100
        Path(path).write_bytes(b"BM")
        return str(path)

    def summary(model):
        calls.append(("summary",))
        clock.now += 100
        return {"type": 1, "feature_count": 0, "faulty_features": [], "warning_features": [],
                "unknown_feature_health": []}

    def geometry(model):
        calls.append(("geometry",))
        clock.now += 100
        return {"envelope_mm": {"length": 1, "width": 1, "height": 1}}

    monkeypatch.setattr(review, "save_preview", save_preview)
    monkeypatch.setattr(review, "zoom_to_fit", lambda model: None)
    monkeypatch.setattr(review, "collect_model_summary", summary)
    monkeypatch.setattr(review, "collect_geometry_measurements", geometry)
    monkeypatch.setattr(review, "inspect_bmp_preview",
                        lambda path: {"path": str(path), "exists": True, "size_bytes": 20000,
                                      "likely_blank": False, "width": 1600, "height": 1000})
    monkeypatch.setitem(sys.modules, "scripts.sw_sketch_quality",
                        types.SimpleNamespace(inspect_model_sketches=lambda model: {"status": "pass"}))
    return types.SimpleNamespace(clock=clock, calls=calls, out=tmp_path)


def test_timeout_returns_partial_and_restores(review, slow):
    restored = []
    budget = ReviewBudget(timeout_s=250, clock=slow.clock)
    report, _path = review.run_review(FakeModel(), slow.out, budget=budget,
                                      restore=lambda: restored.append(True))
    assert report["partial"] is True
    assert report["stop_reason"] == "timeout"
    # 第三张图开始时才 200 秒，做完到 300 秒；第四张开始前超时
    assert [c[1] for c in slow.calls] == ["isometric", "front", "top"]
    assert report["skipped_steps"] == ["preview:right", "summary", "geometry", "type_specific"]
    assert restored == [True]
    assert report["evaluation"]["status"] != "fail"
    assert any(i["code"] == "review_partial" for i in report["evaluation"]["issues"])


def test_restore_runs_even_when_step_raises(review, slow, monkeypatch):
    def boom(model):
        raise RuntimeError("COM 挂了")

    monkeypatch.setattr(review, "collect_model_summary", boom)
    restored = []
    with pytest.raises(RuntimeError):
        review.build_review_report(FakeModel(), slow.out, restore=lambda: restored.append(True))
    assert restored == [True]


def test_large_part_degrades(review, slow):
    model = FakeModel(body_count=budget_mod.LARGE_BODY_THRESHOLD + 1)
    report, _ = review.run_review(model, slow.out)
    assert [c[1] for c in slow.calls if c[0] == "preview"] == ["isometric"]
    assert slow.calls[0][2:] == budget_mod.DEGRADED_PREVIEW_SIZE
    degraded = report["degraded"]
    assert degraded["entity_count"] == budget_mod.LARGE_BODY_THRESHOLD + 1
    assert degraded["views_dropped"] == ["front", "top", "right"]
    assert "partial" not in report
    assert all(i["code"] != "too_few_previews" for i in report["evaluation"]["issues"])


def test_normal_usage_unchanged(review, slow):
    report, _ = review.run_review(FakeModel(), slow.out)
    assert "partial" not in report and "degraded" not in report
    assert len([c for c in slow.calls if c[0] == "preview"]) == 4
    assert slow.calls[0][2:] == (1600, 1000)
    assert report["checks"]["feature_summary_available"] is True


def test_cancel_stops_following_steps_and_logs(review, slow):
    cancelled = threading.Event()
    logs = []
    original = review.save_preview

    def cancel_after_first(model, path, view="isometric", width=1600, height=1000, zoom_fn=None):
        result = original(model, path, view, width, height, zoom_fn)
        cancelled.set()
        return result

    review.save_preview = cancel_after_first
    try:
        budget = ReviewBudget(timeout_s=None, cancelled=cancelled.is_set, log=logs.append)
        report, _ = review.run_review(FakeModel(), slow.out, budget=budget)
    finally:
        review.save_preview = original
    assert report["stop_reason"] == "cancelled"
    assert len(slow.calls) == 1
    assert len(logs) == 1


def test_progress_reported_per_step(review, slow):
    seen = []
    budget = ReviewBudget(progress=lambda done, total, step: seen.append((done, total, step)))
    review.run_review(FakeModel(), slow.out, budget=budget)
    assert [s[0] for s in seen] == list(range(1, 9))
    assert seen[0][2] == "rebuild" and seen[-1][2] == "type_specific"
    assert all(s[1] == 8 for s in seen)


def test_budget_failing_progress_callback_is_ignored():
    def bad(*args):
        raise RuntimeError("x")

    budget = ReviewBudget(progress=bad)
    budget.plan(["a"])
    budget.done("a")
    assert budget.completed == ["a"]


def test_plan_degradation_thresholds():
    views = ("isometric", "front")
    assert plan_degradation(None, None, views)[2] is None
    assert plan_degradation(budget_mod.LARGE_BODY_THRESHOLD, "bodies", views)[2] is None
    assert plan_degradation(budget_mod.LARGE_COMPONENT_THRESHOLD, "components", views)[2] is None
    assert plan_degradation(budget_mod.LARGE_COMPONENT_THRESHOLD + 1, "components", views)[2] is not None
    # 视图里没有等轴测时保留第一个
    assert plan_degradation(10_000, "bodies", ("front", "top"))[0] == ("front",)


def test_server_tool_wires_budget_cancel_and_default(review, slow, monkeypatch):
    monkeypatch.setattr(server, "_automation_loaded", True)
    monkeypatch.setattr(server, "_coinitialize", lambda: None)
    monkeypatch.setattr(server, "missing_com_dependencies", lambda: [], raising=False)
    model = FakeModel()
    monkeypatch.setattr(server, "_active_model_required", lambda: (None, model), raising=False)
    monkeypatch.setattr(server, "_model_summary", lambda m: {"title": "x"}, raising=False)
    monkeypatch.setattr(server, "run_review", review.run_review, raising=False)

    params = server.SolidWorksReviewInput(output_dir=str(slow.out))
    assert params.timeout_s == 240

    cancelled = threading.Event()
    server._tool_context.cancelled = cancelled
    original = review.save_preview

    def cancel_after_first(model, path, view="isometric", width=1600, height=1000, zoom_fn=None):
        result = original(model, path, view, width, height, zoom_fn)
        cancelled.set()  # 模拟客户端在第一张图之后断开
        return result

    monkeypatch.setattr(review, "save_preview", cancel_after_first)
    try:
        payload = json.loads(server.solidworks_review_active(params))
    finally:
        server._tool_context.cancelled = None
    assert payload["partial"] is True and payload["stop_reason"] == "cancelled"
    assert "preview:front" in payload["skipped_steps"]


def test_report_progress_from_pool_thread(monkeypatch):
    """线程池里的同步工具经事件循环线程发 progress；没有 loop（直接调用）时静默跳过。"""
    import asyncio

    got = []

    class Ctx:
        async def report_progress(self, done, total, message):
            got.append((done, total, message))

    monkeypatch.setattr(server.mcp, "get_context", lambda: Ctx())
    server._report_progress(1, 2, "no loop")  # 无 loop：不抛错、不发
    assert got == []

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        server._tool_context.loop = loop
        server._report_progress(1, 2, "rebuild")
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(5)
    finally:
        server._tool_context.loop = None
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
    assert got == [(1, 2, "rebuild")]


class FakeGuard:
    """替身 ReviewStateGuard：只记录 snapshot / restore 是否被调用。"""

    instances = []

    def __init__(self, sw, model, ops):
        self.calls = []
        FakeGuard.instances.append(self)

    def snapshot(self):
        self.calls.append("snapshot")

    def restore(self):
        self.calls.append("restore")
        return {"failures": [], "view": "restored"}


@pytest.fixture
def guarded(review, slow, monkeypatch):
    from scripts import sw_review_views

    FakeGuard.instances = []
    monkeypatch.setattr(sw_review_views, "ReviewStateGuard", FakeGuard)
    monkeypatch.setattr(sw_review_views, "validate_views", lambda model, views: None)

    def run(model, **kwargs):
        return sw_review_views.run_review_with_state_guard(
            None, model, slow.out, "g", run_review=review.run_review, **kwargs)

    return run


def test_state_guard_path_honours_timeout_and_restores(guarded, slow):
    budget = ReviewBudget(timeout_s=150, clock=slow.clock)
    out = guarded(FakeModel(), budget=budget)
    assert out["report"]["partial"] is True and out["report"]["stop_reason"] == "timeout"
    assert [c[1] for c in slow.calls] == ["isometric", "front"]
    assert FakeGuard.instances[0].calls == ["snapshot", "restore"]


def test_state_guard_path_degrades_large_part(guarded, slow):
    model = FakeModel(body_count=budget_mod.LARGE_BODY_THRESHOLD + 1)
    out = guarded(model, views=["front", "isometric"], image_width=1200, image_height=900,
                  budget=ReviewBudget(clock=slow.clock))
    assert [c[1:] for c in slow.calls if c[0] == "preview"] == [("isometric", 800, 500)]
    assert out["report"]["degraded"]["entity_count"] == budget_mod.LARGE_BODY_THRESHOLD + 1
    assert FakeGuard.instances[0].calls == ["snapshot", "restore"]


def test_state_guard_path_without_budget_unchanged(guarded, slow):
    out = guarded(FakeModel(), views=["front", "top"], image_width=900, image_height=700)
    assert [c[1:] for c in slow.calls] == [("front", 900, 700), ("top", 900, 700)] or \
        [c[1:] for c in slow.calls if c[0] == "preview"] == [("front", 900, 700), ("top", 900, 700)]
    assert "partial" not in out["report"] and "degraded" not in out["report"]


def test_state_guard_path_cancel_still_restores(guarded, slow):
    cancelled = threading.Event()
    cancelled.set()
    out = guarded(FakeModel(), budget=ReviewBudget(cancelled=cancelled.is_set))
    assert out["report"]["stop_reason"] == "cancelled" and slow.calls == []
    assert FakeGuard.instances[0].calls == ["snapshot", "restore"]


def test_timeout_counts_from_queue_time():
    """排队等锁的时间算进时限：started_at 早于现在时，剩余时间相应减少。"""
    clock = Clock()
    clock.now = 100.0
    budget = ReviewBudget(timeout_s=240, clock=clock, started_at=10.0)  # 已排队 90 秒
    clock.now = 249.0
    assert budget.should_run("a") is True
    clock.now = 250.0
    assert budget.should_run("b") is False and budget.stop_reason == "timeout"


def test_user_views_degraded_report_matches_exported(guarded, slow):
    """用户自己传 views 又降级：degraded 的 views / views_dropped 与实际导出一致，进度分母按用户视角算。"""
    model = FakeModel(body_count=budget_mod.LARGE_BODY_THRESHOLD + 1)
    seen = []
    budget = ReviewBudget(clock=slow.clock, progress=lambda d, t, s: seen.append((d, t)))
    out = guarded(model, views=["trimetric", "back"], budget=budget)
    exported = [c[1] for c in slow.calls if c[0] == "preview"]
    degraded = out["report"]["degraded"]
    assert exported == ["trimetric"]
    assert degraded["views"] == exported
    assert degraded["views_dropped"] == ["back"]
    assert all(done <= total for done, total in seen)


def test_user_size_smaller_than_degraded_is_reported_as_is(guarded, slow):
    model = FakeModel(body_count=budget_mod.LARGE_BODY_THRESHOLD + 1)
    out = guarded(model, views=["front"], image_width=600, image_height=400)
    assert out["report"]["degraded"]["preview_size"] == [600, 400]
    assert [c[2:] for c in slow.calls if c[0] == "preview"] == [(600, 400)]


def test_queued_past_budget_returns_not_run(review, slow, monkeypatch):
    monkeypatch.setattr(server, "_automation_loaded", True)
    monkeypatch.setattr(server, "_coinitialize", lambda: None)
    monkeypatch.setattr(server, "_active_model_required", lambda: (None, FakeModel()), raising=False)
    touched = []
    monkeypatch.setattr(server.sw_review_views, "run_review_with_state_guard",
                        lambda *a, **k: touched.append(1))
    params = server.SolidWorksReviewInput(output_dir=str(slow.out), timeout_s=5)
    server._tool_context.queued_at = server.time.monotonic() - 10  # 已排队 10 秒
    try:
        payload = json.loads(server.solidworks_review_active(params))
    finally:
        server._tool_context.queued_at = None
    assert payload["status"] == "not_run" and payload["reason"] == "queued_past_budget"
    assert "partial" not in payload and touched == []
