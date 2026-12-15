"""组件状态工具（issue #7）的离线测试：假 COM 对象，不连 SolidWorks。"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "mcp-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from scripts import sw_component_state as cs  # noqa: E402
import policy  # noqa: E402

IDENTITY = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]


class FakeTransform:
    def __init__(self, data):
        self.ArrayData = list(data)


class FakeComponent:
    def __init__(self, name, xyz_mm=(0.0, 0.0, 0.0), fixed=False, suppressed=False, hidden=False):
        self.Name2 = name
        self.GetPathName = f"C:/{name}.SLDPRT"
        self.ReferencedConfiguration = "默认"
        self.IsSuppressed = suppressed
        self.Visible = 0 if hidden else 1
        self.fixed = fixed
        self._data = IDENTITY + [v / 1000.0 for v in xyz_mm] + [1.0]
        self.Transform2 = FakeTransform(self._data)


class FakeAsm:
    def __init__(self, comps, doc_type=2):
        self.comps = comps
        self.doc_type = doc_type

    def GetType(self):
        return self.doc_type

    def GetComponents(self, top_only):
        return self.comps


def make_ops(drift=None, fail_apply_for=None, log=None):
    """假的 COM 调用；drift 让回读偏离设定值，模拟 SolidWorks 没吃下变换。"""
    log = log if log is not None else []
    state = {"calls": 0}

    def set_fixed(asm, comp, fixed):
        log.append(("fixed", fixed))
        comp.fixed = fixed

    def apply_transform(comp, transform):
        state["calls"] += 1
        data = list(transform.ArrayData)
        # 只对第一次（新值）加偏差，恢复原值时如实写入
        if drift and state["calls"] == 1:
            data = [v + drift for v in data]
        comp.Transform2 = FakeTransform(data)
        log.append(("apply", transform.ArrayData[9:12]))

    ops = cs.ComponentOps(
        is_fixed=lambda comp: comp.fixed,
        set_fixed=set_fixed,
        make_transform=lambda sw, arr: FakeTransform(arr),
        apply_transform=apply_transform,
        set_hidden=lambda asm, comp, hidden: setattr(comp, "Visible", 0 if hidden else 1),
        set_suppressed=lambda comp, sup: setattr(comp, "IsSuppressed", sup),
        rebuild=lambda asm: log.append(("rebuild",)),
        delete_component=lambda asm, comp: (log.append(("delete",)), asm.comps.remove(comp)),
    )
    return ops, log


def test_list_filter_and_limit():
    comps = [FakeComponent(f"Bolt-{i}<1>", xyz_mm=(i, 0, 0)) for i in range(5)] + [FakeComponent("Plate<1>")]
    asm = FakeAsm(comps)
    ops, _ = make_ops()
    out = cs.list_components(asm, ops, name_filter="bolt", limit=3)
    assert out["total"] == 5 and out["returned"] == 3 and out["truncated"] is True
    first = out["components"][1]
    assert first["xyz_mm"] == pytest.approx([1.0, 0.0, 0.0])
    assert first["rot3x3"] == IDENTITY
    assert first["config"] == "默认" and first["hidden"] is False and first["fixed"] is False
    assert cs.list_components(asm, ops, name_filter="plate")["truncated"] is False


def test_exact_match_errors_list_candidates():
    asm = FakeAsm([FakeComponent("Bolt-1<1>"), FakeComponent("Bolt-1<2>")])
    ops, _ = make_ops()
    with pytest.raises(RuntimeError, match="Bolt-1<1>"):
        cs.set_component_state(None, asm, ops, "Bolt-1", hidden=True)
    dup = FakeAsm([FakeComponent("A<1>"), FakeComponent("A<1>")])
    with pytest.raises(RuntimeError, match="2 个"):
        cs.set_component_state(None, dup, ops, "A<1>", hidden=True)


def test_requires_a_change_and_assembly_type():
    ops, _ = make_ops()
    with pytest.raises(ValueError):
        cs.set_component_state(None, FakeAsm([FakeComponent("A<1>")]), ops, "A<1>")

    class Sw:
        def GetOpenDocumentByName(self, path):
            return FakeAsm([], doc_type=1) if path.endswith("part.SLDPRT") else None

    with pytest.raises(RuntimeError, match="不是装配体"):
        cs.resolve_assembly(Sw(), None, "part.SLDPRT")
    with pytest.raises(RuntimeError, match="未打开"):
        cs.resolve_assembly(Sw(), None, "other.SLDASM")


def test_hidden_and_suppressed_report_before_after():
    comp = FakeComponent("A<1>")
    ops, _ = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", hidden=True, suppressed=True)
    assert out["before"]["hidden"] is False and out["after"]["hidden"] is True
    assert out["before"]["suppressed"] is False and out["after"]["suppressed"] is True


def test_transform_unfixes_then_restores_fixed():
    comp = FakeComponent("A<1>", xyz_mm=(1, 2, 3), fixed=True)
    ops, log = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[10, 20, 30])
    assert [e for e in log if e[0] == "fixed"] == [("fixed", False), ("fixed", True)]
    assert log.index(("fixed", False)) < [e[0] for e in log].index("apply")
    assert comp.fixed is True
    assert out["before"]["xyz_mm"] == pytest.approx([1, 2, 3])
    assert out["after"]["xyz_mm"] == pytest.approx([10, 20, 30])
    assert out["after"]["fixed"] is True


def test_transform_on_floating_component_leaves_it_floating():
    comp = FakeComponent("A<1>")
    ops, log = make_ops()
    cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[5, 0, 0],
                           rot3x3=[[0, -1, 0], [1, 0, 0], [0, 0, 1]])
    assert not [e for e in log if e[0] == "fixed"]
    assert comp.Transform2.ArrayData[:9] == [0, -1, 0, 1, 0, 0, 0, 0, 1]


def test_readback_mismatch_restores_original_and_fixed():
    comp = FakeComponent("A<1>", xyz_mm=(1, 2, 3), fixed=True)
    ops, _ = make_ops(drift=1e-4)  # 平移偏 0.1 mm，超过 1e-3 mm 容差
    with pytest.raises(RuntimeError, match="回读不符"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[10, 20, 30])
    assert comp.Transform2.ArrayData[9:12] == pytest.approx([0.001, 0.002, 0.003])
    assert comp.fixed is True


def test_rotation_readback_is_strict():
    comp = FakeComponent("A<1>")
    ops, _ = make_ops(drift=1e-5)  # 旋转偏 1e-5 > 1e-6
    with pytest.raises(RuntimeError, match="旋转回读不符"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[0, 0, 0])


def test_transform_on_suppressed_component_is_rejected():
    comp = FakeComponent("A<1>", suppressed=True)
    ops, _ = make_ops()
    with pytest.raises(RuntimeError, match="压缩"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[0, 0, 0])


def test_tools_registered_and_classified():
    import server

    names = set(server.mcp._tool_manager._tools)
    assert {"solidworks_list_components", "solidworks_set_component_state"} <= names
    assert policy.classify("solidworks_list_components")[0] is policy.Effect.READ
    assert policy.classify("solidworks_set_component_state")[0] is policy.Effect.WRITE
    with pytest.raises(ValueError):
        server.SolidWorksSetComponentStateInput(component="A<1>")
    with pytest.raises(ValueError):
        server.SolidWorksSetComponentStateInput(component="A<1>", rot3x3=[1, 0, 0, 0, 1, 0, 0, 0, 1])


def test_transform_failure_rolls_back_hidden_and_suppressed():
    comp = FakeComponent("A<1>", suppressed=True)
    ops, _ = make_ops(drift=1e-4)
    with pytest.raises(RuntimeError, match="回读不符.*已回滚"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", hidden=True, suppressed=False,
                               xyz_mm=[10, 0, 0])
    assert comp.Visible == 1 and comp.IsSuppressed is True


def test_hidden_and_suppressed_are_read_back():
    comp = FakeComponent("A<1>")
    ops, _ = make_ops()
    ops.set_hidden = lambda asm, c, h: None  # 调用没生效
    with pytest.raises(RuntimeError, match="隐藏状态回读不符"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", hidden=True)
    comp2 = FakeComponent("B<1>")
    ops.set_suppressed = lambda c, s: None
    with pytest.raises(RuntimeError, match="压缩状态回读不符"):
        cs.set_component_state(None, FakeAsm([comp2]), ops, "B<1>", suppressed=True)


def test_fixed_restore_failure_after_successful_transform():
    comp = FakeComponent("A<1>", fixed=True)
    ops, _ = make_ops()
    plain = ops.set_fixed

    def set_fixed(asm, c, fixed):
        if fixed:
            raise RuntimeError("boom")
        plain(asm, c, fixed)

    ops.set_fixed = set_fixed
    with pytest.raises(RuntimeError, match="变换已生效，但未能恢复 Fixed"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[7, 0, 0])
    assert comp.Transform2.ArrayData[9] == pytest.approx(0.007)


def test_restore_original_failure_is_reported_with_fixed_failure():
    comp = FakeComponent("A<1>", fixed=True)
    ops, _ = make_ops(drift=1e-4)
    first = ops.apply_transform
    calls = {"n": 0}

    def apply_transform(c, t):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("restore boom")
        first(c, t)

    ops.apply_transform = apply_transform
    ops.set_fixed = lambda asm, c, fixed: (_ for _ in ()).throw(RuntimeError("fix boom")) if fixed else None
    with pytest.raises(RuntimeError) as err:
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", xyz_mm=[10, 0, 0])
    text = str(err.value)
    assert "恢复原变换失败: restore boom" in text and "恢复 Fixed 失败，组件当前浮动: fix boom" in text


def test_component_state_target_rejects_other_assembly_when_bound(monkeypatch):
    import server

    active = FakeAsm([])
    active.GetPathName = "C:/work/a.SLDASM"
    monkeypatch.setattr(server, "has_bound_document", lambda: True)
    monkeypatch.setattr(server, "_active_model_required", lambda: (object(), active))
    monkeypatch.setattr(server, "get_com_member", lambda obj, name: getattr(obj, name), raising=False)
    bad = server.SolidWorksListComponentsInput(assembly_path="C:/work/b.SLDASM")
    with pytest.raises(RuntimeError, match="已绑定文档"):
        server._component_state_target(bad)
    good = server.SolidWorksListComponentsInput(assembly_path="C:/work/a.SLDASM")
    assert server._component_state_target(good)[1] is active


def test_rollback_is_read_back_and_reported():
    comp = FakeComponent("A<1>")
    ops, _ = make_ops(drift=1e-4)
    real = ops.set_hidden
    calls = {"n": 0}

    def set_hidden(asm, c, h):
        calls["n"] += 1
        if calls["n"] == 1:
            real(asm, c, h)  # 回滚那次不生效

    ops.set_hidden = set_hidden
    with pytest.raises(RuntimeError, match="hidden 回滚后回读仍不符"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", hidden=True, xyz_mm=[10, 0, 0])


def test_unknown_hidden_before_is_not_rolled_back():
    comp = FakeComponent("A<1>")
    del comp.Visible  # 改前读不到 Visible
    ops, _ = make_ops(drift=1e-4)
    seen = []
    ops.set_hidden = lambda asm, c, h: seen.append(h)
    with pytest.raises(RuntimeError):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", hidden=True, xyz_mm=[10, 0, 0])
    assert seen == [True]  # 只有正向那一次，没有回滚调用


# ---- issue #40：显隐不走选择；选择时不传 None ----------------------------------

class StrictAsm(FakeAsm):
    """记录选择调用；显隐不应触发任何选择。"""

    def __init__(self, comps):
        super().__init__(comps)
        self.calls = []

    def ClearSelection2(self, _all):
        self.calls.append("ClearSelection2")


def test_default_set_hidden_writes_visible_without_selection():
    comp = FakeComponent("A<1>")
    asm = StrictAsm([comp])
    ops = cs.ComponentOps()
    ops.set_hidden(asm, comp, True)
    assert comp.Visible == cs.SW_COMPONENT_HIDDEN and asm.calls == []
    ops.set_hidden(asm, comp, False)
    assert comp.Visible == cs.SW_COMPONENT_VISIBLE and asm.calls == []


def test_default_make_transform_uses_sw_assembly_create_math_transform(monkeypatch):
    # 真机 12-12：原默认实现直接调 CreateTransform，dynamic.Dispatch 下报 server threw an exception
    import types
    calls = []
    fake = types.ModuleType("scripts.sw_assembly")
    fake.create_math_transform = lambda sw, values: calls.append((sw, values)) or "T"
    monkeypatch.setitem(sys.modules, "scripts.sw_assembly", fake)
    arr = list(range(16))
    assert cs.ComponentOps().make_transform("SW", arr) == "T"
    assert calls == [("SW", arr)]


def test_set_state_hidden_with_default_ops_round_trip():
    comp = FakeComponent("A<1>", fixed=True)
    comp.IsFixed = True
    asm = StrictAsm([comp])
    out = cs.set_component_state(None, asm, cs.ComponentOps(), "A<1>", hidden=True)
    assert out["before"]["hidden"] is False and out["after"]["hidden"] is True
    out = cs.set_component_state(None, asm, cs.ComponentOps(), "A<1>", hidden=False)
    assert out["after"]["hidden"] is False and asm.calls == []


class SelectableComponent(FakeComponent):
    """真机上 Select4 的 SelectData 传 None 报 Type mismatch，这里照样拒绝 None。"""

    def __init__(self, name, ok=True):
        super().__init__(name)
        self.ok = ok
        self.data = []

    def Select4(self, append, data, callout):
        if data is None:
            raise Exception("(-2147352571, 'Type mismatch.', None, 2)")
        self.data.append(data)
        return self.ok


class SelectExt:
    def __init__(self):
        self.args = []

    def SelectByID2(self, *args):
        if args[7] is None:
            raise Exception("(-2147352571, 'Type mismatch.', None, 8)")
        self.args.append(args)
        return True


def test_select_component_passes_empty_dispatch(monkeypatch):
    from tests.fakes import FakeVariant
    monkeypatch.setattr(cs, "_empty_dispatch", lambda: FakeVariant("VT_DISPATCH", None))
    comp = SelectableComponent("A<1>")
    asm = StrictAsm([comp])
    cs._select_component(asm, comp)
    assert isinstance(comp.data[0], FakeVariant)
    # Select4 返回 False 时退到 SelectByID2，Callout 同样不能是 None
    comp2 = SelectableComponent("B<1>", ok=False)
    asm.Extension = SelectExt()
    cs._select_component(asm, comp2)
    assert asm.Extension.args[0][0] == "B<1>" and isinstance(asm.Extension.args[0][7], FakeVariant)


# ---- issue #42：固定 / 浮动返回回读的改前改后 ------------------------------------

def test_set_fixed_with_readback_reports_before_after():
    comp = FakeComponent("A<1>")
    comp.IsFixed = False

    def apply(asm, c, fixed):
        c.IsFixed = fixed
        return True

    out = cs.set_fixed_with_readback(None, comp, True, apply)
    assert out == {"status": "ok", "fixed": True, "before": {"fixed": False}, "after": {"fixed": True}}
    out = cs.set_fixed_with_readback(None, comp, False, apply)
    assert out["before"]["fixed"] is True and out["after"]["fixed"] is False and out["status"] == "ok"


def test_set_fixed_with_readback_mismatch_is_failed():
    comp = FakeComponent("A<1>")
    comp.IsFixed = False
    out = cs.set_fixed_with_readback(None, comp, True, lambda a, c, f: True)  # 调用“成功”但没生效
    assert out["status"] == "failed" and out["after"]["fixed"] is False


def test_set_fixed_with_readback_unreadable_falls_back_to_apply_result():
    comp = FakeComponent("A<1>")  # 没有 IsFixed
    out = cs.set_fixed_with_readback(None, comp, True, lambda a, c, f: False)
    assert out["status"] == "failed" and out["before"]["fixed"] is None and out["after"]["fixed"] is None
    assert cs.set_fixed_with_readback(None, comp, True, lambda a, c, f: True)["status"] == "ok"


def test_server_set_component_fixed_payload_keys(monkeypatch):
    """服务端 solidworks_set_component_fixed 的返回同时有 status/fixed/before/after/component/document（#42）。"""
    import json
    import server

    comp = FakeComponent("A<1>")
    comp.IsFixed = False
    asm = FakeAsm([comp])

    def fake_set_fixed(a, c, fixed=True):
        c.IsFixed = fixed
        return True

    class NoArtifacts:
        def publish(self, payload):
            return None

    monkeypatch.setattr(server, "_load_automation_modules", lambda: None)
    monkeypatch.setattr(server, "_coinitialize", lambda: None)
    monkeypatch.setattr(server, "_artifact_access", lambda: NoArtifacts())
    monkeypatch.setattr(server, "_active_assembly_required", lambda: (object(), asm))
    monkeypatch.setattr(server, "find_component_by_name", lambda a, kw: comp, raising=False)
    monkeypatch.setattr(server, "_set_component_fixed", fake_set_fixed)
    monkeypatch.setattr(server, "_component_summary", lambda c: {"name": c.Name2})
    monkeypatch.setattr(server, "_model_summary", lambda m: {"type": m.GetType()})

    out = json.loads(server.solidworks_set_component_fixed(
        server.SolidWorksSetComponentFixedInput(component_keyword="A", fixed=True)))
    assert {"status", "fixed", "before", "after", "component", "document"} <= set(out)
    assert out["status"] == "ok" and out["fixed"] is True
    assert out["before"] == {"fixed": False} and out["after"] == {"fixed": True}
    assert out["component"] == {"name": "A<1>"} and out["document"] == {"type": 2}


# ---- issue #33：add_component 的旋转 ----

ROT_Z90 = [[0, -1, 0], [1, 0, 0], [0, 0, 1]]


def test_place_inserted_component_sets_and_reads_back():
    comp = FakeComponent("A<1>", xyz_mm=(5, 5, 5))  # 插入时在包围盒中心附近
    ops, log = make_ops()
    out = cs.place_inserted_component(None, FakeAsm([comp]), ops, comp, [10, 20, 30], ROT_Z90)
    assert out["xyz_mm"] == pytest.approx([10, 20, 30])
    assert out["rot3x3"] == [0, -1, 0, 1, 0, 0, 0, 0, 1]
    assert out["fixed"] is False
    assert ("rebuild",) in log and not [e for e in log if e[0] == "fixed"]


def test_place_inserted_component_fix_after():
    comp = FakeComponent("A<1>")
    ops, log = make_ops()
    out = cs.place_inserted_component(None, FakeAsm([comp]), ops, comp, [1, 2, 3], ROT_Z90, fix_after=True)
    assert out["fixed"] is True and comp.fixed is True
    assert [e for e in log if e[0] == "fixed"] == [("fixed", True)]
    assert [e[0] for e in log].index("apply") < log.index(("fixed", True))  # 先设变换再固定


def test_place_inserted_component_keeps_already_fixed():
    comp = FakeComponent("A<1>", fixed=True)  # 插入后 SolidWorks 已自动固定
    ops, log = make_ops()
    out = cs.place_inserted_component(None, FakeAsm([comp]), ops, comp, [1, 2, 3], ROT_Z90, fix_after=False)
    assert out["fixed"] is True and comp.fixed is True
    assert [e for e in log if e[0] == "fixed"] == [("fixed", False), ("fixed", True)]  # 先 Unfix 设变换，再恢复
    assert log.index(("fixed", False)) < [e[0] for e in log].index("apply")


def test_place_inserted_component_readback_mismatch_deletes_component():
    comp = FakeComponent("A<1>", xyz_mm=(5, 5, 5))
    asm = FakeAsm([comp])
    ops, log = make_ops(drift=1e-5)
    with pytest.raises(RuntimeError, match=r"组件 A<1> 已插入但.*旋转回读不符.*已删除该组件，可直接重试"):
        cs.place_inserted_component(None, asm, ops, comp, [10, 20, 30], ROT_Z90)
    assert asm.comps == [] and ("delete",) in log


def test_place_inserted_component_fixed_failure_restores_fixed_then_deletes():
    comp = FakeComponent("A<1>", fixed=True)
    asm = FakeAsm([comp])
    ops, log = make_ops(drift=1e-4)
    with pytest.raises(RuntimeError, match="回读不符.*已删除"):
        cs.place_inserted_component(None, asm, ops, comp, [10, 0, 0], ROT_Z90)
    assert [e for e in log if e[0] == "fixed"] == [("fixed", False), ("fixed", True)]  # 失败也先恢复 Fixed
    assert asm.comps == []


def test_place_inserted_component_set_fixed_failure_deletes():
    comp = FakeComponent("A<1>")
    asm = FakeAsm([comp])
    ops, _ = make_ops()
    ops.set_fixed = lambda a, c, f: (_ for _ in ()).throw(RuntimeError("fix boom"))
    with pytest.raises(RuntimeError, match="fix boom.*已删除"):
        cs.place_inserted_component(None, asm, ops, comp, [1, 2, 3], ROT_Z90, fix_after=True)
    assert asm.comps == []


def test_place_inserted_component_delete_failure_tells_not_to_retry():
    comp = FakeComponent("A<1>")
    asm = FakeAsm([comp])
    ops, _ = make_ops(drift=1e-5)
    ops.delete_component = lambda a, c: (_ for _ in ()).throw(RuntimeError("del boom"))
    with pytest.raises(RuntimeError, match="删除该组件也失败（del boom）.*请勿重新调用 add_component"):
        cs.place_inserted_component(None, asm, ops, comp, [1, 2, 3], ROT_Z90)
    ops, _ = make_ops(drift=1e-5)  # drift 只对第一次生效，换一份新的
    ops.delete_component = lambda a, c: None  # 调用没生效
    with pytest.raises(RuntimeError, match="删除后组件仍在装配体里"):
        cs.place_inserted_component(None, asm, ops, comp, [1, 2, 3], ROT_Z90)


def test_validate_rotation():
    assert cs.validate_rotation(ROT_Z90) == [0, -1, 0, 1, 0, 0, 0, 0, 1]
    c, s_ = math.cos(math.radians(30)), math.sin(math.radians(30))
    cs.validate_rotation([c, s_, 0, -s_, c, 0, 0, 0, 1])
    with pytest.raises(ValueError, match="正交"):
        cs.validate_rotation([0.7071, 0.7071, 0, -0.7071, 0.7071, 0, 0, 0, 1])  # 取整值
    with pytest.raises(ValueError, match="行列式"):
        cs.validate_rotation([1, 0, 0, 0, 1, 0, 0, 0, -1])  # 镜像
    with pytest.raises(ValueError, match="正交"):
        cs.validate_rotation([2, 0, 0, 0, 1, 0, 0, 0, 1])
    with pytest.raises(ValueError, match="非有限"):
        cs.validate_rotation([float("nan")] + [0] * 8)


def test_place_inserted_component_rejects_bad_input():
    comp = FakeComponent("A<1>")
    ops, _ = make_ops()
    with pytest.raises(ValueError, match="rot3x3"):
        cs.place_inserted_component(None, FakeAsm([comp]), ops, comp, [0, 0, 0], [1, 0, 0])
    with pytest.raises(ValueError, match="xyz_mm"):
        cs.place_inserted_component(None, FakeAsm([comp]), ops, comp, [0, 0], ROT_Z90)
    sup = FakeComponent("B<1>", suppressed=True)
    asm = FakeAsm([sup])
    with pytest.raises(RuntimeError, match="压缩.*已删除"):
        cs.place_inserted_component(None, asm, ops, sup, [0, 0, 0], ROT_Z90)
    assert asm.comps == []


def _patch_add_tool(monkeypatch, comp, calls):
    import server

    asm = FakeAsm([comp])
    monkeypatch.setattr(server, "_active_assembly_required", lambda: (object(), asm))
    monkeypatch.setattr(server, "assembly_add_component", lambda *a, **k: comp, raising=False)
    monkeypatch.setattr(server, "resolve_component", lambda c: None, raising=False)
    monkeypatch.setattr(server, "mm", lambda v: v / 1000.0, raising=False)
    monkeypatch.setattr(server, "assembly_create_math_transform", lambda sw, v: None, raising=False)
    monkeypatch.setattr(server, "get_components", lambda a: a.comps, raising=False)
    monkeypatch.setattr(server, "_component_summary", lambda c: {"name": c.Name2}, raising=False)
    monkeypatch.setattr(server, "_model_summary", lambda a: {}, raising=False)
    monkeypatch.setattr(server, "_set_component_fixed", lambda a, c, fixed=True: calls.append(fixed) or True)
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt: op())
    return server


def test_add_component_tool_without_rotation_is_unchanged(monkeypatch, tmp_path):
    part = tmp_path / "p.SLDPRT"
    part.write_text("x")
    comp, calls = FakeComponent("A<1>"), []
    server = _patch_add_tool(monkeypatch, comp, calls)
    called = []
    monkeypatch.setattr(sw_component_state_mod(), "place_inserted_component", lambda *a, **k: called.append(1))
    out = server.solidworks_add_component(server.SolidWorksAddComponentInput(path=str(part), fix_component=True))
    assert out["transform"] is None and out["fixed"] is True and calls == [True] and not called


def sw_component_state_mod():
    import server

    return server.sw_component_state


def test_add_component_tool_with_rotation_reads_back(monkeypatch, tmp_path):
    part = tmp_path / "p.SLDPRT"
    part.write_text("x")
    comp, calls = FakeComponent("A<1>", xyz_mm=(5, 5, 5)), []
    server = _patch_add_tool(monkeypatch, comp, calls)
    ops, _ = make_ops()
    monkeypatch.setattr(server.sw_component_state, "ComponentOps", lambda **k: ops)
    out = server.solidworks_add_component(server.SolidWorksAddComponentInput(
        path=str(part), x_mm=10, y_mm=20, z_mm=30, rot3x3=[0, -1, 0, 1, 0, 0, 0, 0, 1], fix_component=True))
    assert out["transform"]["xyz_mm"] == pytest.approx([10, 20, 30])
    assert out["transform"]["rot3x3"] == [0, -1, 0, 1, 0, 0, 0, 0, 1]
    assert out["fixed"] is True and comp.fixed is True and calls == []  # 走 ComponentOps，不走旧的固定函数
    with pytest.raises(ValueError):
        server.SolidWorksAddComponentInput(path=str(part), rot3x3=[1, 0, 0])


def test_place_inserted_component_fix_uses_empty_dispatch_not_none(monkeypatch):
    """旋转路径的 Fix 走默认 set_fixed → _select_component：Select4 的 SelectData 必须是空 Dispatch，不是 None。"""
    from tests.fakes import FakeVariant
    monkeypatch.setattr(cs, "_empty_dispatch", lambda: FakeVariant("VT_DISPATCH", None))
    comp = SelectableComponent("A<1>")
    comp.fixed = False
    asm = StrictAsm([comp])
    asm.FixComponent = lambda: comp.__setattr__("fixed", True)
    ops, _ = make_ops()
    ops.set_fixed = cs.ComponentOps().set_fixed  # 用默认实现，别用假的
    out = cs.place_inserted_component(None, asm, ops, comp, [10, 20, 30], ROT_Z90, fix_after=True)
    assert out["fixed"] is True
    assert len(comp.data) == 1 and comp.data[0] is not None and isinstance(comp.data[0], FakeVariant)

def test_add_component_tool_rejects_bad_rotation_before_inserting(monkeypatch, tmp_path):
    part = tmp_path / "p.SLDPRT"
    part.write_text("x")
    comp, calls = FakeComponent("A<1>"), []
    server = _patch_add_tool(monkeypatch, comp, calls)
    inserted = []
    monkeypatch.setattr(server, "assembly_add_component", lambda *a, **k: inserted.append(1) or comp, raising=False)
    for bad in ([0.7071, 0.7071, 0, -0.7071, 0.7071, 0, 0, 0, 1], [1, 0, 0, 0, 1, 0, 0, 0, -1]):
        with pytest.raises(ValueError):
            server.solidworks_add_component(server.SolidWorksAddComponentInput(path=str(part), rot3x3=bad))
    assert inserted == []


def test_add_component_tool_transform_failure_deletes_component(monkeypatch, tmp_path):
    part = tmp_path / "p.SLDPRT"
    part.write_text("x")
    comp, calls = FakeComponent("A<1>", xyz_mm=(5, 5, 5)), []
    server = _patch_add_tool(monkeypatch, comp, calls)
    ops, _ = make_ops(drift=1e-5)
    monkeypatch.setattr(server.sw_component_state, "ComponentOps", lambda **k: ops)
    asm = FakeAsm([comp])
    monkeypatch.setattr(server, "_active_assembly_required", lambda: (object(), asm))
    with pytest.raises(RuntimeError, match="已删除该组件"):
        server.solidworks_add_component(server.SolidWorksAddComponentInput(
            path=str(part), rot3x3=[0, -1, 0, 1, 0, 0, 0, 0, 1]))
    assert asm.comps == []


def test_nested_component_move_rejected_before_touching_solidworks():
    """子装配体里的组件改位置会连带移动顶层组件：动 SW 之前就拒绝（issue #53）。"""
    comp = FakeComponent("SUB-1/K-1", xyz_mm=(0, 190, 0), fixed=True)
    ops, log = make_ops()
    with pytest.raises(RuntimeError, match=r"SUB-1") as err:
        cs.set_component_state(None, FakeAsm([comp]), ops, "SUB-1/K-1", hidden=True, xyz_mm=[0, 210, 5])
    assert "assembly_path" in str(err.value)
    assert log == []  # 没 Unfix、没设变换、没重建，隐藏也没动
    assert comp.Visible == 1 and comp.fixed is True
    assert comp.Transform2.ArrayData[9:12] == pytest.approx([0.0, 0.19, 0.0])


def test_nested_component_suppress_still_allowed_and_reports_fixed_context():
    comp = FakeComponent("SUB-1/K-1", fixed=True)
    ops, _ = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "SUB-1/K-1", suppressed=True, hidden=True)
    assert out["after"]["suppressed"] is True and out["after"]["hidden"] is True
    assert out["before"]["fixed_context"] == "top_level" and out["after"]["fixed_context"] == "top_level"


def test_top_level_component_has_no_fixed_context_and_move_unchanged():
    comp = FakeComponent("SUB-1<1>", xyz_mm=(0, 200, 0))
    ops, _ = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "SUB-1<1>", xyz_mm=[0, 220, 5])
    assert out["after"]["xyz_mm"] == pytest.approx([0, 220, 5])
    assert "fixed_context" not in out["after"]


# ---- issue #78：delta_mm / keep_fixed ----

def test_delta_moves_fixed_component_and_refixes():
    comp = FakeComponent("A<1>", xyz_mm=(1, 2, 3), fixed=True)
    ops, log = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[0, 0, 5])
    assert out["after"]["xyz_mm"] == pytest.approx([1, 2, 8])
    assert out["before"]["xyz_mm"] == pytest.approx([1, 2, 3])
    assert out["after"]["fixed"] is True and comp.fixed is True
    assert out["fixed_handled"] is True
    assert [e for e in log if e[0] == "fixed"] == [("fixed", False), ("fixed", True)]


def test_delta_moves_floating_component():
    comp = FakeComponent("A<1>", xyz_mm=(1, 2, 3))
    ops, log = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[5, 0, 0])
    assert out["after"]["xyz_mm"] == pytest.approx([6, 2, 3])
    assert out["fixed_handled"] is False
    assert not [e for e in log if e[0] == "fixed"]


def test_keep_fixed_false_leaves_floating():
    comp = FakeComponent("A<1>", fixed=True)
    ops, _ = make_ops()
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[0, 0, 5], keep_fixed=False)
    assert comp.fixed is False and out["after"]["fixed"] is False


def test_delta_unchanged_readback_errors_with_mates():
    comp = FakeComponent("A<1>", xyz_mm=(1, 2, 3), fixed=True)
    log = []
    ops, _ = make_ops(log=log)
    ops.apply_transform = lambda c, t: log.append(("apply",))  # 配合约束：设了也不动
    ops.list_mates = lambda c: ["重合1", "同心2"]
    with pytest.raises(RuntimeError, match="回读不符.*重合1, 同心2"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[0, 0, 5])
    assert comp.fixed is True  # 失败后仍恢复固定


def test_delta_with_xyz_or_nothing_rejected():
    ops, _ = make_ops()
    asm = FakeAsm([FakeComponent("A<1>")])
    with pytest.raises(ValueError, match="不能同时"):
        cs.set_component_state(None, asm, ops, "A<1>", xyz_mm=[0, 0, 0], delta_mm=[0, 0, 1])
    with pytest.raises(ValueError, match="rot3x3"):
        cs.set_component_state(None, asm, ops, "A<1>", hidden=True, rot3x3=IDENTITY)


def test_delta_with_rotation_and_nested_rejected():
    comp = FakeComponent("A<1>", xyz_mm=(1, 0, 0))
    ops, _ = make_ops()
    rot = [0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    out = cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[0, 2, 0], rot3x3=rot)
    assert out["after"]["rot3x3"] == rot and out["after"]["xyz_mm"] == pytest.approx([1, 2, 0])
    nested = FakeAsm([FakeComponent("SUB-1/K-1<1>")])
    with pytest.raises(RuntimeError, match="子装配体"):
        cs.set_component_state(None, nested, ops, "SUB-1/K-1<1>", delta_mm=[0, 0, 1])


def test_read_mate_names_best_effort():
    class M:
        Name = "重合1"

    class C:
        def GetMates(self):
            return [M(), object()]

    assert cs.read_mate_names(C()) == ["重合1", "(未命名配合)"]
    assert cs.read_mate_names(object()) == []


def test_input_model_rejects_delta_with_xyz():
    import server  # noqa: PLC0415
    with pytest.raises(ValueError, match="不能同时"):
        server.SolidWorksSetComponentStateInput(component="A<1>", xyz_mm=[0, 0, 0], delta_mm=[0, 0, 1])
    ok = server.SolidWorksSetComponentStateInput(component="A<1>", delta_mm=[0, 0, 5])
    assert ok.keep_fixed is True


def test_failed_move_restores_fixed_even_when_keep_fixed_false():
    comp = FakeComponent("A<1>", fixed=True)
    log = []
    ops, _ = make_ops(log=log)
    ops.apply_transform = lambda c, t: None
    with pytest.raises(RuntimeError, match="回读不符"):
        cs.set_component_state(None, FakeAsm([comp]), ops, "A<1>", delta_mm=[0, 0, 5], keep_fixed=False)
    assert comp.fixed is True


def test_read_mate_names_prefers_feature_name():
    class Feat:
        Name = "重合7"

    class Mate:
        def GetFeature(self):
            return Feat()

        def GetNameForSelection(self):
            return "x"

    class C:
        def GetMates(self):
            return [Mate()]

    assert cs.read_mate_names(C()) == ["重合7"]


def test_default_apply_transform_prefers_solve_and_reports_false():
    ops = cs.ComponentOps()

    class Solving:
        def __init__(self, ok):
            self.ok, self.got = ok, None

        def SetTransformAndSolve2(self, t):
            self.got = t
            return self.ok

    c = Solving(True)
    ops.apply_transform(c, "T")
    assert c.got == "T"
    with pytest.raises(RuntimeError, match="SetTransformAndSolve2"):
        ops.apply_transform(Solving(False), "T")

    plain = FakeComponent("P<1>")
    ops.apply_transform(plain, "T2")
    assert plain.Transform2 == "T2"


def test_default_rebuild_forces_then_falls_back():
    ops = cs.ComponentOps()
    calls = []

    class Asm:
        def ForceRebuild3(self, top):
            calls.append(("force", top))

    ops.rebuild(Asm())
    assert calls == [("force", False)]

    class Old:
        def EditRebuild3(self):
            calls.append("edit")
    ops.rebuild(Old())
    assert calls[-1] == "edit"
