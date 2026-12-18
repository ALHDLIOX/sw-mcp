"""@brief 组件替换保留变换（issue #71）：假 COM 离线测试。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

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


def make_ops(rename=True):
    """假操作：替换把选中组件换成新路径、改名，。"""
    state = {"selected": [], "applied": []}
    rops = rep.ReplaceOps(select_components=lambda asm, comps: state.update(selected=list(comps)),
                          replace=lambda asm, path, cfg, all_: _do_replace(state, path, rename))
    ops = ComponentOps(
        is_fixed=lambda c: c.fixed,
        set_fixed=lambda asm, c, fixed: setattr(c, "fixed", fixed),
        make_transform=lambda sw, arr: Xform(arr),
        apply_transform=lambda c, t: (state["applied"].append(c.Name2), setattr(c, "Transform2", t)),
        rebuild=lambda asm: None,
    )
    return ops, rops, state


def _do_replace(state, path, rename):
    for c in state["selected"]:
        c.path = path
        if rename:
            stem, _, idx = c.Name2.rpartition("-")
            c.Name2 = f"{stem}_v3-{idx}"
        c.fixed = False
        # 模拟替换后变换有微小偏差（超过 1e-10、在配对容差内），由工具设回
        c.Transform2 = Xform(_tf(c.Transform2.ArrayData[9] + 1e-8))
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


def test_replace_one_at_a_time():
    first, second = Comp("P-1", SRC, 1), Comp("P-2", SRC, 2)
    asm = Asm([first, second])
    ops, rops, state = make_ops()
    calls = []

    def replace(path, config, all_instances, match_type, use_config):
        calls.append(all_instances)
        return _do_replace(state, path, True)

    asm.ReplaceComponents2 = replace
    rops.replace = rep.ReplaceOps().replace
    for comp, x in [(second, 2), (first, 1)]:
        r = rep.replace_components(None, asm, comp.Name2, NEW, ops=ops, rops=rops)
        assert r["status"] == "ok" and r["replaced_count"] == 1
        assert state["selected"] == [comp]
        assert comp.path == NEW and comp.fixed and comp.Transform2.ArrayData == _tf(x)
        assert first.path == (SRC if comp is second else NEW)
        assert first.Transform2.ArrayData == _tf(1) and second.Transform2.ArrayData == _tf(2)
    assert calls == [False, False]
    assert state["applied"] == ["P_v3-2", "P_v3-1"]


def test_self_replacement_rejected():
    asm = Asm([Comp("P-1", SRC, 1)])
    ops, rops, state = make_ops()
    r = rep.replace_components(None, asm, "P-1", SRC, ops=ops, rops=rops)
    assert r["error_code"] == "SAME_COMPONENT_PATH"
    assert state["selected"] == []


def test_nested_collateral_replacement():
    asm = Asm([Comp("SUB-1/K-1", SRC, 1), Comp("SUB-2/K-1", SRC, 2)])
    ops, rops, state = make_ops()
    rops.replace = lambda *args: _do_replace({"selected": asm.comps}, NEW, True)
    r = rep.replace_components(None, asm, "SUB-1/K-1", NEW, ops=ops, rops=rops)
    assert r["error_code"] == "REPLACEMENT_COUNT_MISMATCH" and "子装配体" in r["message"]
    assert r["manual_review_required"] and not state["applied"]


def test_com_exception_is_short_structured_error():
    asm = Asm([Comp("X-1", SRC, 1)])
    ops, rops, _ = make_ops()
    rops.replace = lambda *a: (_ for _ in ()).throw(RuntimeError("Traceback...\n" + "x" * 5000))
    r = rep.replace_components(None, asm, "X-1", NEW, ops=ops, rops=rops)
    assert r["status"] == "error" and r["error_code"] == "REPLACE_FAILED" and len(r["message"]) < 300
    assert "\n" not in r["message"].split("：", 1)[0]


@pytest.mark.parametrize("path", [OTHER, NEW, SRC])
def test_unrelated_component_change_detected(path):
    other = Comp("Y-1", path, 1)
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


def test_reordered_components_after_replace_still_paired_by_transform():
    """替换后 GetComponents 顺序打乱，新旧仍按变换对应。"""
    comps = [Comp(f"P-{i}", SRC, i * 10) for i in range(1, 4)]
    asm = Asm(comps)
    ops, rops, _ = make_ops()
    orig = rops.replace
    def replace(*a):
        # 模拟 SW 替换后保留变换，但列表顺序反转
        old = {c.Name2: c.Transform2.ArrayData[9] for c in comps}
        res = orig(*a)
        for c in comps:
            c.Transform2 = Xform(_tf(old[c.Name2.replace("_v3", "")]))
        asm.comps.reverse()
        return res
    rops.replace = replace
    r = rep.replace_components(None, asm, "P-1", NEW, all_instances=True, ops=ops, rops=rops)
    assert r["status"] == "ok"
    assert r["replaced"] == [
        {"old_name": "P-1", "new_name": "P_v3-1"},
        {"old_name": "P-2", "new_name": "P_v3-2"},
        {"old_name": "P-3", "new_name": "P_v3-3"},
    ]


def test_pair_by_transform_rejects_far_pairs_and_modified_flag():
    with pytest.raises(rep.ReplaceError) as e:
        rep.pair_by_transform([_tf(1)], [_tf(2)])
    assert e.value.code == "PAIRING_FAILED"
    # 替换后变换整体丢失（都在原点）：报 PAIRING_FAILED 且标 modified
    asm = Asm([Comp("P-1", SRC, 5), Comp("P-2", SRC, 6)])
    ops, rops, _ = make_ops()
    orig = rops.replace
    rops.replace = lambda *a: (orig(*a), [setattr(c, "Transform2", Xform(_tf(999))) for c in asm.comps])[0]
    r = rep.replace_components(None, asm, "P-1", NEW, all_instances=True, ops=ops, rops=rops)
    assert r["error_code"] == "PAIRING_FAILED" and r["modified"] is True


def test_nested_component_name_supported():
    class NestedAsm(Asm):
        def GetComponents(self, top_only):
            return list(self.comps) if not top_only else [c for c in self.comps if "/" not in c.Name2]
    asm = NestedAsm([Comp("SUB-1", OTHER, 1), Comp("SUB-1/K-1", SRC, 5)])
    ops, rops, _ = make_ops()
    r = rep.replace_components(None, asm, "SUB-1/K-1", NEW, ops=ops, rops=rops)
    assert r["status"] == "ok" and r["replaced"][0]["old_name"] == "SUB-1/K-1"


def test_rewrapped_renamed_coincident_replacements_stop_before_writes():
    asm = Asm([Comp("P-1", SRC, 5), Comp("Q-1", NEW, 5)])
    ops, rops, state = make_ops()

    def replace(asm, path, cfg, all_instances):
        asm.comps = [Comp("Q-2", path, 5, fixed=False), Comp("Q-3", path, 5, fixed=False)]
        return True

    rops.replace = replace
    ops.set_fixed = lambda *args: pytest.fail("配对不明确时不应修改固定状态")
    r = rep.replace_components(None, asm, "P-1", NEW, ops=ops, rops=rops)
    assert r["error_code"] == "AMBIGUOUS_REPLACEMENT_MATCH"
    assert r["component"] == "Q-1"
    assert r["modified"] and r["manual_review_required"]
    assert not state["applied"]


@pytest.mark.parametrize("name", ["SUB-1/K-1", "K-1"])
def test_replace_rejected_guidance_only_for_nested_components(name):
    asm = Asm([Comp(name, SRC, 5)])
    ops, rops, _ = make_ops()
    rops.replace = lambda *args: False
    r = rep.replace_components(None, asm, name, NEW, ops=ops, rops=rops)
    assert r["error_code"] == "REPLACE_REJECTED"
    assert r["modified"] and r["manual_review_required"]
    if "/" in name:
        assert "仅支持顶层组件" in r["message"]
        assert "先打开所属子装配体" in r["message"]
        assert "修改共享子装配体可能影响其他实例" in r["message"]
    else:
        assert r["message"] == "ReplaceComponents2 返回失败"
