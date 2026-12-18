"""装配体组件替换并保留变换（issue #71）。

不按实例名对应：替换件文件名不同时 SolidWorks 会改实例名（``X-1`` → ``X_v3-1``）。
被替换的实例按变换最近距离与新实例一一配对（超过容差就报错，不静默赋值）；
其余组件按“路径 + 变换”核对。组件取全部层级（含子装配内），名字可写 ``SUB-1/X-1``。

本模块不依赖 pywin32；会改动 SolidWorks 的 COM 调用集中在 ``ReplaceOps``，
默认实现真机待验证，测试时整体替换。预期内的失败返回 ``status=error`` 加 ``error_code`` 与简短
``message``，不抛出，也不带 PowerShell 或 COM 的原始堆栈（堆栈只进日志）。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from scripts.sw_component_state import (
    ComponentOps, _all_components, _empty_dispatch, _member, _opt_member, _transform_array,
)

log = logging.getLogger(__name__)

# 变换比较容差（ArrayData 元素绝对误差），与原 C# 实现一致
TRANSFORM_TOL = 1e-10
# ReplaceComponents2 的 MatchType 参数，沿用原 C# 实现的取值 1
REPLACE_MATCH_TYPE = 1
# 新旧实例按变换配对的容差：替换应保留变换，距离超过它就不配对
PAIR_TOL = 1e-6


class ReplaceError(Exception):
    """预期内的失败：``code`` 是稳定错误码，``str(exc)`` 是简短说明。"""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.extra = extra


@dataclass
class ReplaceOps:
    """会改动 SolidWorks 状态的 COM 调用；默认实现真机待验证，测试里整体替换。"""

    # 选中一组组件（第一个替换选择集，其余追加）。真机待验证：Select4(append, 空 Dispatch 的 SelectData, False)
    select_components: Callable[[Any, Sequence[Any]], None] = None  # type: ignore[assignment]
    # 真机待验证：IAssemblyDoc.ReplaceComponents2(path, config, replaceAllInstances, matchType, useConfigForPartReferences)
    replace: Callable[[Any, str, str, bool], bool] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.select_components is None:
            def select_components(asm: Any, components: Sequence[Any]) -> None:
                asm.ClearSelection2(True)
                for index, comp in enumerate(components):
                    if not bool(comp.Select4(index > 0, _empty_dispatch(), False)):
                        raise ReplaceError("SELECT_FAILED", f"无法选中组件 {_member(comp, 'Name2')}")
            self.select_components = select_components
        if self.replace is None:
            def replace(asm: Any, path: str, configuration: str, all_instances: bool) -> bool:
                return bool(asm.ReplaceComponents2(path, configuration, all_instances, REPLACE_MATCH_TYPE, False))
            self.replace = replace


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and bool(b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _close(a: Sequence[float], b: Sequence[float]) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= TRANSFORM_TOL for x, y in zip(a, b))


def _array(component: Any) -> List[float]:
    """Transform2.ArrayData 的全部元素。"""
    _transform_array(component)  # 复用其空值与长度检查
    return [float(v) for v in _member(_member(component, "Transform2"), "ArrayData")]


def _row(component: Any, ops: ComponentOps) -> Dict[str, Any]:
    return {
        "name": _member(component, "Name2"),
        "path": _opt_member(component, "GetPathName"),
        "suppression": _opt_member(component, "GetSuppression"),
        "fixed_component": bool(ops.is_fixed(component)),
        "transform": _array(component),
    }


def replace_components(sw: Any, asm: Any, component_name: str, replacement_path: str,
                       configuration: str = "", all_instances: bool = False,
                       ops: Optional[ComponentOps] = None,
                       rops: Optional[ReplaceOps] = None) -> Dict[str, Any]:
    """替换固定组件并保留变换；``all_instances`` 为真时替换源零件的全部实例。

    返回含 ``replaced``（新旧实例名对照）与回读到的组件列表；预期内的失败返回错误字典。
    """
    ops = ops or ComponentOps()
    rops = rops or ReplaceOps()
    state = {"modified": False}
    # 替换已生效后才出错时带上 modified，免得调用方以为什么都没发生而重试
    flags = lambda: ({"modified": True, "manual_review_required": True} if state["modified"] else {})  # noqa: E731
    try:
        return _replace(sw, asm, component_name, replacement_path, configuration, all_instances, ops, rops, state)
    except ReplaceError as exc:
        return {"status": "error", "error_code": exc.code, "message": str(exc), **exc.extra, **flags()}
    except Exception as exc:  # COM 异常：堆栈写日志，调用方只看简短说明
        log.exception("replace_components 失败")
        return {"status": "error", "error_code": "REPLACE_FAILED",
                "message": f"替换失败：{type(exc).__name__}: {str(exc)[:200]}", **flags()}


def pair_by_transform(old_transforms: Sequence[Sequence[float]], new_transforms: Sequence[Sequence[float]]) -> List[int]:
    """新旧实例按变换最近距离一一配对，返回每个旧实例对应的新实例下标。

    距离取元素最大绝对差；全局从最近的一对开始分配。任何一对超过 PAIR_TOL 就报错。
    """
    pairs = sorted((max(abs(x - y) for x, y in zip(o, n)), i, j)
                   for i, o in enumerate(old_transforms) for j, n in enumerate(new_transforms))
    result: Dict[int, int] = {}
    used: set = set()
    for dist, i, j in pairs:
        if i in result or j in used:
            continue
        if dist > PAIR_TOL:
            break
        result[i] = j
        used.add(j)
    if len(result) != len(old_transforms):
        raise ReplaceError("PAIRING_FAILED", "替换后的实例变换与替换前对不上，无法确认新旧对应，请人工核对装配体")
    return [result[i] for i in range(len(old_transforms))]


def _replace(sw, asm, component_name, replacement_path, configuration, all_instances, ops, rops, state):
    if int(_member(asm, "GetType")) != 2:
        raise ReplaceError("NOT_ASSEMBLY", "目标文档不是装配体")
    before = _all_components(asm, True)
    names = [str(_member(c, "Name2")) for c in before]
    if names.count(component_name) != 1:
        raise ReplaceError("COMPONENT_NOT_FOUND", f"未找到唯一的组件 {component_name!r}（需精确匹配）")
    old = before[names.index(component_name)]
    source_path = _member(old, "GetPathName")
    instances = [c for c in before if _same_path(_member(c, "GetPathName"), source_path)]
    if _same_path(source_path, replacement_path):
        raise ReplaceError("SAME_COMPONENT_PATH", "替换件与源零件路径相同")
    targets = instances if all_instances else [old]
    if not all(ops.is_fixed(c) for c in targets):
        raise ReplaceError("NOT_FIXED", "仅支持固定组件")

    # 替换前快照：被替换实例记变换；其余组件记路径和变换和实例标识
    old_snap = [{"name": str(_member(c, "Name2")), "transform": _array(c)} for c in targets]
    target_ids = {id(c) for c in targets}
    others = [(_member(c, "GetPathName"), _array(c), str(_member(c, "Name2")), c)
              for c in before if id(c) not in target_ids]

    rops.select_components(asm, targets)
    state["modified"] = True
    ok = rops.replace(asm, replacement_path, configuration, bool(all_instances))
    asm.ClearSelection2(True)
    if not ok:
        message = "ReplaceComponents2 返回失败"
        if "/" in component_name:
            message += ("。SolidWorks ReplaceComponents2 仅支持顶层组件，请先打开所属子装配体处理嵌套组件。"
                        "修改共享子装配体可能影响其他实例。")
        raise ReplaceError("REPLACE_REJECTED", message)

    after = _all_components(asm, True)
    if len(after) != len(before):
        raise ReplaceError("COMPONENT_COUNT_CHANGED", f"组件数变化：{len(before)} → {len(after)}")
    new = [c for c in after if _same_path(_member(c, "GetPathName"), replacement_path)]
    # 排除已有替换件。COM 可能返回新的包装对象，重名或重合时优先认原对象。
    for path, transform, name, original in others:
        if not _same_path(path, replacement_path):
            continue
        match = next((i for i, c in enumerate(new) if c is original), None)
        if match is None:
            match = next((i for i, c in enumerate(new) if _member(c, "Name2") == name), None)
        if match is None:
            matches = [i for i, c in enumerate(new) if _close(_array(c), transform)]
            if len(matches) > 1:
                raise ReplaceError(
                    "AMBIGUOUS_REPLACEMENT_MATCH",
                    f"多个实例与既有替换件 {name} 的变换重合，无法唯一识别，请人工核对装配体",
                    component=name)
            match = matches[0] if matches else None
        if match is None or not _close(_array(new[match]), transform):
            raise ReplaceError("UNRELATED_COMPONENT_CHANGED", f"既有替换件发生变化：{name}", component=name)
        new.pop(match)
    if len(new) != len(targets):
        message = f"期望 {len(targets)} 个新实例，实际 {len(new)} 个"
        if "/" in component_name and len(new) > len(targets):
            message += "；所属子装配体可能有多个实例，导致其他实例中的组件被连带替换"
        raise ReplaceError("REPLACEMENT_COUNT_MISMATCH", message)

    # 新旧一一对应：按变换最近距离配对，不依赖 GetComponents 的顺序
    order = pair_by_transform([s["transform"] for s in old_snap], [_array(c) for c in new])
    pairs = [(snap, new[j]) for snap, j in zip(old_snap, order)]
    for snap, comp in pairs:
        ops.apply_transform(comp, ops.make_transform(sw, snap["transform"]))
        if not ops.is_fixed(comp):
            ops.set_fixed(asm, comp, True)
    ops.rebuild(asm)

    # 逐个回读；有偏差就逐个设回，再核对一遍
    deviating = [(s, c) for s, c in pairs if not _close(_array(c), s["transform"])]
    if deviating:
        for snap, comp in deviating:
            ops.apply_transform(comp, ops.make_transform(sw, snap["transform"]))
        ops.rebuild(asm)
        still = [s["name"] for s, c in deviating if not _close(_array(c), s["transform"])]
        if still:
            raise ReplaceError("TRANSFORM_MISMATCH", f"设回后变换仍不一致：{', '.join(still)}", instances=still)
    if not all(ops.is_fixed(c) for _, c in pairs):
        raise ReplaceError("NOT_FIXED_AFTER", "替换后组件未能保持固定")

    # 其余组件：路径和变换都应还在（按内容消耗匹配，不依赖名字或顺序）
    new_ids = {id(c) for c in new}
    remaining = [(_member(c, "GetPathName"), _array(c)) for c in after
                 if id(c) not in new_ids]
    for path, transform, name, _ in others:
        match = next((i for i, (p, t) in enumerate(remaining) if _same_path(p, path) and _close(t, transform)), None)
        if match is None:
            raise ReplaceError("UNRELATED_COMPONENT_CHANGED", f"无关组件发生变化：{name}", component=name)
        remaining.pop(match)

    return {
        "status": "ok",
        "replaced": [{"old_name": s["name"], "new_name": str(_member(c, "Name2"))} for s, c in pairs],
        "replaced_count": len(pairs),
        "components": [_row(c, ops) for c in after],
        "transform_preserved": True,
    }
