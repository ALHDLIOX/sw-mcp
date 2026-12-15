"""@brief 组件替换保留变换（issue #71）：假 COM 离线测试。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import sw_component_replace as rep  # noqa: E402
from scripts.sw_component_state import ComponentOps  # noqa: E402


def _tf(x):
    return [1, 0, 0, 0, 1, 0, 0, 0, 1, x, 0, 0, 1, 0, 0, 0]


class Xform:
    def __init__(self, data):
        self.ArrayData = list(data)


class Comp:
    def __init__(self, name, path, x, fixed=True):
        self.Name2, self.path, self.fixed = name, path, fixed
        self.Transform2 = Xform(_tf(x))

    def GetPathName(self):
        return self.path

    def GetSuppression(self):
        return 2


class Asm:
    def __init__(self, comps):
        self.comps = comps

    def GetType(self):
        return 2

    def GetComponents(self, top_only):
        return list(self.comps)

    def ClearSelection2(self, _):
        pass


def make_ops(drift=None, rename=True):
    """假操作：替换把选中组件换成新路径、改名，变换按 drift 偏移（模拟 SW 丢失变换）。"""
    drift = drift or {}
    state = {"selected": [], "applied": []}
    rops = rep.ReplaceOps(select_components=lambda asm, comps: state.update(selected=list(comps)),
                          replace=lambda asm, path, cfg, all_: _do_replace(state, path, drift, rename))
    ops = ComponentOps(
        is_fixed=lambda c: c.fixed,
        set_fixed=lambda asm, c, fixed: setattr(c, "fixed", fixed),
        make_transform=lambda sw, arr: Xform(arr),
        apply_transform=lambda c, t: (state["applied"].append(c.Name2), setattr(c, "Transform2", t)),
        rebuild=lambda asm: None,
    )
    return ops, rops, state


def _do_replace(state, path, drift, rename):
    for c in state["selected"]:
        c.path = path
        if rename:
            stem, _, idx = c.Name2.rpartition("-")
            c.Name2 = f"{stem}_v3-{idx}"
        c.fixed = False
        c.Transform2 = Xform(_tf(drift.get(c.Name2, 0)) if c.Name2 in drift else _tf(999))
    return True


NEW = os.path.abspath("new_v3.sldprt")
SRC = os.path.abspath("src.sldprt")
OTHER = os.path.abspath("other.sldprt")


def test_single_instance_rename_passes_with_mapping():
    a, o = Comp("X-1", SRC, 5), Comp("Y-1", OTHER, 9)
    asm = Asm([o, a])
    ops, rops, _ = make_ops()
    r = rep.replace_components(None, asm, "X-1", NEW, ops=ops, rops=rops)
    assert r["status"] == "ok" and r["transform_preserved"] is True
    assert r["replaced"] == [{"old_name": "X-1", "new_name": "X_v3-1"}]
    cur = next(c for c in r["components"] if c["path"] == NEW)
    assert cur["fixed_component"] is True and cur["transform"] == _tf(5)


def test_four_instances_all_replaced_transforms_kept():
    comps = [Comp(f"P-{i}", SRC, i * 10) for i in range(1, 5)] + [Comp("Y-1", OTHER, 1)]
    asm = Asm(comps)
    ops, rops, state = make_ops()
    r = rep.replace_components(None, asm, "P-1", NEW, all_instances=True, ops=ops, rops=rops)
    assert r["status"] == "ok" and r["replaced_count"] == 4
    assert [m["new_name"] for m in r["replaced"]] == [f"P_v3-{i}" for i in range(1, 5)]
    news = [c for c in r["components"] if c["path"] == NEW]
    assert [c["transform"][9] for c in news] == [10, 20, 30, 40]
    assert all(c["fixed_component"] for c in news)


def test_multiple_instances_rejected_without_flag():
    asm = Asm([Comp("P-1", SRC, 1), Comp("P-2", SRC, 2)])
    ops, rops, state = make_ops()
    r = rep.replace_components(None, asm, "P-1", NEW, ops=ops, rops=rops)
    assert r["status"] == "error" and r["error_code"] == "MULTIPLE_INSTANCES"
    assert "2 个实例" in r["message"] and "all_instances" in r["message"]
    assert state["selected"] == []


def test_com_exception_is_short_structured_error():
    asm = Asm([Comp("X-1", SRC, 1)])
    ops, rops, _ = make_ops()
    rops.replace = lambda *a: (_ for _ in ()).throw(RuntimeError("Traceback...\n" + "x" * 5000))
    r = rep.replace_components(None, asm, "X-1", NEW, ops=ops, rops=rops)
    assert r["status"] == "error" and r["error_code"] == "REPLACE_FAILED" and len(r["message"]) < 300
    assert "\n" not in r["message"].split("：", 1)[0]


def test_unrelated_component_change_detected():
    other = Comp("Y-1", OTHER, 1)
    asm = Asm([Comp("X-1", SRC, 1), other])
    ops, rops, _ = make_ops()
    orig = rops.replace
    rops.replace = lambda *a: (orig(*a), setattr(other, "Transform2", Xform(_tf(77))))[0]
    r = rep.replace_components(None, asm, "X-1", NEW, ops=ops, rops=rops)
    assert r["error_code"] == "UNRELATED_COMPONENT_CHANGED"


def test_unfixed_and_missing_rejected():
    asm = Asm([Comp("X-1", SRC, 1, fixed=False)])
    ops, rops, _ = make_ops()
    assert rep.replace_components(None, asm, "X-1", NEW, ops=ops, rops=rops)["error_code"] == "NOT_FIXED"
    assert rep.replace_components(None, asm, "Z-9", NEW, ops=ops, rops=rops)["error_code"] == "COMPONENT_NOT_FOUND"
