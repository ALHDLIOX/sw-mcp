"""按真实副作用对已注册 MCP 工具分级；发现模式与原生直调共用这一份判据。

分级必须逐个工具人工确认，不能只看 annotations：例如
``solidworks_document_units`` 的注解是只读，但它可以在同一调用里改写文档单位；
``solidworks_review_active`` 看起来是"审视"，实际会落盘预览与报告。
未登记的工具一律 UNKNOWN 并拒绝，逼迫新增工具先补分级。
"""
from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from typing import Any, Iterable


class Effect(str, Enum):
    """工具调用对模型、文件或外部进程的真实影响。"""

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    UNKNOWN = "unknown"


_READ: frozenset[str] = frozenset({
    "cadstudio_resolve_backend",
    "cadstudio_list_drc_rules",
    "cadstudio_routing_preflight",
    "cadstudio_fea_preflight",
    "cadstudio_read_artifact",
    "solidworks_addin_host_status",
    "solidworks_health_check",
    "solidworks_lookup_api",
    "solidworks_list_edges",
    "solidworks_list_dimensions",
    "solidworks_mass_properties",
    "solidworks_bounding_box",
    "solidworks_interference_check",
    "solidworks_inspect_configurations",
    "solidworks_inspect_hole_features",
    "solidworks_inspect_motion_studies",
    "solidworks_validate_motion_study",
    "solidworks_inspect_native_geometry",
    "design_spec_validate",
    "solidworks_list_documents",
    "solidworks_list_components",
    "solidworks_get_selection",
    "solidworks_measure_clearance",
    "solidworks_inspect_features",
    "solidworks_list_visible_sketches_and_ref_geom",
})

_WRITE: frozenset[str] = frozenset({
    "solidworks_set_sketch_ref_visibility",
    "solidworks_connect",
    "cadstudio_check_dfm",
    "cadstudio_check_drc",
    "cadstudio_check_routing",
    "cadstudio_review_advanced_geometry",
    "solidworks_inspect_drawing",
    "cadstudio_write_open_format",
    "cadstudio_build_dxf_preview_scene",
    "cadstudio_prepare_fea",
    "cadstudio_run_fea",
    "cadstudio_run_fea_convergence",
    "cadstudio_create_ocp_loft",
    "cadstudio_create_ocp_surface",
    "solidworks_recover",
    "solidworks_new_document",
    "solidworks_create_basic_part",
    "solidworks_sketch_and_extrude",
    "solidworks_revolve",
    "solidworks_fillet",
    "solidworks_chamfer",
    "solidworks_shell",
    "solidworks_pattern",
    "solidworks_mirror_feature",
    "solidworks_document_units",
    "design_spec_build",
    "solidworks_open_document",
    "solidworks_add_component",
    "solidworks_set_component_fixed",
    "solidworks_rebuild_check",
    "solidworks_save_document",
    "solidworks_add_coincident_mate",
    "solidworks_add_distance_mate",
    "solidworks_add_concentric_mate",
    "solidworks_set_appearance",
    "solidworks_export_active",
    "solidworks_create_configuration",
    "solidworks_activate_configuration",
    "solidworks_edit_sketch_points",
    "solidworks_update_dimension",
    "solidworks_extrude_sketch",
    "solidworks_set_material",
    "solidworks_set_custom_properties",
    "solidworks_export_assembly_bom",
    "solidworks_review_active",
    "solidworks_generate_drawing",
    "solidworks_generate_drawing_from_recipe",
    "solidworks_review_drawing",
    "solidworks_create_hole_feature",
    "solidworks_create_ref_plane",
    "solidworks_add_rotary_motor",
    "solidworks_build_round_sweeps",
    "solidworks_import_step_part",
    "solidworks_replace_component_preserving_transform",
    "solidworks_exclude_reviewed_bodies",
    "solidworks_activate_document",
    "solidworks_set_component_state",
    "solidworks_import_step_into_active",
})

# 覆盖或批量写入：一旦参数写错，损失是"已经覆盖的文件"而不是"多一个特征"。
_DESTRUCTIVE: frozenset[str] = frozenset({
    "solidworks_close_documents",
    "solidworks_pack_and_go",
    "solidworks_batch_export_files",
    "solidworks_delete_feature",
    "solidworks_restart",
    "solidworks_replace_imported_body",
})

_NOTES: dict[str, str] = {
    "solidworks_rebuild_check": "默认仅在内存重建诊断，save_dirty=True 才备份并保存会话中的脏文档。",
    "solidworks_set_sketch_ref_visibility": "修改活动文档或已加载子文档的草图和参考几何显隐，不自动保存。",
    "solidworks_set_material": "修改零件配置材料并重建，不自动保存。",
    "solidworks_health_check": "start_solidworks=true 时会启动或连接 SolidWorks（进程确认卡死时会自动重启），需审批。",
    "solidworks_lookup_api": "默认查询官方文档并按需配置依赖；直读失败且无缓存时使用匿名 Parallel，仅发送公开 API 标识及版本；offline=true 或 auto_install=false 可禁止安装。",
    "cadstudio_check_dfm": "会将检查报告写入输出路径。",
    "cadstudio_check_drc": "会将设计规则检查报告写入输出路径。",
    "cadstudio_check_routing": "会将检查报告写入输出路径。",
    "cadstudio_review_advanced_geometry": "会将预检报告写入输出路径。",
    "solidworks_inspect_drawing": "会生成工程图预览和报告。",
    "solidworks_document_units": "注解标为只读，但同一调用可改写文档单位。",
    "solidworks_review_active": "会落盘预览图与审视报告。",
    "solidworks_generate_drawing_from_recipe": "按配方打开源零件，在新目录写出工程图、PDF 与预览。",
    "solidworks_recover": "会解除阻塞对话框并重置会话状态。",
    "solidworks_connect": "可能启动新的 SolidWorks 进程；仅在同会话进程确有卡死证据时会自动强杀并重启（SW_MCP_AUTO_RESTART=0 关闭），未存盘修改会丢失。",
    "solidworks_restart": "强制结束 SLDWORKS.exe 并重新启动，未存盘修改会丢失；需 confirm=true；有未存盘文档或读不到文档时需 force=true；force=true 且 SW 锁被占时会抢占（不拿锁结束进程），能读到未存盘文档就拒绝。",
    "solidworks_close_documents": "可按路径关闭指定文档；不给目标时只关活动文档（可能是别的会话开的），close_all 关全部；未保存修改默认丢弃。",
    "solidworks_pack_and_go": "向目标目录批量复制，可能覆盖已有文件。",
    "solidworks_batch_export_files": "批量落盘，可能覆盖已有输出。",
    "solidworks_run_fea": "会启动本地求解器进程并写结果文件。",
    "solidworks_run_fea_convergence": "会连续启动多次求解器。",
    "solidworks_edit_sketch_points": "移动已有草图点并重建活动文档。",
    "solidworks_delete_feature": "会删除特征树中的一个特征并重建文档。",
    "solidworks_import_step_into_active": "会改活动文档（零件加导入特征，不保存；装配体先把 STEP 存成 output_dir 下的新零件再插入），导入期间临时改系统导入选项并恢复。",
    "solidworks_replace_imported_body": "先备份零件，再原地替换其中唯一的导入实体并覆盖保存零件文件；引用旧实体面/边的配合会断，需重新配合；可选重建父装配体并对比配合（不保存）。",
}

_EFFECTS: dict[str, Effect] = {
    **{name: Effect.READ for name in _READ},
    **{name: Effect.WRITE for name in _WRITE},
    **{name: Effect.DESTRUCTIVE for name in _DESTRUCTIVE},
}

# 这些工具在执行时读取活动文档，现有审批记录无法绑定该文档身份。
# 服务端审批模式下在可靠的文档身份快照和持锁复核实现前必须拒绝执行。
_ACTIVE_DOCUMENT_WRITES: frozenset[str] = frozenset({
    "solidworks_set_sketch_ref_visibility",
    "solidworks_sketch_and_extrude", "solidworks_revolve", "solidworks_fillet",
    "solidworks_chamfer", "solidworks_shell", "solidworks_pattern", "solidworks_mirror_feature",
    "solidworks_document_units", "solidworks_add_component", "solidworks_set_component_fixed",
    "solidworks_rebuild_check",
    "solidworks_save_document", "solidworks_close_documents", "solidworks_add_coincident_mate",
    "solidworks_add_distance_mate", "solidworks_add_concentric_mate", "solidworks_set_appearance",
    "solidworks_export_active", "solidworks_create_configuration", "solidworks_activate_configuration",
    "solidworks_edit_sketch_points",
    "solidworks_update_dimension", "solidworks_extrude_sketch", "solidworks_delete_feature",
    "solidworks_set_material",
    "solidworks_set_custom_properties", "solidworks_export_assembly_bom",
    "solidworks_pack_and_go", "solidworks_review_active", "solidworks_create_hole_feature",
    "solidworks_add_rotary_motor", "solidworks_build_round_sweeps", "solidworks_import_step_part",
    "solidworks_replace_component_preserving_transform", "solidworks_exclude_reviewed_bodies",
    "solidworks_set_component_state", "solidworks_create_ref_plane",
    "solidworks_import_step_into_active",
    "solidworks_replace_imported_body",
})


def needs_active_document_identity(tool_name: str) -> bool:
    return tool_name in _ACTIVE_DOCUMENT_WRITES


_UNSUPPORTED_DOCUMENT_WRITES: frozenset[str] = frozenset({
    "solidworks_rebuild_check",  # 保存范围可跨多个文档
    "solidworks_set_sketch_ref_visibility",  # 活动文档身份无法覆盖所有子文档
    # 关闭全部文档需要绑定完整文档集合。原生子进程还需独立绑定 PID 与输入文件状态。
    "solidworks_close_documents", "solidworks_build_round_sweeps", "solidworks_import_step_part",
    "solidworks_replace_component_preserving_transform", "solidworks_exclude_reviewed_bodies",
    "solidworks_document_units", "solidworks_add_component", "solidworks_review_active",
    "solidworks_pack_and_go", "solidworks_import_step_into_active", "solidworks_replace_imported_body",
})


def supports_document_identity(tool_name: str) -> bool:
    return needs_active_document_identity(tool_name) and tool_name not in _UNSUPPORTED_DOCUMENT_WRITES

# 参数名里带这些片段的字符串值视为"落盘目标"，审批范围按它绑定。
_PATH_HINT = re.compile(r"path|file|dir|output|target|destination", re.IGNORECASE)


def classify(tool_name: str, arguments: Any = None) -> tuple[Effect, str]:
    """返回工具副作用等级和可展示的原因。"""
    # 健康检查默认不启动 SolidWorks，但可通过参数要求启动；不能仅凭工具名放行。
    if tool_name == "solidworks_health_check" and isinstance(arguments, dict):
        params = arguments.get("params", {})
        if isinstance(params, dict) and params.get("start_solidworks") not in (None, False, 0):
            return Effect.WRITE, "请求启动或连接 SolidWorks 进行检查。"
    if tool_name == "solidworks_lookup_api":
        params = arguments.get("params", {}) if isinstance(arguments, dict) else {}
        if not isinstance(params, dict):
            return Effect.UNKNOWN, "API 查证参数无效。"
        if params.get("offline") is True or params.get("auto_install") is False:
            return Effect.READ, "本次关闭自动安装；查证可读取本地资料及历史缓存。"
        return Effect.WRITE, _NOTES[tool_name]
    if tool_name == "solidworks_measure_clearance" and isinstance(arguments, dict):
        params = arguments.get("params", {})
        if isinstance(params, dict) and params.get("poses"):
            return Effect.WRITE, "批量位姿会临时改组件变换（测完恢复，不保存），可能把文档标成已修改。"
    effect = _EFFECTS.get(tool_name, Effect.UNKNOWN)
    if effect is Effect.UNKNOWN:
        return effect, "未登记副作用的工具：默认拒绝，请先在 policy.py 补充分级。"
    return effect, _NOTES.get(tool_name, "")


def registered_names() -> frozenset[str]:
    """策略表覆盖的全部工具名，用于测试断言注册表没有漏登记。"""
    return frozenset(_EFFECTS)


def requires_approval(effect: Effect) -> bool:
    """只有写和破坏性操作需要人工批准；只读与未知分别放行/拒绝。"""
    return effect in (Effect.WRITE, Effect.DESTRUCTIVE)


def targets(arguments: Any) -> list[str]:
    """提取参数里的落盘目标，供审批展示和范围匹配。"""
    found: list[str] = []
    for key, value in _walk(arguments):
        if not _PATH_HINT.search(key):
            continue
        for item in _strings(value):
            if item not in found:
                found.append(item)
    return found


def canonical_digest(tool_name: str, arguments: Any) -> str:
    """把一次具体调用压成摘要；任何参数变化都会得到不同摘要。"""
    payload = json.dumps(
        {"tool": tool_name, "arguments": arguments},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize(tool_name: str, arguments: Any, limit: int = 1200) -> str:
    """给审批界面看的参数摘要，避免把超长数组整段塞进终端。"""
    text = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _walk(value: Any, key: str = "") -> Iterable[tuple[str, Any]]:
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _walk(item, str(name))
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk(item, key)
    else:
        yield key, value


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str) and value.strip():
        yield value.strip()
