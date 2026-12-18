"""
SolidWorks MCP Server.

This MCP server wraps the existing solidworks-automation skill scripts so MCP
clients can operate a local Windows SolidWorks desktop session through Python
COM. It intentionally serializes all tool calls because SolidWorks COM is a
single-user desktop automation surface.

It speaks MCP over ``stdio`` by default. Pass ``--transport streamable-http`` to
serve the same tools over HTTP instead, so a client running on another machine
can connect without spawning a local child process.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import importlib
import importlib.util
import json
import math
import os
import platform
import sys
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import contextvars
import functools
import inspect
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


_MCP_STDOUT = sys.stdout
for _stream in (_MCP_STDOUT, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")
if __name__ == "__main__":
    sys.stdout = sys.stderr


SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
REPO_DIR = SERVER_DIR.parent
SCRIPTS_DIR = REPO_DIR / "scripts"
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts.sw_preflight import missing_com_dependencies, solidworks_installed  # noqa: E402
from scripts.core.execution import normalize_tool_payload  # noqa: E402
from scripts import sw_component_state  # noqa: E402
from scripts import sw_visibility  # noqa: E402
from scripts import sw_selection  # noqa: E402
from scripts import sw_clearance  # noqa: E402
from scripts import sw_import_step  # noqa: E402
from scripts import sw_documents  # noqa: E402
from scripts import sw_output_summary  # noqa: E402
from scripts import sw_feature_tree  # noqa: E402
from scripts import sw_ref_plane  # noqa: E402
from scripts import sw_review_views  # noqa: E402
from scripts.sw_review_budget import ReviewBudget  # noqa: E402
from scripts import sw_replace_body  # noqa: E402
from artifact_access import ArtifactAccess, MAX_INLINE  # noqa: E402
from document_identity import has_bound_document, verify_bound_document  # noqa: E402


pythoncom = None
_automation_loaded = False


LAUNCHING_PREFIX = "正在启动 SolidWorks"


_launch_announce: Dict[str, Any] = {"active": False, "saved": None}


def _note_solidworks_launch(message: Optional[str]) -> None:
    """connect_solidworks 冷启动前写锁状态，让 solidworks_recover 看得出这不是卡死、别杀进程。

    传 None 表示冷启动（含就绪等待）结束，恢复启动前的 operation；否则同一次调用接下来在别处被卡住时，
    recover 还会说“正在冷启动”。
    """
    if message is None:
        if _launch_announce["active"]:
            _lock_state["operation"] = _launch_announce["saved"]
            _launch_announce.update(active=False, saved=None)
        return
    if not _launch_announce["active"]:
        _launch_announce.update(active=True, saved=_lock_state["operation"])
    _lock_state["operation"] = message


_automation_load_lock = threading.Lock()


def _load_automation_modules() -> None:
    """Lazy-load COM modules so the health tool can start without pywin32/comtypes。

    recover / health_check 不拿 SW 锁就会调到这里，可能与持锁的工具并发，所以加载本身用独立锁串行。
    """
    if _automation_loaded:
        return
    with _automation_load_lock:
        _load_automation_modules_locked()


def _load_automation_modules_locked() -> None:
    global pythoncom, _automation_loaded
    if _automation_loaded:
        return
    from scripts.sw_preflight import import_com_dependencies
    import_com_dependencies(allow_install=False)

    connect = importlib.import_module("scripts.sw_connect")
    connect.launch_notifier = _note_solidworks_launch
    part = importlib.import_module("scripts.sw_part")
    appearance = importlib.import_module("scripts.sw_appearance")
    export = importlib.import_module("scripts.sw_export")
    review = importlib.import_module("scripts.sw_review")
    assembly = importlib.import_module("scripts.sw_assembly")
    motion = importlib.import_module("scripts.sw_motion")
    holes = importlib.import_module("scripts.sw_hole_features")
    document_data = importlib.import_module("scripts.sw_document_data")
    edit = importlib.import_module("scripts.sw_edit")
    delivery = importlib.import_module("scripts.sw_delivery")
    drawing = importlib.import_module("scripts.sw_drawing")
    drawing_review = importlib.import_module("scripts.sw_drawing_review")
    drawing_spec = importlib.import_module("scripts.drawing_spec")
    edge_select = importlib.import_module("scripts.sw_edge_select")
    material = importlib.import_module("scripts.sw_material")
    measure = importlib.import_module("scripts.sw_measure")
    design_spec = importlib.import_module("scripts.design_spec")
    build_spec = importlib.import_module("scripts.build_from_spec")

    documents_module = importlib.import_module("scripts.sw_documents")

    exports = {
        "connect_solidworks": connect.connect_solidworks,
        "create_empty_dispatch_variant": connect.create_empty_dispatch_variant,
        "get_com_member": connect.get_com_member,
        "mm": connect.mm,
        "new_document": connect.new_document,
        "open_document": connect.open_document,
        "list_open_documents": documents_module.list_documents,
        "activate_open_document": documents_module.activate_document,
        "close_open_documents": documents_module.close_documents,
        "document_needs_save": documents_module.needs_save_before_close,
        "read_top_level_paths": documents_module.read_top_level_paths,
        "CloseTargetError": documents_module.CloseTargetError,
        "save_document": connect.save_document,
        "extrude_boss": part.extrude_boss,
        "extrude_cut": part.extrude_cut,
        "extrude_cut_midplane": part.extrude_cut_midplane,
        "extrude_midplane": part.extrude_midplane,
        "revolve_boss": part.revolve_boss,
        "revolve_cut": part.revolve_cut,
        "fillet": part.fillet,
        "chamfer": part.chamfer,
        "shell": part.shell,
        "linear_pattern": part.linear_pattern,
        "circular_pattern": part.circular_pattern,
        "mirror_feature": part.mirror_feature,
        "rib": part.rib,
        "sketch": part.sketch,
        "sketch_circle": part.sketch_circle,
        "sketch_rectangle": part.sketch_rectangle,
        "sketch_corner_rectangle": part.sketch_corner_rectangle,
        "sketch_line": part.sketch_line,
        "sketch_slot": part.sketch_slot,
        "sketch_polygon": part.sketch_polygon,
        "sketch_spline": part.sketch_spline,
        "auto_dimension_sketch": part.auto_dimension_sketch,
        "clear_sketch_selection_cache": part.clear_sketch_selection_cache,
        "SketchSelectionRef": part.SketchSelectionRef,
        "iter_model_edges": edge_select.iter_model_edges,
        "filter_edges": edge_select.filter_edges,
        "select_edges": edge_select.select_edges,
        "describe_convexity": edge_select.describe_convexity,
        "list_model_edges": edge_select.list_model_edges,
        "set_material": material.set_material,
        "collect_mass_properties": measure.collect_mass_properties,
        "collect_bounding_box": measure.collect_bounding_box,
        "read_volume_mm3": measure.read_volume_mm3,
        "inspect_interference": measure.inspect_interference,
        "load_design_spec": design_spec.load_design_spec,
        "validate_design_spec": design_spec.validate_design_spec,
        "build_from_spec": build_spec.build_from_spec,
        "expand_hole_patterns": build_spec.expand_hole_patterns,
        "set_component_appearance": appearance.set_component_appearance,
        "set_document_appearance": appearance.set_document_appearance,
        "export_to_dxf": export.export_to_dxf,
        "export_to_iges": export.export_to_iges,
        "export_to_parasolid": export.export_to_parasolid,
        "export_to_pdf": export.export_to_pdf,
        "export_to_step": export.export_to_step,
        "export_to_stl": export.export_to_stl,
        "batch_export_formats": export.batch_export_formats,
        "inspect_configurations": document_data.inspect_configurations,
        "activate_configuration": document_data.activate_configuration,
        "create_configuration": document_data.create_configuration,
        "update_dimension_mm": document_data.update_dimension_mm,
        "list_dimensions": edit.list_dimensions,
        "list_feature_dimensions": edit.list_feature_dimensions,
        "edit_sketch_points": edit.edit_sketch_points,
        "delete_feature": edit.delete_feature,
        "count_top_level_documents": connect.count_top_level_documents,
        "top_level_documents": connect.top_level_documents,
        "document_budget": connect.document_budget,
        "fully_define_sketch": importlib.import_module("scripts.sw_sketch_quality").fully_define_sketch,
        "set_custom_properties": document_data.set_custom_properties,
        "export_assembly_bom_csv": delivery.export_assembly_bom_csv,
        "pack_and_go": delivery.pack_and_go,
        "run_review": review.run_review,
        "collect_geometry_measurements": review.collect_geometry_measurements,
        "validate_hole_positions": review.validate_hole_positions,
        "drawing_generate_from_spec": drawing.generate_drawing_from_spec,
        "drawing_generate_package": drawing.generate_drawing_package,
        "drawing_export_sheet_to_pdf": drawing.export_sheet_to_pdf,
        "drawing_save_review_previews": review.save_review_previews,
        "drawing_inspect_bmp_preview": review.inspect_bmp_preview,
        "drawing_inspect_structure": drawing.inspect_drawing_structure,
        "drawing_review_artifacts": drawing_review.review_drawing_artifacts,
        "drawing_load_spec": drawing_spec.load_drawing_spec,
        "drawing_validate_spec": drawing_spec.validate_drawing_spec,
        "SW_MATE_COINCIDENT": assembly.SW_MATE_COINCIDENT,
        "SW_MATE_DISTANCE": assembly.SW_MATE_DISTANCE,
        "assembly_add_component": assembly.add_component,
        "assembly_create_math_transform": assembly.create_math_transform,
        "add_concentric_mate_by_cylinders": assembly.add_concentric_mate_by_cylinders,
        "add_mate5_checked": assembly.add_mate5_checked,
        "collect_mate_feature_summary": assembly.collect_mate_feature_summary,
        "find_component_by_name": assembly.find_component_by_name,
        "resolve_component_reference": assembly.resolve_component_reference,
        "get_component_model": assembly.get_component_model,
        "get_component_feature_entity": assembly.get_component_feature_entity,
        "get_components": assembly.get_components,
        "resolve_component": assembly.resolve_component,
        "select_entities_for_mate": assembly.select_entities_for_mate,
        "add_constant_speed_rotary_motor_by_cylinders": motion.add_constant_speed_rotary_motor_by_cylinders,
        "calculate_and_play": motion.calculate_and_play,
        "create_motion_study": motion.create_motion_study,
        "collect_motion_study_summary": motion.collect_motion_study_summary,
        "ensure_motion_type_library": motion.ensure_motion_type_library,
        "validate_motion_studies": motion.validate_motion_studies,
        "create_blind_hole": holes.create_blind_hole,
        "create_through_hole": holes.create_through_hole,
        "create_counterbore_hole": holes.create_counterbore_hole,
        "create_countersink_hole": holes.create_countersink_hole,
        "create_semicircular_slot": holes.create_semicircular_slot,
    }
    globals().update(exports)
    pythoncom = importlib.import_module("pythoncom")
    _automation_loaded = True


mcp = FastMCP(
    "solidworks_mcp",
    instructions=(
        "Local SolidWorks automation over Windows COM. Tools operate on the "
        "currently running SolidWorks desktop session and should be called "
        "serially."
    ),
)

_sw_lock = threading.RLock()

# ---------------------------------------------------------------------------
# 工具执行线程池（issue #65）
# ---------------------------------------------------------------------------
# FastMCP 对非 async 工具直接在事件循环线程里调用，一个工具阻塞就挡住整个服务。
# 这里在注册处统一把同步工具包成 async，函数体放进线程池：
#   * SW 工具池：所有普通工具；SolidWorks 仍靠 _sw_lock 串行，后来者等锁超时后
#     返回 SolidWorksBusyTimeout，不会无限排队。
#   * 诊断池：只给 solidworks_recover / solidworks_health_check，保证它们不会排在
#     被卡住的工具后面（SW 池线程可能全部在等锁或卡在 COM 调用里）。
SW_TOOL_POOL_THREADS = 16
DIAGNOSTIC_POOL_THREADS = 2
DIAGNOSTIC_TOOLS = frozenset({"solidworks_recover", "solidworks_health_check"})


def _pool_thread_init() -> None:
    """池线程启动时各自初始化 COM 套间（STA）；COM 对象只在创建它的线程里用。"""
    try:
        com = pythoncom or importlib.import_module("pythoncom")
        com.CoInitialize()
    except Exception:
        pass  # 非 Windows 或未装 pywin32：诊断工具自己会报缺依赖。


_sw_tool_pool = ThreadPoolExecutor(
    max_workers=SW_TOOL_POOL_THREADS, thread_name_prefix="sw-tool", initializer=_pool_thread_init)
_diagnostic_pool = ThreadPoolExecutor(
    max_workers=DIAGNOSTIC_POOL_THREADS, thread_name_prefix="sw-diag", initializer=_pool_thread_init)


# 当前线程正在执行的工具：name（持锁时写进 _lock_state）、cancelled（请求被取消的 Event）、
# queued_at（提交时刻，排队时间计入锁超时）。
_tool_context = threading.local()


class _ThreadStdout:
    """按线程分派的 sys.stdout 代理。

    ``contextlib.redirect_stdout`` 改的是进程全局 sys.stdout，多线程交错进出会把它永久留在
    stderr（或把别的线程的输出误导走）。代理只对打了标记的线程转到 stderr，其余线程（含 stdio
    传输读 ``sys.stdout.buffer`` 的事件循环线程）原样透传。
    """

    def __init__(self, wrapped):
        self._wrapped = wrapped
        self._local = threading.local()

    def _target(self):
        return sys.stderr if getattr(self._local, "depth", 0) else self._wrapped

    def write(self, text):
        return self._target().write(text)

    def flush(self):
        return self._target().flush()

    def __getattr__(self, name):
        return getattr(self._target(), name)


@contextmanager
def _stdout_to_stderr():
    """当前线程内把 sys.stdout 改写到 stderr，避免 print 污染 stdio 协议；线程安全，可嵌套。"""
    proxy = sys.stdout
    if not isinstance(proxy, _ThreadStdout):
        proxy = _ThreadStdout(sys.stdout)
        sys.stdout = proxy
    proxy._local.depth = getattr(proxy._local, "depth", 0) + 1
    try:
        yield
    finally:
        proxy._local.depth -= 1


def _report_progress(done: int, total: int, message: str) -> None:
    """
    从线程池里的同步工具向客户端发 MCP progress 通知（尽力而为，失败不影响工具）。

    线程池调用带着请求的 contextvars，``mcp.get_context()`` 能取到当前请求；通知是协程，
    用事件循环线程上登记的 loop 线程安全地投递。客户端没带 progressToken 时 report_progress 直接返回。
    """
    loop = getattr(_tool_context, "loop", None)
    if loop is None:
        return
    try:
        ctx = mcp.get_context()
        asyncio.run_coroutine_threadsafe(ctx.report_progress(done, total, message), loop)
    except Exception:
        pass


def _offload_to_pool(fn, tool_name: str):
    """把同步工具函数包成 async：主体在专用线程池里执行，事件循环不被占用。

    functools.wraps 保留名字、签名、注解和 docstring，FastMCP 生成的 schema 与原来一致。
    """
    pool_of = _diagnostic_pool if tool_name in DIAGNOSTIC_TOOLS else _sw_tool_pool

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        cancelled = threading.Event()
        queued_at = time.monotonic()
        loop = asyncio.get_running_loop()

        def call():
            _tool_context.name = tool_name
            _tool_context.cancelled = cancelled
            _tool_context.loop = loop
            _tool_context.queued_at = queued_at
            try:
                with _stdout_to_stderr():
                    return fn(*args, **kwargs)
            finally:
                _tool_context.name = None
                _tool_context.cancelled = None
                _tool_context.loop = None
                _tool_context.queued_at = None

        context = contextvars.copy_context()
        try:
            return await asyncio.get_running_loop().run_in_executor(pool_of, context.run, call)
        except asyncio.CancelledError:
            # 线程里已经在等锁的函数停不下来；告诉它请求已取消，拿到锁后不要再执行。
            cancelled.set()
            raise

    return wrapper


def _install_threaded_tool_registration(app: FastMCP) -> None:
    """包装 app.tool：非 async 的工具自动进线程池，已是 async 的保持不变。

    装饰器仍返回原函数，直接调用 ``solidworks_xxx(params)`` 的同步用法（测试、脚本）不受影响。
    """
    original = app.tool

    def tool(*dargs, **dkwargs):
        register = original(*dargs, **dkwargs)

        def apply(fn):
            if inspect.iscoroutinefunction(fn):
                register(fn)
            else:
                name = dkwargs.get("name") or (dargs[0] if dargs and isinstance(dargs[0], str) else fn.__name__)
                register(_offload_to_pool(fn, name))
            return fn

        return apply

    app.tool = tool


_install_threaded_tool_registration(mcp)

# 单个 SolidWorks 操作的持锁上限。超时意味着上一个操作被模态对话框阻塞，
# 必须让出控制权给调用方，而不是让整个 server 永久挂起。
DEFAULT_LOCK_TIMEOUT_SECONDS = 300.0

# swUserPreferenceIntegerValue_e：文档单位相关偏好项。
SW_UNITS_LINEAR_PREF = 46
SW_UNITS_ANGULAR_PREF = 47
SW_UNITS_DECIMALS_PREF = 48

# swLengthUnit_e / swAngleUnit_e 枚举值。
_LINEAR_UNIT_ENUM = {
    "mm": 0, "cm": 1, "m": 2, "in": 3, "ft": 4, "in_micro": 5, "mil": 6,
}
_LINEAR_UNIT_BY_ENUM = {value: key for key, value in _LINEAR_UNIT_ENUM.items()}
_ANGULAR_UNIT_ENUM = {"deg": 0, "rad": 1}
_ANGULAR_UNIT_BY_ENUM = {value: key for key, value in _ANGULAR_UNIT_ENUM.items()}

# 供超时诊断使用的锁持有者信息。诊断工具把它原样返回给用户，让工程师能判断
# 到底是哪个操作卡住了，而不是只看到一句"超时"。
_lock_state: Dict[str, Any] = {
    "acquired_at": None,
    "thread": None,
    "operation": None,
    "tool": None,  # 持锁的工具名（线程池包装登记），operation 没写时用它说明“谁占着”
    "review_clean_paths": None,  # review_active 开始前干净的已打开文档路径，抢占时区分“重建标脏”和用户修改
}


class ResponseFormat(str, Enum):
    """Tool response format."""

    JSON = "json"
    MARKDOWN = "markdown"


class DocType(str, Enum):
    """Supported SolidWorks document types."""

    PART = "part"
    ASSEMBLY = "assembly"
    DRAWING = "drawing"


class ExportFormat(str, Enum):
    """Supported export formats."""

    STEP = "step"
    STL = "stl"
    IGES = "iges"
    PARASOLID = "parasolid"
    PDF = "pdf"
    DXF = "dxf"


HEADLESS_OPEN_FORMATS = {"cadstudio", "step", "iges", "brep", "stl", "obj", "glb", "dxf", "svg", "pdf", "png"}
DFM_PROCESSES = {"auto", "machining", "sheet_metal", "laser_cutting", "3d_printing", "injection_molding", "injection", "注塑", "CNC", "FDM", "SLA"}
FEA_SOLVERS = {"auto", "calculix", "elmer"}


class BasicPartShape(str, Enum):
    """Low-risk basic part primitives exposed over MCP."""

    CYLINDER = "cylinder"
    BOX = "box"


class AppearanceTarget(str, Enum):
    """Supported appearance targets."""

    DOCUMENT = "document"
    COMPONENT = "component"


class HoleFeatureKind(str, Enum):
    """Supported hole and slot feature kinds."""

    BLIND = "blind"
    THROUGH = "through"
    COUNTERBORE = "counterbore"
    COUNTERSINK = "countersink"
    SEMICIRCULAR_SLOT = "semicircular_slot"


class BaseInput(BaseModel):
    """Common Pydantic config."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class SolidWorksConnectInput(BaseInput):
    """Input for connecting to SolidWorks."""

    visible: bool = Field(default=True, description="Whether a newly started SolidWorks instance should be visible.")
    wait_seconds: int = Field(default=5, ge=0, le=60, description="Seconds to wait after starting SolidWorks.")
    version: Optional[int] = Field(default=None, ge=2010, le=2035, description="Optional target SolidWorks year; reject a different connected version.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRestartInput(BaseInput):
    """Input for killing and restarting SolidWorks."""

    confirm: bool = Field(default=False, description="Must be true: restart force-kills SLDWORKS.exe and loses unsaved changes.")
    force: bool = Field(default=False, description="Restart even when open documents have unsaved changes, or when the open documents cannot be read (COM unreachable) so unsaved changes cannot be ruled out.")
    start_timeout_seconds: Optional[float] = Field(
        default=None, gt=0.0, le=600.0,
        description="Seconds to wait for the new instance to register with COM; default SW_MCP_RESTART_TIMEOUT or 120.",
    )
    lock_timeout_seconds: Optional[float] = Field(
        default=None, ge=0.0, le=600.0,
        description="Seconds to wait for the SolidWorks lock. With force=true the default is SW_MCP_RESTART_LOCK_TIMEOUT or 60; "
                    "if the lock is still held, SLDWORKS.exe is killed without it (preempt). Without force the default is the normal lock timeout.",
    )
    release_wait_seconds: float = Field(
        default=30.0, ge=1.0, le=300.0,
        description="Preempt only: seconds to wait for the stuck request to release the lock after the kill, before reporting it still running.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksApiLookupInput(BaseInput):
    """Input for version-specific API evidence lookup and optional setup."""

    interface: Optional[str] = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    member: Optional[str] = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    task: Optional[str] = Field(default=None, min_length=1, max_length=10000, description="Natural-language task, processed locally to identify API candidates.")
    version: Optional[int] = Field(default=None, ge=2010, le=2035, description="Target SolidWorks year; otherwise identify the current instance or unique installation.")
    process_id: Optional[int] = Field(default=None, gt=0, description="Optional target running SolidWorks process ID.")
    name_filter: Optional[str] = Field(default=None, min_length=1, max_length=128, description="Only with interface (no member): keep members whose name contains this text.")
    offline: bool = Field(default=False, strict=True, description="Do not access the network; local help and previously retrieved document cache may still be used.")
    parallel_fallback: bool = Field(default=True, strict=True, description="Use anonymous Parallel MCP when direct retrieval fails and no cached document is available.")
    auto_install: bool = Field(default=True, strict=True, description="Automatically install missing lookup dependencies and recover verified local API Help when online.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @model_validator(mode="after")
    def validate_lookup_request(self):
        if bool(self.task) == bool(self.interface or self.member) or (not self.task and not self.interface):
            raise ValueError("Provide either task, or interface (optionally with member).")
        if self.name_filter and not (self.interface and not self.member):
            raise ValueError("name_filter only applies when interface is given without member.")
        return self


class CadStudioBackendRouteInput(BaseInput):
    """Input for resolving a language/runtime backend from the capability matrix."""

    operation_id: str = Field(..., min_length=1, max_length=160)
    available_backends: list[str] = Field(default_factory=list, max_length=50)
    available_requirements: list[str] = Field(default_factory=list, max_length=50)
    solidworks_revision: Optional[str] = Field(default=None, max_length=40)
    exact_api: bool = Field(default=False)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class CadStudioOpenFormatInput(BaseInput):
    """Input for no-CAD open-format export from a NeutralCadDocument."""

    input_path: str = Field(..., min_length=1, description="Absolute .cadstudio.json NeutralCadDocument path.")
    output_dir: str = Field(..., min_length=1, description="Absolute output directory for open-format artifacts.")
    formats: list[str] = Field(default_factory=lambda: ["cadstudio", "step", "iges", "brep", "stl", "obj", "glb", "dxf", "svg", "pdf", "png"], min_length=1, max_length=12)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"Input must be an existing .cadstudio.json file: {value}")
        return value

    @field_validator("formats")
    @classmethod
    def formats_must_be_whitelisted(cls, values: list[str]) -> list[str]:
        normalized = [value.lower().lstrip(".") for value in values]
        unsupported = [value for value in normalized if value not in HEADLESS_OPEN_FORMATS]
        if unsupported:
            raise ValueError("Unsupported open formats: " + ", ".join(unsupported))
        return normalized


class CadStudioDxfPreviewInput(BaseInput):
    """Input for read-only DXF to PreviewScene conversion."""

    source_path: str = Field(..., min_length=1, description="Absolute existing DXF path.")
    output_path: str = Field(..., min_length=1, description="Absolute non-existing .scene.json output path.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("source_path")
    @classmethod
    def source_must_be_existing_dxf(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".dxf" or not path.is_file():
            raise ValueError(f"Source must be an existing DXF file: {value}")
        return value

    @field_validator("output_path")
    @classmethod
    def output_must_be_new_scene_json(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if not path.name.lower().endswith(".scene.json"):
            raise ValueError("Output must use the .scene.json suffix")
        if path.exists():
            raise ValueError(f"Refusing to overwrite existing PreviewScene: {path.name}")
        return value


class CadStudioDrcReviewInput(BaseInput):
    """中性文档设计规则检查；报告会写入新文件。"""

    input_path: str = Field(..., min_length=1, description="Existing NeutralCadDocument JSON file.")
    output_path: str = Field(..., min_length=1, description="JSON report path; existing files are never overwritten.")
    profile_paths: list[str] = Field(default_factory=list, max_length=8)
    rule_packs: list[str] = Field(default_factory=list, max_length=8)
    baseline_path: Optional[str] = Field(default=None, description="Optional prior DRC report JSON.")
    regression_gate: bool = Field(default=False, description="Compare findings to the supplied baseline.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)

    @field_validator("input_path", "output_path")
    @classmethod
    def json_path(cls, value: str) -> str:
        if Path(os.path.expandvars(value)).expanduser().suffix.lower() != ".json":
            raise ValueError("Path must refer to a JSON file")
        return value


class CadStudioDfmReviewInput(BaseInput):
    """Input for NeutralCadDocument DFM review."""

    input_path: str = Field(..., min_length=1, description="Absolute .cadstudio.json NeutralCadDocument path.")
    output_path: str = Field(..., min_length=1, description="Absolute JSON report path; existing files are versioned instead of overwritten.")
    process: str = Field(default="auto", description="auto, machining, sheet_metal, laser_cutting, 3d_printing, CNC, FDM, or SLA.")
    profile_paths: list[str] = Field(default_factory=list, max_length=8, description="Optional DFM profile JSON paths; merged as supplier capability intersection.")
    brep_evidence_path: Optional[str] = Field(default=None, description="Optional SolidWorks/OCCT B-Rep evidence JSON path.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"Input must be an existing .cadstudio.json file: {value}")
        return value

    @field_validator("output_path")
    @classmethod
    def output_path_must_be_json(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json":
            raise ValueError(f"Output must be a JSON report path: {value}")
        return value

    @field_validator("process")
    @classmethod
    def process_must_be_whitelisted(cls, value: str) -> str:
        if value not in DFM_PROCESSES:
            raise ValueError("Unsupported DFM process: " + value)
        return value

    @field_validator("profile_paths")
    @classmethod
    def profile_paths_must_exist(cls, values: list[str]) -> list[str]:
        missing = [value for value in values if not Path(os.path.expandvars(value)).expanduser().is_file()]
        if missing:
            raise ValueError("DFM profile files do not exist: " + ", ".join(missing[:5]))
        return values

    @field_validator("brep_evidence_path")
    @classmethod
    def brep_evidence_must_exist(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"B-Rep evidence must be an existing JSON file: {value}")
        return value


class CadStudioRoutingReviewInput(BaseInput):
    """Input for neutral Routing review."""

    input_path: str = Field(..., min_length=1, description="Absolute Routing JSON path.")
    output_path: str = Field(..., min_length=1, description="Absolute JSON report path; existing files are versioned instead of overwritten.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"Routing input must be an existing JSON file: {value}")
        return value

    @field_validator("output_path")
    @classmethod
    def output_path_must_be_json(cls, value: str) -> str:
        if Path(os.path.expandvars(value)).expanduser().suffix.lower() != ".json":
            raise ValueError(f"Output must be a JSON report path: {value}")
        return value


class CadStudioRoutingPreflightInput(BaseInput):
    """Input for SolidWorks Routing preflight."""

    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class CadStudioFeaPreflightInput(BaseInput):
    """Input for open solver FEA preflight."""

    solver: str = Field(default="auto", description="auto, calculix, or elmer.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("solver")
    @classmethod
    def solver_must_be_whitelisted(cls, value: str) -> str:
        if value not in FEA_SOLVERS:
            raise ValueError("Unsupported FEA solver: " + value)
        return value


class CadStudioFeaPrepareInput(BaseInput):
    """Input for preparing a whitelisted CalculiX FEA deck."""

    input_path: str = Field(..., min_length=1, description="Absolute FEA 1.0 request JSON path.")
    output_dir: str = Field(..., min_length=1, description="Output directory for versioned CalculiX .inp artifacts.")
    solver: str = Field(default="auto", description="auto, calculix, or elmer.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"FEA input must be an existing JSON file: {value}")
        return value

    @field_validator("solver")
    @classmethod
    def solver_must_be_whitelisted(cls, value: str) -> str:
        if value not in FEA_SOLVERS:
            raise ValueError("Unsupported FEA solver: " + value)
        return value


class CadStudioFeaRunInput(BaseInput):
    """Input for running an approved local FEA solver."""

    input_path: str = Field(..., min_length=1, description="Absolute FEA 1.0 request JSON path.")
    output_dir: str = Field(..., min_length=1, description="Output directory for versioned solver artifacts.")
    timeout_seconds: int = Field(default=600, ge=1, le=86400, description="Solver timeout in seconds.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"FEA input must be an existing JSON file: {value}")
        return value


class CadStudioFeaConvergenceInput(BaseInput):
    """Input for running a whitelisted CalculiX mesh convergence sequence."""

    input_path: str = Field(..., min_length=1, description="Absolute FEA convergence 1.0 request JSON path.")
    output_dir: str = Field(..., min_length=1, description="Output directory for versioned convergence artifacts.")
    timeout_seconds_per_case: int = Field(default=600, ge=1, le=86400, description="Timeout for each mesh case.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"FEA convergence input must be an existing JSON file: {value}")
        return value


class CadStudioAdvancedGeometryInput(BaseInput):
    """Input for advanced surface/mold plan preflight."""

    input_path: str = Field(..., min_length=1, description="Absolute advanced geometry plan JSON path.")
    output_path: str = Field(..., min_length=1, description="Absolute JSON report path; existing files are versioned instead of overwritten.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"Advanced geometry input must be an existing JSON file: {value}")
        return value

    @field_validator("output_path")
    @classmethod
    def output_path_must_be_json(cls, value: str) -> str:
        if Path(os.path.expandvars(value)).expanduser().suffix.lower() != ".json":
            raise ValueError(f"Output must be a JSON report path: {value}")
        return value


class CadStudioOcpLoftInput(BaseInput):
    """Input for creating a restricted OCP parametric loft."""

    input_path: str = Field(..., min_length=1, description="Absolute OCP Loft 1.0 JSON request path.")
    output_dir: str = Field(..., min_length=1, description="Output directory for versioned STEP/BREP/STL artifacts.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"OCP Loft input must be an existing JSON file: {value}")
        return value


class CadStudioOcpSurfaceInput(BaseInput):
    """Input for restricted OCP smooth loft, sweep, knit, or thicken."""

    input_path: str = Field(..., min_length=1, description="Absolute OCP advanced surface 1.0 JSON request path.")
    output_dir: str = Field(..., min_length=1, description="Output directory for versioned STEP/BREP/STL artifacts.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("input_path")
    @classmethod
    def input_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"OCP surface input must be an existing JSON file: {value}")
        return value


class SolidWorksHealthCheckInput(BaseInput):
    """Input for checking the local SolidWorks automation environment."""

    start_solidworks: bool = Field(default=False, description="Start/connect SolidWorks for a live COM check.")
    check_motion_type_library: bool = Field(default=True, description="Check for swmotionstudy.tlb availability.")
    lock_timeout_seconds: float = Field(
        default=3.0, gt=0.0, le=120.0,
        description=("Only for start_solidworks: seconds to wait for the SolidWorks operation lock. If another "
                     "operation holds it, return quickly with the holder instead of queueing."),
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksSketchOnPlaneInput(BaseInput):
    """Input for sketching on a plane and creating a boss extrude."""

    plane_name: str = Field(
        default="Front Plane",
        description="Sketch plane, English or Chinese name; also an existing reference plane name from solidworks_create_ref_plane.",
    )
    face_point_mm: Optional[tuple[float, float, float]] = Field(
        default=None,
        description="Sketch on the planar face containing this model-space point (mm) instead of plane_name. "
                    "Do not combine with plane_name. The profile is centered on this point unless a center is given. "
                    "On a face, unless direction is given, a boss grows outward and a cut goes into the material.",
    )
    center_model_mm: Optional[tuple[float, float, float]] = Field(
        default=None,
        description="Profile center as a model-space point (mm), projected onto the sketch plane along its normal. "
                    "Use instead of center_x_mm/center_y_mm on reference planes and faces, whose sketch X/Y axes are "
                    "chosen by SolidWorks; circle and slot positions are read back from the built feature.",
    )
    corner2_model_mm: Optional[tuple[float, float, float]] = Field(
        default=None, description="Corner rectangle second corner as a model-space point (mm); replaces corner_x2_mm/corner_y2_mm.")
    slot_end_model_mm: Optional[tuple[float, float, float]] = Field(
        default=None, description="Slot end as a model-space point (mm); replaces slot_end_x_mm/slot_end_y_mm.")
    shape: Literal["circle", "rectangle", "corner_rectangle", "slot", "polygon"] = Field(
        default="circle", description="Profile shape to draw."
    )
    center_x_mm: float = Field(default=0.0, description="Profile center X in sketch coordinates (the sketch's own X axis), mm.")
    center_y_mm: float = Field(default=0.0, description="Profile center Y in sketch coordinates (the sketch's own Y axis), mm.")
    radius_mm: Optional[float] = Field(default=None, gt=0.0, le=2500.0, description="Circle radius, mm; for shape='slot' the slot half-width (slot width = 2 * radius_mm).")
    width_mm: Optional[float] = Field(default=None, gt=0.0, le=5000.0, description="Rectangle width, mm.")
    height_mm: Optional[float] = Field(default=None, gt=0.0, le=5000.0, description="Rectangle height, mm.")
    corner_x2_mm: Optional[float] = Field(default=None, description="Corner rectangle second corner X, mm.")
    corner_y2_mm: Optional[float] = Field(default=None, description="Corner rectangle second corner Y, mm.")
    slot_end_x_mm: Optional[float] = Field(default=None, description="Slot end X in sketch coordinates, mm.")
    slot_end_y_mm: Optional[float] = Field(default=None, description="Slot end Y in sketch coordinates, mm.")
    sides: int = Field(default=6, ge=3, le=64, description="Polygon side count.")
    depth_mm: float = Field(..., gt=0.0, le=5000.0, description="Extrude depth, mm.")
    midplane: bool = Field(default=False, description="Extrude symmetrically about the sketch plane.")
    cut: bool = Field(default=False, description="Create a cut instead of a boss.")
    direction: bool = Field(default=True, description="Extrude direction flag. Set false when cutting a boss built toward -Z.")
    flip: bool = Field(default=False, description="Flip the cut direction.")
    fully_define: bool = Field(
        default=False,
        description="Fully define the sketch and return its driving dimension names for later in-place edits.",
    )
    feature_name: Optional[str] = Field(default=None, max_length=120)
    named_dimensions: Optional[dict[str, str]] = Field(
        default=None,
        description="Add driving dimensions with your own names so they can be changed later with "
                    "solidworks_update_dimension, e.g. {\"width\": \"W\", \"height\": \"H\", \"depth\": \"T\"}. "
                    "Keys: width, height (rectangle, corner_rectangle), diameter (circle), depth (any shape, the "
                    "extrude depth). Names must not contain '@'. The result's named_dimensions gives each full "
                    "name to pass to update_dimension (e.g. W@Sketch3); driving=false means SolidWorks made it a "
                    "driven (read-only) dimension because it conflicts with existing constraints.",
    )
    fail_on_no_volume_change: bool = Field(
        default=False,
        description="Boss only: when the part volume does not grow (the boss sits entirely inside existing "
                    "material), return an error and delete the new feature instead of returning a warning.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksExtrudeSketchInput(BaseInput):
    """Input for extruding an existing sketch, used by local feature repair."""

    sketch_name: str = Field(..., min_length=1, max_length=240, description="Existing sketch feature name, e.g. 草图2.")
    depth_mm: float = Field(default=0.0, ge=0.0, le=5000.0, description="Depth in mm; 0 means through-all for a cut.")
    cut: bool = Field(default=False, description="Create a cut instead of a boss.")
    midplane: bool = Field(default=False, description="Extrude symmetrically about the sketch plane.")
    direction: bool = Field(default=True, description="Extrude direction flag passed to the native helper.")
    flip: bool = Field(default=False, description="Flip the cut direction.")
    component: str = Field(
        default="",
        max_length=512,
        description="Optional component name or path inside the active assembly.",
    )
    fail_on_no_volume_change: bool = Field(
        default=False,
        description="Boss only: when the part volume does not grow (the boss sits entirely inside existing "
                    "material), return an error and delete the new feature instead of returning a warning.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRevolveInput(BaseInput):
    """Revolve a profile. Ineffective cuts fail by default, bosses only warn."""

    cut: bool = Field(False, description="Remove material instead of creating a boss.")
    reverse_direction: bool = Field(False, description="Reverse the direction of revolution.")
    fail_on_no_volume_change: Optional[bool] = Field(
        None, description="Roll back ineffective features. Defaults to true for cuts and false for bosses."
    )

    sketch_name: str = Field(..., min_length=1, description="Profile sketch name.")
    angle_deg: float = Field(default=360.0, gt=0.0, le=360.0, description="Revolve angle, degrees.")
    axis_sketch_name: Optional[str] = Field(default=None, max_length=240, description="Optional axis sketch name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksFilletInput(BaseInput):
    """Input for a constant-radius fillet on semantically selected edges."""

    radius_mm: float = Field(..., gt=0.0, le=2500.0, description="Fillet radius, mm.")
    axis: Literal["x", "y", "z", "vertical", "all"] = Field(
        default="z", description="Only fillet edges parallel to this axis. 'all' skips direction filtering."
    )
    min_length_mm: Optional[float] = Field(default=None, gt=0.0, description="Only edges at least this long, mm.")
    max_length_mm: Optional[float] = Field(default=None, gt=0.0, description="Only edges at most this long, mm.")
    convex_only: bool = Field(default=False, description="Only convex edges (outer corners).")
    concave_only: bool = Field(default=False, description="Only concave edges (inner corners).")
    dry_run: bool = Field(
        default=False,
        description="Only report which edges match; do not create the fillet. Use this to verify edge selection first.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksChamferInput(BaseInput):
    """Input for a chamfer on semantically selected edges."""

    distance_mm: float = Field(..., gt=0.0, le=2500.0, description="Chamfer distance, mm.")
    angle_deg: float = Field(default=45.0, gt=0.0, lt=90.0, description="Chamfer angle, degrees.")
    axis: Literal["x", "y", "z", "vertical", "all"] = Field(default="all", description="Edge direction filter.")
    convex_only: bool = Field(default=False)
    concave_only: bool = Field(default=False)
    dry_run: bool = Field(default=False, description="Only report matching edges; do not create the chamfer.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksShellInput(BaseInput):
    """Input for a shell feature."""

    thickness_mm: float = Field(..., gt=0.0, le=2500.0, description="Wall thickness, mm.")
    face_to_remove: Optional[str] = Field(
        default=None, max_length=240, description="Name of the face to remove (open face). Omit for a closed shell."
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksPatternInput(BaseInput):
    """Input for a linear or circular pattern of an existing feature."""

    feature_name: str = Field(..., min_length=1, max_length=240, description="Name of the feature to pattern.")
    pattern_type: Literal["linear", "circular"] = Field(default="linear")
    count: int = Field(default=2, ge=2, le=1000, description="Total instance count including the seed.")
    spacing_mm: float = Field(default=10.0, gt=0.0, description="Linear spacing between instances, mm.")
    direction: Literal["x", "y", "z"] = Field(default="x", description="Linear pattern direction.")
    axis_name: Optional[str] = Field(
        default=None, max_length=240, description="Circular pattern axis: a reference axis name or edge."
    )
    angle_deg: float = Field(default=360.0, gt=0.0, le=360.0, description="Circular pattern total angle, degrees.")
    equal_spacing: bool = Field(default=True, description="Circular pattern equal spacing.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksMirrorInput(BaseInput):
    """Input for mirroring a feature about a plane."""

    feature_name: str = Field(..., min_length=1, max_length=240, description="Feature to mirror.")
    mirror_plane_name: str = Field(default="Right Plane", max_length=240, description="Mirror plane name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksEdgeInspectionInput(BaseInput):
    """Input for listing model edges with optional geometric filters."""

    axis: Literal["x", "y", "z", "vertical", "all"] = Field(default="all")
    circular: Optional[bool] = Field(default=None, description="True = only circular edges, False = only straight.")
    diameter_mm: Optional[float] = Field(default=None, gt=0.0, description="Filter circular edges by diameter, mm.")
    diameter_tolerance_mm: float = Field(default=0.05, ge=0.0, le=10.0)
    min_length_mm: Optional[float] = Field(default=None, gt=0.0)
    max_length_mm: Optional[float] = Field(default=None, gt=0.0)
    limit: int = Field(default=100, ge=1, le=2000, description="Maximum edges to return per page.")
    offset: int = Field(default=0, ge=0, description="Skip this many matched edges (pagination; use next_offset).")
    scan_from: int = Field(
        default=0, ge=0,
        description="Start scanning at this edge index (use next_scan_from after a partial result, with offset=0).",
    )
    bbox_filter: Optional[List[float]] = Field(
        default=None, min_length=6, max_length=6,
        description="Model-space box in mm [xmin,ymin,zmin,xmax,ymax,zmax]; keep edges whose bounding box intersects it (long edges and arcs passing through count).",
    )
    face_filter: Optional[Literal["planar", "cylindrical", "conical", "spherical", "toroidal"]] = Field(
        default=None, description="Keep only edges adjacent to a face of this surface type.",
    )
    timeout_s: float = Field(
        default=240.0, gt=0.0, le=3600.0,
        description="Server-side scan budget in seconds; on expiry return the part scanned so far with partial=true.",
    )
    max_unfiltered_edges: int = Field(
        default=1000, ge=1,
        description="With no filter and more edges than this, return only a summary instead of describing every edge.",
    )
    include_convexity: bool = Field(
        default=True, description="Compute convex/concave for each edge. Costs extra B-Rep reads."
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksMassPropertiesInput(BaseInput):
    """Input for reading mass properties of the active document."""

    density_kg_m3: Optional[float] = Field(
        default=None, gt=0.0, le=30000.0,
        description="Override material density. Omit to use the material assigned in the document.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksBoundingBoxInput(BaseInput):
    """Input for reading the active document bounding box."""

    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksInterferenceInput(BaseInput):
    """Input for running interference detection on the active assembly."""

    treat_subassemblies_as_components: bool = Field(default=False)
    treat_coincidence_as_interference: bool = Field(
        default=False,
        description="Off by default: mating faces of bolted joints are coincident and would flood the report.",
    )
    summary_only: Optional[bool] = Field(
        default=None,
        description="true=only count + top pairs by volume; false=item list; omitted=summary automatically when many pairs.")
    limit: Optional[int] = Field(default=None, ge=1, le=2000, description="Page size for the interference pair list.")
    offset: Optional[int] = Field(default=None, ge=0, description="Start index (use next_offset from the previous page).")
    name_filter: str = Field(default="", max_length=240, description="Case-insensitive substring of a component name/path in the pair.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksUnitsInput(BaseInput):
    """Input for reading or setting document units."""

    linear_unit: Optional[str] = Field(
        default=None, pattern="^(mm|cm|m|in|ft|in_micro|mil)$",
        description="Set the linear unit. Omit to only read current units.",
    )
    angular_unit: Optional[str] = Field(
        default=None, pattern="^(deg|rad)$", description="Set the angular unit."
    )
    decimals: Optional[int] = Field(default=None, ge=0, le=8, description="Decimal places for display.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class DesignSpecValidateInput(BaseInput):
    """Input for validating a design spec file without building anything."""

    spec_path: str = Field(..., min_length=1, description="Absolute path to a design spec .json file.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class DesignSpecBuildInput(BaseInput):
    """Input for building a part from a design spec."""

    spec_path: str = Field(..., min_length=1, description="Absolute path to a design spec .json file.")
    output_path: Optional[str] = Field(
        default=None, description="Absolute .SLDPRT save path. Omit to leave the document unsaved."
    )
    template_path: Optional[str] = Field(default=None, description="Optional part template path.")
    apply_fillets: bool = Field(default=True, description="Apply the fillets section.")
    verify_geometry: bool = Field(default=True, description="Read back geometry and compare against the verify section.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRecoverInput(BaseInput):
    """Input for diagnosing and recovering a blocked SolidWorks session."""

    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")
    dismiss_dialogs: bool = Field(
        default=False,
        description=(
            "Send WM_CLOSE to detected SolidWorks modal dialogs. Off by default because "
            "dismissing a template/overwrite prompt can discard unsaved user changes."
        ),
    )
    probe_timeout_seconds: float = Field(
        default=15.0, gt=0.0, le=120.0,
        description="Seconds to wait for the operation lock while probing COM responsiveness.",
    )


class SolidWorksNewDocumentInput(BaseInput):
    """Input for creating a new document."""

    doc_type: DocType = Field(default=DocType.PART, description="Document type to create.")
    template_path: Optional[str] = Field(default=None, description="Optional explicit SolidWorks template path.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksCreateBasicPartInput(BaseInput):
    """Input for creating a simple box or cylinder part."""

    shape: BasicPartShape = Field(default=BasicPartShape.CYLINDER, description="Part primitive to create.")
    output_path: Optional[str] = Field(default=None, description="Optional absolute .SLDPRT Save As path.")
    plane_name: str = Field(default="Front Plane", min_length=1, description="Sketch plane name, English or Chinese.")
    width_mm: float = Field(default=80.0, gt=0.0, le=5000.0, description="Box width in mm.")
    height_mm: float = Field(default=60.0, gt=0.0, le=5000.0, description="Box height in mm.")
    radius_mm: float = Field(default=25.0, gt=0.0, le=2500.0, description="Cylinder radius in mm.")
    depth_mm: float = Field(default=50.0, gt=0.0, le=5000.0, description="Extrusion depth in mm.")
    color: Optional[str] = Field(default=None, description="Optional document appearance color, e.g. #BFC4C8.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksOpenDocumentInput(BaseInput):
    """Input for opening an existing document."""

    path: str = Field(..., min_length=1, description="Absolute path to .SLDPRT/.SLDASM/.SLDDRW or importable file.")
    read_only: bool = Field(default=False, description="Open document read-only.")
    silent: bool = Field(default=True, description="Use SolidWorks silent open option.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("path")
    @classmethod
    def path_must_exist(cls, value: str) -> str:
        if not Path(os.path.expandvars(value)).expanduser().exists():
            raise ValueError(f"File does not exist: {value}")
        return value


class SolidWorksListDocumentsInput(BaseInput):
    """Input for listing open documents."""

    summary_only: Optional[bool] = Field(default=None, description="true=only counts and titles.")
    detail: bool = Field(default=False, description="true=full fields per document (type, read_only, top_level, active...).")
    limit: Optional[int] = Field(default=None, ge=1, le=2000, description="Page size (default 50 once paging applies).")
    offset: Optional[int] = Field(default=None, ge=0, description="Start index (use next_offset from the previous page).")
    name_filter: str = Field(default="", max_length=240, description="Case-insensitive substring of title or path.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksActivateDocumentInput(BaseInput):
    """Input for bringing an open document to the foreground."""

    path: str = Field(..., min_length=1, description="Absolute path of the open document, or just its file name (case-insensitive) when exactly one open document has that name.")
    open_if_needed: bool = Field(default=False, description="Open the document first if it is not already open.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRebuildCheckInput(BaseInput):
    """Rebuild in memory and optionally save dirty documents."""

    save_dirty: bool = Field(False, description="Back up and save matching dirty session documents including prior edits.")
    backup_dir: Optional[str] = Field(None, description="Defaults to _rebuild_backup_<timestamp> beside the active file.")
    check_geometry: bool = Field(True, description="Compare active part volume and bounds or assembly transforms and candidate part shapes. Protection covers this rebuild only.")
    allow_save_on_geometry_change: bool = False
    only_paths: Optional[list[str]] = Field(None, description="Exact paths allowed to save. Empty list saves nothing.")
    response_format: ResponseFormat = ResponseFormat.JSON


class SolidWorksSaveDocumentInput(BaseInput):
    """Input for saving the active document."""

    path: Optional[str] = Field(default=None, description="Optional Save As path. Omit to save current document.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksCloseDocumentsInput(BaseInput):
    """Input for closing SolidWorks documents."""

    paths: list[str] = Field(
        default_factory=list, max_length=50,
        description="Documents to close: full path, or bare file name (case-insensitive) when it matches exactly one open document. Only these are closed, without activating them.",
    )
    pathless_titles: list[str] = Field(
        default_factory=list, max_length=50,
        description="Titles (as in solidworks_list_documents) of documents that have NO path (imported or new, never saved). Closes only path-less documents, never a same-titled file on disk; unsaved content is discarded. Cannot be combined with paths, close_all or save_changes.",
    )
    close_all: bool = Field(default=False, description="Close all documents when true; otherwise close active document.")
    save_changes: bool = Field(default=False, description="Save changed documents before closing (applies to paths, the active document and close_all; an assembly is saved together with its changed components); false discards changes.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @model_validator(mode="after")
    def _paths_exclude_close_all(self):
        if self.paths and self.close_all:
            raise ValueError("paths 与 close_all 不能同时使用")
        if self.pathless_titles and (self.paths or self.close_all or self.save_changes):
            raise ValueError("pathless_titles 不能与 paths、close_all、save_changes 同时使用")
        return self


class SolidWorksAddComponentInput(BaseInput):
    """Input for adding a component to the active assembly."""

    path: str = Field(..., min_length=1, description="Absolute path to .SLDPRT or .SLDASM component.")
    x_mm: float = Field(default=0.0, description=(
        "Insertion X in mm. Without rot3x3 this is where AddComponent5 puts the part's bounding-box center; "
        "with rot3x3 it is the part ORIGIN in assembly coords (for origin placement without rotation, pass identity rot3x3)."))
    y_mm: float = Field(default=0.0, description="Insertion Y in mm (same meaning as x_mm).")
    z_mm: float = Field(default=0.0, description="Insertion Z in mm (same meaning as x_mm).")
    config_name: str = Field(default="", description="Optional component configuration name.")
    fix_component: bool = Field(default=False, description=(
        "Fix the inserted component. False means 'do not fix additionally': a component SolidWorks already "
        "fixed on insertion (e.g. the first one) stays fixed."))
    rot3x3: Optional[list[float]] = Field(
        default=None, min_length=9, max_length=9,
        description=(
            "Optional rotation, same convention as list_components rot3x3 (SolidWorks ArrayData[0:9], "
            "row i = component axis i in assembly coords). Must be orthonormal with determinant +1 "
            "(1e-6) - give exact values, rounded ones like 0.7071 are rejected BEFORE insertion. When given, "
            "x/y/z_mm is the part ORIGIN in assembly coords (not the bbox center): the transform is set "
            "explicitly after insertion and read back (1e-3 mm, 1e-6); on failure the inserted component is "
            "deleted. Omitted = old behavior (AddComponent5 position, no explicit transform)."))
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("path")
    @classmethod
    def component_path_must_exist(cls, value: str) -> str:
        if not Path(os.path.expandvars(value)).expanduser().exists():
            raise ValueError(f"File does not exist: {value}")
        return value

    @field_validator("rot3x3")
    @classmethod
    def rotation_must_be_proper(cls, value):
        if value is not None:
            sw_component_state.validate_rotation(value)  # 插入前拒绝，避免留下半成品组件
        return value


class SolidWorksSetComponentFixedInput(BaseInput):
    """Input for fixing or floating a component in the active assembly."""

    component_keyword: str = Field(..., min_length=1, description="Keyword in the component name.")
    fixed: bool = Field(default=True, description="True=fix component, False=float component.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksListComponentsInput(BaseInput):
    """Input for listing assembly components with state and position."""

    assembly_path: Optional[str] = Field(
        default=None, max_length=1024,
        description="Absolute path of an already-open assembly; omitted = active document (never activates).")
    name_filter: str = Field(default="", max_length=240, description="Case-insensitive substring of component name.")
    recursive: bool = Field(default=False, description="Include components inside sub-assemblies.")
    limit: Optional[int] = Field(default=None, ge=1, le=2000, description="Page size (default 200 when listing details); extra marks truncated=true.")
    offset: Optional[int] = Field(default=None, ge=0, description="Start index (use next_offset from the previous page).")
    summary_only: Optional[bool] = Field(
        default=None,
        description="true=counts only (total, by file, hidden/suppressed); false=details; omitted=summary automatically when many components.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksGetSelectionInput(BaseInput):
    """Input for reading the current selection."""

    max_items: int = Field(default=50, ge=1, le=500, description="Max selected items returned; extra marks truncated=true.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksSetComponentStateInput(BaseInput):
    """Input for changing hidden / suppressed / transform of one assembly component."""

    assembly_path: Optional[str] = Field(
        default=None, max_length=1024,
        description="Absolute path of an already-open assembly; omitted = active document (never activates).")
    component: str = Field(..., min_length=1, max_length=512, description="Exact component name, e.g. Part-1<1>.")
    hidden: Optional[bool] = Field(default=None, description="True=hide, False=show.")
    suppressed: Optional[bool] = Field(default=None, description="True=suppress, False=resolve.")
    xyz_mm: Optional[list[float]] = Field(default=None, min_length=3, max_length=3, description="New translation in mm.")
    delta_mm: Optional[list[float]] = Field(
        default=None, min_length=3, max_length=3,
        description="Translate by this offset (mm) from the current position. Mutually exclusive with xyz_mm; may be combined with rot3x3 (rotation = rot3x3 absolute about the component origin, translation = current + delta).")
    keep_fixed: bool = Field(
        default=True,
        description="Fixed component: unfix, move, then fix again (True, default). False leaves it floating after the move.")
    rot3x3: Optional[list[float]] = Field(
        default=None, min_length=9, max_length=9,
        description="Same convention as list_components rot3x3 (SolidWorks ArrayData[0:9], row i = component axis i in assembly coords; transpose of the usual column-vector R). Omitted = keep current. Read back with 1e-6 tolerance, give exact values.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @model_validator(mode="after")
    def _need_a_change(self):
        if self.delta_mm is not None and self.xyz_mm is not None:
            raise ValueError("delta_mm 与 xyz_mm 不能同时给。")
        if (self.hidden is None and self.suppressed is None
                and self.xyz_mm is None and self.delta_mm is None):
            raise ValueError("hidden / suppressed / xyz_mm / delta_mm 至少给一个。")
        if self.rot3x3 is not None and self.xyz_mm is None and self.delta_mm is None:
            raise ValueError("rot3x3 需要同时给 xyz_mm 或 delta_mm。")
        return self


class SolidWorksClearancePose(BaseModel):
    """One pose of the moved component: either matrix4x4, or xyz_mm with optional rot3x3."""

    model_config = ConfigDict(extra="forbid")

    xyz_mm: Optional[list[float]] = Field(default=None, min_length=3, max_length=3, description="Component origin in assembly coords, mm.")
    rot3x3: Optional[list[float]] = Field(
        default=None, min_length=9, max_length=9,
        description="Same convention as solidworks_add_component rot3x3 (row i = component axis i in assembly coords). Omitted = keep the current rotation. Give exact values (orthogonal within 1e-6).")
    matrix4x4: Optional[list[list[float]]] = Field(
        default=None, min_length=4, max_length=4,
        description="Alternative to xyz_mm/rot3x3: usual column-vector 4x4 [R | t; 0 0 0 1], t in mm. Converted to the SolidWorks row convention internally.")


class SolidWorksMeasureClearanceInput(BaseInput):
    """Input for the shortest distance between two groups of assembly components."""

    group_a: list[str] = Field(..., min_length=1, max_length=50, description="Exact component names (as in list_components), group A; subassemblies expand to unsuppressed parts.")
    group_b: list[str] = Field(..., min_length=1, max_length=50, description="Exact component names, group B. Must not share components with group A; subassemblies expand to unsuppressed parts.")
    bodies_a: Optional[list[str]] = Field(default=None, max_length=100, description="Optional: only measure group A bodies with these names (default all solid bodies).")
    bodies_b: Optional[list[str]] = Field(default=None, max_length=100, description="Optional: same for group B.")
    pose_component: Optional[str] = Field(default=None, max_length=512, description="With poses: the TOP-LEVEL component (a group_a component or a group_b subassembly) to move. Nested sub-assembly components are rejected.")
    poses: Optional[list[SolidWorksClearancePose]] = Field(
        default=None, min_length=1, max_length=500,
        description="Optional batch: set pose_component to each pose in turn and measure. The original transform is restored afterwards (read back). The document is never saved but may be marked modified.")
    assembly_path: Optional[str] = Field(
        default=None, max_length=1024,
        description="Absolute path of an already-open assembly; omitted = active document (never activates).")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @model_validator(mode="after")
    def _pose_pair(self):
        if bool(self.poses) != bool(self.pose_component):
            raise ValueError("poses 与 pose_component 需要同时给。")
        return self


class SolidWorksImportStepIntoActiveInput(BaseInput):
    """Input for importing a STEP file into the active part or assembly."""

    step_path: str = Field(..., min_length=1, max_length=1024, description="Absolute path of an existing .step/.stp file.")
    merge_bodies: bool = Field(default=False, description=(
        "Fuse the STEP solids into as few bodies as possible before adding them (touching/overlapping ones merge; "
        "disjoint ones stay separate, reported in merge.pieces_after). False = keep one body per STEP solid."))
    use_3d_interconnect: bool = Field(default=False, description=(
        "Read the STEP with 3D Interconnect on. Default False (turned off during the read, restored afterwards): "
        "the bodies are copied out, a live link to the STEP file is not needed."))
    output_dir: Optional[str] = Field(default=None, max_length=1024, description=(
        "Assembly only (required there): existing folder where the new part <part_name>.SLDPRT is saved before it is "
        "inserted as a component. An existing file is never overwritten. Ignored when the active document is a part."))
    part_name: Optional[str] = Field(default=None, min_length=1, max_length=200, description=(
        "Assembly only: file name (without extension) of the new part. Default: the STEP file name."))
    x_mm: float = Field(default=0.0, description="Assembly only: part ORIGIN X in assembly coords, mm.")
    y_mm: float = Field(default=0.0, description="Assembly only: part ORIGIN Y in assembly coords, mm.")
    z_mm: float = Field(default=0.0, description="Assembly only: part ORIGIN Z in assembly coords, mm.")
    rot3x3: Optional[list[float]] = Field(
        default=None, min_length=9, max_length=9,
        description="Assembly only: rotation, same convention as solidworks_add_component. Omitted = identity (STEP origin placed at x/y/z_mm).")
    fix_component: bool = Field(default=False, description="Assembly only: fix the inserted component.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("step_path")
    @classmethod
    def step_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() not in {".step", ".stp"} or not path.is_file():
            raise ValueError(f"Existing .step/.stp file required: {value}")
        return value

    @field_validator("rot3x3")
    @classmethod
    def rotation_must_be_proper(cls, value):
        if value is not None:
            sw_component_state.validate_rotation(value)  # 导入前拒绝，避免留下半成品
        return value


class SolidWorksExportInput(BaseInput):
    """Input for exporting the active document."""

    output_path: str = Field(..., min_length=1, description="Absolute output file path.")
    export_format: ExportFormat = Field(..., description="Export format.")
    stl_quality: str = Field(default="fine", description="STL quality: coarse or fine.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SketchPointMove(BaseInput):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    source: list[float] = Field(alias="from", min_length=2, max_length=3)
    to: list[float] = Field(min_length=2, max_length=3)


class SolidWorksEditSketchPointsInput(BaseInput):
    feature: str = Field(min_length=1, description="Existing 2D or 3D sketch feature name.")
    moves: list[SketchPointMove] = Field(min_length=1, description="Sketch coordinates in mm, omitted Z defaults to zero.")
    tolerance_mm: float = Field(default=0.05, gt=0, strict=True, allow_inf_nan=False,
                                description="Start point matching only. Rebuild verification uses 0.001 mm.")
    response_format: ResponseFormat = ResponseFormat.JSON


class SolidWorksDimensionUpdateInput(BaseInput):
    """Input for updating a named model dimension in millimeters."""

    dimension_name: str = Field(..., min_length=1, max_length=240, description="Exact dimension name, e.g. D1@Boss-Extrude1.")
    value_mm: float = Field(..., gt=0.0, le=100000.0, description="New dimension value in millimeters.")
    component: str = Field(
        default="",
        max_length=512,
        description="Optional component name or path inside the active assembly. When set, edit that component in place and save the part file instead of the assembly.",
    )
    configuration_mode: str = Field(default="current", pattern="^(current|all|specific)$")
    configuration_names: list[str] = Field(default_factory=list, max_length=200)
    rebuild: bool = Field(default=True)
    save: bool = Field(default=False, description="Save the edited document after a verified rebuild (the component part when component is set).")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksDimensionListInput(BaseInput):
    """Input for listing editable dimensions as localized parameter names."""

    component: str = Field(
        default="",
        max_length=512,
        description="Optional component name or path inside the active assembly.",
    )
    limit: int = Field(default=200, ge=1, le=2000)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksDeleteFeatureInput(BaseInput):
    """Input for deleting one feature locally instead of rebuilding the model."""

    feature_name: str = Field(..., min_length=1, max_length=240, description="Exact feature name from the feature tree.")
    component: str = Field(
        default="",
        max_length=512,
        description="Optional component name or path inside the active assembly.",
    )
    allow_sketch: bool = Field(default=True, description="Allow deleting a sketch feature (default true).")
    delete_absorbed: bool = Field(default=True, description="Delete absorbed sketches. Set false to reuse them.")
    delete_children: bool = Field(default=False, description="Also delete dependent child features.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksAddinHostStatusInput(BaseInput):
    """Input for read-only C# Add-in host deployment and runtime diagnostics."""

    assembly_path: Optional[str] = Field(default=None, description="Optional absolute Add-in assembly path.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksConfigurationCreateInput(BaseInput):
    """Input for creating and optionally activating a SolidWorks configuration."""

    configuration_name: str = Field(..., min_length=1, max_length=240)
    comment: str = Field(default="", max_length=1024)
    alternate_name: str = Field(default="", max_length=240)
    options: int = Field(default=0, ge=0, description="swConfigurationOptions2_e bitmask; default 0.")
    if_exists: str = Field(default="reuse", pattern="^(reuse|error)$")
    activate: bool = Field(default=True)
    rebuild: bool = Field(default=True)
    save: bool = Field(default=False)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksConfigurationInspectInput(BaseInput):
    """Input for inspecting the active document configuration family."""

    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksConfigurationActivateInput(BaseInput):
    """Input for activating and verifying an existing SolidWorks configuration."""

    configuration_name: str = Field(..., min_length=1, max_length=240)
    rebuild: bool = Field(default=True)
    save: bool = Field(default=False)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksMaterialInput(BaseInput):
    """Input for assigning a part material."""

    material: str = Field(..., min_length=1)
    database: str = Field(default="SOLIDWORKS Materials", min_length=1)
    configuration: str = ""
    response_format: ResponseFormat = ResponseFormat.JSON


class SolidWorksCustomPropertiesInput(BaseInput):
    """Input for setting file-level or configuration-level custom properties."""

    properties: Dict[str, str] = Field(..., min_length=1, max_length=100)
    configuration_name: str = Field(default="", max_length=240)
    property_type: str = Field(default="text", pattern="^(text|number|double|yes_no|date)$")
    save: bool = Field(default=False)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksBatchExportInput(BaseInput):
    """Input for exporting multiple SolidWorks files to multiple formats."""

    file_paths: list[str] = Field(..., min_length=1, max_length=200)
    output_dir: str = Field(..., min_length=1)
    formats: list[str] = Field(default_factory=lambda: ["step"], min_length=1, max_length=10)
    overwrite: bool = Field(default=False)
    close_documents: bool = Field(default=True)
    stl_quality: str = Field(default="fine", pattern="^(coarse|fine)$")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("file_paths")
    @classmethod
    def source_files_must_exist(cls, values: list[str]) -> list[str]:
        missing = [value for value in values if not Path(os.path.expandvars(value)).expanduser().is_file()]
        if missing:
            raise ValueError("Source files do not exist: " + ", ".join(missing[:5]))
        return values


class SolidWorksBomExportInput(BaseInput):
    """Input for exporting a reviewed assembly component BOM CSV."""

    output_path: str = Field(..., min_length=1)
    include_excluded: bool = Field(default=False)
    overwrite: bool = Field(default=False)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksPackAndGoInput(BaseInput):
    """Input for native Pack and Go plus the explicit dependency staging fallback."""

    output_dir: str = Field(..., min_length=1)
    include_drawings: bool = Field(default=True)
    include_simulation_results: bool = Field(default=False)
    include_toolbox_components: bool = Field(default=True)
    include_suppressed: bool = Field(default=False)
    flatten: bool = Field(default=False)
    overwrite: bool = Field(default=False)
    fallback_policy: Literal["stage_dependencies", "blocked"] = Field(
        default="stage_dependencies",
        description="原生依赖枚举缺失时生成可审计暂存包，或严格阻断",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksReviewInput(BaseInput):
    """Input for exporting previews and a review report."""

    output_dir: Optional[str] = Field(
        default=None, min_length=1,
        description="Directory for BMP previews and JSON report. Default: <repo>/output/review/<timestamp>.",
    )
    basename: str = Field(default="mcp_review", min_length=1, max_length=80, description="Output filename prefix.")
    timeout_s: float = Field(
        default=240.0, ge=1, le=3600,
        description="Time budget in seconds, checked between steps. When exceeded, remaining steps are skipped "
                    "and the partial result is returned with partial=true. Keep it below the MCP client idle timeout.",
    )
    views: Optional[List[str]] = Field(
        default=None, min_length=1, max_length=12,
        description="Standard view names (front/back/left/right/top/bottom/isometric/trimetric/dimetric) "
                    "or named views, one preview each. Default: isometric, front, top, right.",
    )
    zoom_to_components: List[str] = Field(
        default_factory=list, max_length=20,
        description="Assembly component names (Name2, e.g. 'WRENCH-1' or 'SUB-1/PART-2'). Each preview selects them "
                    "and zooms to the selection instead of zoom-to-fit. Unknown names fail with nearest candidates.",
    )
    hide_others: bool = Field(
        default=False,
        description="Hide the other top-level components while capturing (needs zoom_to_components); visibility is "
                    "restored afterwards, but the document may stay flagged as modified (see restore.save_flag).",
    )
    image_width: Optional[int] = Field(default=None, ge=200, le=8000, description="Preview width in px. Default 1600.")
    image_height: Optional[int] = Field(default=None, ge=200, le=8000, description="Preview height in px. Default 1000.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @model_validator(mode="after")
    def _hide_others_needs_targets(self):
        if self.hide_others and not self.zoom_to_components:
            raise ValueError("hide_others requires zoom_to_components")
        return self


class SolidWorksDrawingRecipeInput(BaseInput):
    """Declarative associative drawing recipe; no arbitrary script execution."""

    recipe_path: str = Field(..., min_length=1, description="Existing native drawing recipe JSON path.")
    output_dir: str = Field(..., min_length=1, description="Fresh directory for the native drawing, PDF and review.")
    source_model: Optional[str] = Field(default=None, description="Optional source SLDPRT override.")
    version: Optional[int] = Field(default=None, ge=2010, le=2035)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)

    @field_validator("recipe_path")
    @classmethod
    def validate_recipe(cls, value: str) -> str:
        from scripts.drawing_recipe import load_recipe
        path = Path(os.path.expandvars(value)).expanduser().resolve()
        load_recipe(path)
        return str(path)


class SolidWorksGenerateDrawingInput(BaseInput):
    """Input for the structured SolidWorks engineering drawing workflow."""

    spec_path: str = Field(..., min_length=1, description="Existing DrawingSpec v1 JSON path.")
    output_dir: str = Field(..., min_length=1, description="Directory for SLDDRW, PDF, previews, and reports.")
    drawing_filename: str = Field(default="drawing.slddrw", min_length=1, max_length=120)
    overwrite: bool = Field(default=False, description="Allow replacing this run's requested drawing output.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("spec_path")
    @classmethod
    def drawing_spec_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"DrawingSpec must be an existing JSON file: {value}")
        return value

    @field_validator("drawing_filename")
    @classmethod
    def drawing_filename_must_be_slddrw(cls, value: str) -> str:
        if Path(value).name != value or Path(value).suffix.lower() != ".slddrw":
            raise ValueError("drawing_filename must be a filename ending in .slddrw")
        return value


class SolidWorksReviewDrawingInput(BaseInput):
    """Input for the full engineering drawing review gate."""

    drawing_path: str = Field(..., min_length=1, description="Existing .SLDDRW drawing path.")
    spec_path: str = Field(..., min_length=1, description="Existing DrawingSpec v1 JSON path.")
    output_dir: str = Field(..., min_length=1, description="Directory for review reports and previews.")
    pdf_path: Optional[str] = Field(default=None, description="Optional exported PDF for vector text evidence.")
    basename: str = Field(default="drawing_review", min_length=1, max_length=80)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("drawing_path")
    @classmethod
    def drawing_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".slddrw" or not path.is_file():
            raise ValueError(f"Drawing must be an existing .SLDDRW file: {value}")
        return value

    @field_validator("spec_path")
    @classmethod
    def review_spec_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".json" or not path.is_file():
            raise ValueError(f"DrawingSpec must be an existing JSON file: {value}")
        return value

    @field_validator("pdf_path")
    @classmethod
    def review_pdf_must_exist(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".pdf" or not path.is_file():
            raise ValueError(f"PDF must be an existing file: {value}")
        return value


class SolidWorksInspectDrawingInput(BaseInput):
    """Input for read-only structural drawing inspection."""

    drawing_path: str = Field(..., min_length=1, description="Existing .SLDDRW drawing path.")
    output_dir: str = Field(..., min_length=1, description="Directory for structural report and previews.")
    basename: str = Field(default="drawing_inspect", min_length=1, max_length=80)
    paper_size_hint: Optional[str] = Field(default=None, pattern="^(A4|A3|A2|A1|A0)$")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("drawing_path")
    @classmethod
    def inspect_drawing_path_must_exist(cls, value: str) -> str:
        path = Path(os.path.expandvars(value)).expanduser()
        if path.suffix.lower() != ".slddrw" or not path.is_file():
            raise ValueError(f"Drawing must be an existing .SLDDRW file: {value}")
        return value


class SolidWorksHoleFeatureInput(BaseInput):
    """Input for creating a constrained hole or semicircular slot on the active part."""

    feature_kind: HoleFeatureKind = Field(..., description="Hole or slot kind.")
    center_x_mm: float = Field(default=0.0, description="Hole center X in sketch coordinates (the sketch's own X axis), mm.")
    center_y_mm: float = Field(default=0.0, description="Hole center Y in sketch coordinates (the sketch's own Y axis), mm.")
    center_model_mm: Optional[tuple[float, float, float]] = Field(
        default=None,
        description="Hole center as a model-space point (mm), projected onto the sketch plane along its normal; "
                    "replaces center_x_mm/center_y_mm. The hole axis is read back and must pass through it. "
                    "Use this on reference planes and faces, whose sketch X/Y axes are chosen by SolidWorks.",
    )
    diameter_mm: float = Field(default=5.0, gt=0.0, le=1000.0, description="Main hole diameter, mm.")
    depth_mm: Optional[float] = Field(default=None, gt=0.0, le=5000.0, description="Blind depth, mm.")
    secondary_diameter_mm: Optional[float] = Field(default=None, gt=0.0, le=2000.0, description="Counterbore/countersink diameter, mm.")
    secondary_depth_mm: Optional[float] = Field(default=None, gt=0.0, le=5000.0, description="Counterbore depth, mm.")
    included_angle_deg: float = Field(default=90.0, ge=10.0, lt=170.0, description="Countersink included angle, degrees.")
    slot_end_x_mm: Optional[float] = Field(default=None, description="Slot end X in sketch coordinates, mm.")
    slot_end_y_mm: Optional[float] = Field(default=None, description="Slot end Y in sketch coordinates, mm.")
    slot_end_model_mm: Optional[tuple[float, float, float]] = Field(
        default=None, description="Slot end as a model-space point (mm); replaces slot_end_x_mm/slot_end_y_mm.")
    plane_name: str = Field(default="Front Plane", min_length=1, max_length=120, description="Sketch plane: a standard plane or an existing reference plane name.")
    face_point_mm: Optional[tuple[float, float, float]] = Field(
        default=None,
        description="Sketch on the planar face containing this model-space point (mm) instead of plane_name; "
                    "the hole is centered on this point unless a center is given. Not supported for countersink. "
                    "On a face, unless reverse_direction is given, the cut goes into the material.",
    )
    reverse_direction: bool = Field(default=False, description="Reverse the one-sided cut direction so the hole extends to the opposite side of the sketch plane; omit to keep the existing direction.")
    feature_name: str = Field(default="MCP_孔槽", min_length=1, max_length=120, description="Feature tree name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class HoleExpectationInput(BaseInput):
    """Expected B-Rep hole diameter and axis position in millimeters."""

    id: str = Field(..., min_length=1, max_length=80)
    diameter_mm: float = Field(..., gt=0.0, le=2000.0)
    position_mm: tuple[float, float, float]


class SolidWorksHoleInspectionInput(BaseInput):
    """Input for inspecting B-Rep holes and optional expected positions."""

    expected_holes: list[HoleExpectationInput] = Field(default_factory=list)
    position_tolerance_mm: float = Field(default=0.1, gt=0.0, le=10.0)
    diameter_tolerance_mm: float = Field(default=0.05, gt=0.0, le=10.0)
    summary_only: Optional[bool] = Field(
        default=None,
        description="true=hole counts by diameter only; false=full measurements; omitted=summary automatically when many holes.")
    detail: bool = Field(default=False, description="true=full measurements, also when expected_holes fail.")
    section: Literal["holes", "hole_groups", "slot_arc_candidates", "cylindrical_faces"] = Field(
        default="holes", description="Which list limit/offset pages through.")
    limit: Optional[int] = Field(default=None, ge=1, le=2000, description="Page size for the chosen section.")
    offset: Optional[int] = Field(default=None, ge=0, description="Start index (use next_offset from the previous page).")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksPlaneCoincidentMateInput(BaseInput):
    """Input for adding a coincident mate between two component planes/features."""

    component_a_keyword: str = Field(..., min_length=1, description="Keyword in the first component name.")
    component_b_keyword: str = Field(..., min_length=1, description="Keyword in the second component name.")
    feature_a_name: str = Field(default="Front Plane", min_length=1, description="Feature/plane name inside component A.")
    feature_b_name: str = Field(default="Front Plane", min_length=1, description="Feature/plane name inside component B.")
    mate_name: Optional[str] = Field(default=None, max_length=120, description="Optional mate feature name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksPlaneDistanceMateInput(BaseInput):
    """Input for adding a distance mate between two component planes/features."""

    component_a_keyword: str = Field(..., min_length=1, description="Keyword in the first component name.")
    component_b_keyword: str = Field(..., min_length=1, description="Keyword in the second component name.")
    feature_a_name: str = Field(default="Front Plane", min_length=1, description="Feature/plane name inside component A.")
    feature_b_name: str = Field(default="Front Plane", min_length=1, description="Feature/plane name inside component B.")
    distance_mm: float = Field(default=0.0, ge=0.0, le=5000.0, description="Mate distance in mm.")
    mate_name: Optional[str] = Field(default=None, max_length=120, description="Optional mate feature name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksConcentricMateInput(BaseInput):
    """Input for adding a concentric mate by largest matching cylinder faces."""

    component_a_keyword: str = Field(..., min_length=1, description="Keyword in the first component name.")
    component_b_keyword: str = Field(..., min_length=1, description="Keyword in the second component name.")
    radius_a_min_mm: float = Field(default=0.0, ge=0.0, description="Minimum cylinder radius in component A, mm.")
    radius_a_max_mm: Optional[float] = Field(default=None, ge=0.0, description="Maximum cylinder radius in component A, mm.")
    radius_b_min_mm: float = Field(default=0.0, ge=0.0, description="Minimum cylinder radius in component B, mm.")
    radius_b_max_mm: Optional[float] = Field(default=None, ge=0.0, description="Maximum cylinder radius in component B, mm.")
    lock_rotation: bool = Field(default=False, description="Whether to lock concentric rotation. Keep false for motors.")
    mate_name: Optional[str] = Field(default=None, max_length=120, description="Optional mate feature name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("radius_a_max_mm")
    @classmethod
    def radius_a_range_valid(cls, value: Optional[float], info):
        if value is not None and value < info.data.get("radius_a_min_mm", 0.0):
            raise ValueError("radius_a_max_mm must be >= radius_a_min_mm")
        return value

    @field_validator("radius_b_max_mm")
    @classmethod
    def radius_b_range_valid(cls, value: Optional[float], info):
        if value is not None and value < info.data.get("radius_b_min_mm", 0.0):
            raise ValueError("radius_b_max_mm must be >= radius_b_min_mm")
        return value


class SolidWorksSetAppearanceInput(BaseInput):
    """Input for setting document or component appearance color."""

    target: AppearanceTarget = Field(default=AppearanceTarget.DOCUMENT, description="Appearance target.")
    color: str = Field(..., min_length=1, description="Preset name or #RRGGBB color.")
    component_keyword: Optional[str] = Field(default=None, description="Required when target=component.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRotaryMotorInput(BaseInput):
    """Input for adding a constant-speed rotary motor to the active assembly."""

    shaft_component_keyword: str = Field(..., min_length=1, description="Keyword in the stationary shaft/support component name.")
    rotor_component_keyword: str = Field(..., min_length=1, description="Keyword in the rotating component name.")
    shaft_radius_min_mm: float = Field(default=0.0, ge=0.0, description="Minimum shaft cylinder radius in mm.")
    shaft_radius_max_mm: Optional[float] = Field(default=None, ge=0.0, description="Maximum shaft cylinder radius in mm.")
    rotor_radius_min_mm: float = Field(default=0.0, ge=0.0, description="Minimum rotor cylinder radius in mm.")
    rotor_radius_max_mm: Optional[float] = Field(default=None, ge=0.0, description="Maximum rotor cylinder radius in mm.")
    rpm: float = Field(default=60.0, description="Constant motor speed in RPM.")
    study_name: str = Field(default="MCP_旋转马达算例", min_length=1, max_length=120, description="Motion Study name.")
    motor_name: str = Field(default="MCP_匀速旋转马达", min_length=1, max_length=120, description="Motor feature name.")
    duration_seconds: float = Field(default=4.0, gt=0.0, le=120.0, description="Motion Study duration in seconds.")
    calculate: bool = Field(default=True, description="Calculate the Motion Study after creating the motor.")
    play: bool = Field(default=False, description="Play the animation after calculation.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")

    @field_validator("shaft_radius_max_mm")
    @classmethod
    def shaft_radius_range_valid(cls, value: Optional[float], info):
        if value is not None and value < info.data.get("shaft_radius_min_mm", 0.0):
            raise ValueError("shaft_radius_max_mm must be >= shaft_radius_min_mm")
        return value

    @field_validator("rotor_radius_max_mm")
    @classmethod
    def rotor_radius_range_valid(cls, value: Optional[float], info):
        if value is not None and value < info.data.get("rotor_radius_min_mm", 0.0):
            raise ValueError("rotor_radius_max_mm must be >= rotor_radius_min_mm")
        return value


class SolidWorksMotionAuditInput(BaseInput):
    """Input for auditing Motion Study definitions and result freshness."""

    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksMotionValidationInput(BaseInput):
    """Input for enforcing Motion Study delivery requirements."""

    study_name: Optional[str] = Field(default=None, max_length=120)
    expected_study_type: Optional[int] = Field(default=None, ge=0, le=10)
    minimum_duration_seconds: float = Field(default=0.001, gt=0.0, le=3600.0)
    minimum_motor_count: int = Field(default=1, ge=0, le=1000)
    require_results: bool = Field(default=True)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksRefPlaneInput(BaseInput):
    """Input for creating an offset reference plane from a plane or a planar face."""

    base_plane_name: Optional[str] = Field(
        default=None, min_length=1, max_length=120,
        description="Base plane: standard plane (English/Chinese) or an existing reference plane name.",
    )
    face_point_mm: Optional[tuple[float, float, float]] = Field(
        default=None,
        description="Base planar face: any model-space point (mm) on it. Give exactly one of base_plane_name / face_point_mm.",
    )
    offset_mm: float = Field(..., gt=0.0, le=5000.0, description="Offset distance, mm; positive is along the base normal (outward for a face).")
    reverse: bool = Field(default=False, description="Offset against the base normal instead.")
    feature_name: Optional[str] = Field(default=None, min_length=1, max_length=120, description="Optional new plane name.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


class SolidWorksReplaceImportedBodyInput(BaseInput):
    """Input for replacing the imported solid inside a part in place."""

    step_path: str = Field(..., min_length=1, description="Absolute path of the new STEP/STP file (must hold exactly one solid body).")
    part_path: Optional[str] = Field(
        default=None, min_length=1,
        description="Full path (or unique file name) of an open part. Omit to use the active part.",
    )
    backup_dir: Optional[str] = Field(
        default=None, min_length=1,
        description="Folder for the backup copy of the part file. Default: a timestamped subfolder (_backup_YYYYmmdd_HHMMSS) next to the part.",
    )
    parent_assembly_path: Optional[str] = Field(
        default=None, min_length=1,
        description=("Optional full path of an open assembly that uses the part. Every mate's error code (sub-assemblies included) is read before and after; "
                     "the assembly is rebuilt, newly broken mates are listed (name, type, error code), then interference-checked (not saved)."),
    )
    revert_if_mates_break: bool = Field(
        default=False,
        description=("Needs parent_assembly_path. Default false: broken mates are only reported and the part is saved anyway. "
                     "True: if any mate newly breaks (or mates cannot be read), restore the part from disk and do not save."),
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


def _coinitialize() -> None:
    """Initialize COM for the current MCP worker thread."""
    if pythoncom is not None:
        pythoncom.CoInitialize()


def _sketch_plane_arg(params):
    """plane_name 或 face_point_mm 二选一；face_point_mm 时返回按坐标定位平的面的目标。"""
    if params.face_point_mm is None:
        return params.plane_name
    if "plane_name" in params.model_fields_set:
        raise ValueError("plane_name 与 face_point_mm 二选一")
    return sw_ref_plane.FaceSketchTarget([v / 1000.0 for v in params.face_point_mm])


def _model_or_sketch_point(params, model_field: str, x_field: str, y_field: str, default_to_face: bool = False):
    """模型坐标点（mm → ModelPoint，米）或草图坐标 (x, y)（米）；两套坐标只能给一套。

    default_to_face：给了 face_point_mm、两套都没给时，取面上那一点。
    """
    model_point = getattr(params, model_field)
    sketch_given = {x_field, y_field} & params.model_fields_set
    if model_point is not None:
        if sketch_given:
            raise ValueError(f"{model_field} 与 {x_field}/{y_field} 二选一")
        return sw_ref_plane.ModelPoint([v / 1000.0 for v in model_point])
    if default_to_face and params.face_point_mm is not None and not sketch_given:
        return sw_ref_plane.ModelPoint([v / 1000.0 for v in params.face_point_mm])
    x, y = getattr(params, x_field), getattr(params, y_field)
    return None if x is None or y is None else (mm(x), mm(y))


def _face_cut_into_material(params, field: str, value):
    """face_point_mm 起草图时草图法向是面的外法向：没显式给 field 就取向外长凸台、向里切除的值。"""
    if params.face_point_mm is None or field in params.model_fields_set:
        return getattr(params, field)
    return value


def _active_model_required():
    """Return the active SolidWorks document or raise a helpful error."""
    sw, model = connect_solidworks(wait_seconds=1)
    active = sw.ActiveDoc
    # 已绑定目标时绝不能回退到 connect 返回的旧对象：活动文档可能已关闭。
    model = active if has_bound_document() else (active or model)
    if model is None:
        raise RuntimeError("No active SolidWorks document. Use solidworks_open_document or solidworks_new_document first.")
    if has_bound_document():
        # 操作在 _run_locked 持锁期间进行，核验后将同一个 model 对象交给调用方。
        verify_bound_document(get_com_member(sw, "GetProcessID"), get_com_member(model, "GetPathName"))
    return sw, model


def _active_assembly_required():
    """Return the active SolidWorks assembly document or raise a helpful error."""
    sw, model = _active_model_required()
    if int(get_com_member(model, "GetType")) != 2:
        raise RuntimeError("Active document must be an assembly (.SLDASM).")
    return sw, model


def _active_part_required():
    """Return the active SolidWorks part document or raise a helpful error."""
    sw, model = _active_model_required()
    if int(get_com_member(model, "GetType")) != 1:
        raise RuntimeError("Active document must be a part (.SLDPRT).")
    return sw, model


def _active_edit_model(component_ref=""):
    """Return the model to edit: the active document or an in-context assembly component."""
    sw, model = _active_model_required()
    reference = str(component_ref or "").strip()
    if not reference:
        return sw, model, "active"
    if int(get_com_member(model, "GetType")) != 2:
        raise RuntimeError("component 参数只能在活动装配体中使用；请先打开或激活 .SLDASM。")
    component = resolve_component_reference(model, reference)
    component_model = get_component_model(component)
    if component_model is None:
        raise RuntimeError(f"无法读取组件文档: {reference}")
    return sw, component_model, "component"


def _safe_volume_mm3(model):
    """读零件体积（mm³），读不到返回 None；读取函数异常也不外抛。"""
    try:
        return read_volume_mm3(model)
    except Exception:
        return None


def _volume_threshold_mm3(before):
    return max(1e-3, 1e-9 * before)


def _boss_volume_check(model, volume_before, theory_mm3, feature, fail_on_no_change):
    """凸台建好后核对体积是否增加（issue #52）。

    返回 (fields, error_payload)：fields 并入正常返回；error_payload 非 None 表示
    fail_on_no_change 触发，已尝试删除刚建的特征，调用方直接返回它。
    理论增量已知时阈值取其 1%，未知时只认“几乎没变”（< 1e-3 mm³）。
    """
    after = _safe_volume_mm3(model)
    if volume_before is None or after is None:
        return {"volume_check": "unavailable"}, None
    delta = after - volume_before
    threshold = 0.01 * theory_mm3 if theory_mm3 else _volume_threshold_mm3(volume_before)
    fields = {"volume_check": "ok", "volume_delta_mm3": round(delta, 6)}
    if theory_mm3:
        fields["expected_volume_mm3"] = round(theory_mm3, 6)
    if delta >= threshold:
        return fields, None
    hint = "凸台可能整个落在已有材料里，换 direction 或 reverse。"
    fields["volume_check"] = "no_change"
    name = str(get_com_member(feature, "Name") or "")
    if not fail_on_no_change:
        fields["status"] = "warning"
        fields["warnings"] = [hint]
        return fields, None
    deleted, delete_error = False, None
    try:
        # delete_feature 删失败时不抛异常而是返回 success=False，按实际结果报
        result = delete_feature(model, name, allow_sketch=False)
        deleted = bool((result or {}).get("success"))
        if not deleted:
            delete_error = str((result or {}).get("message") or (result or {}).get("error") or result)
    except Exception as error:
        delete_error = str(error)
    err = {
        "status": "error",
        "feature_created": not deleted,
        "feature_name": name,
        "feature_deleted": deleted,
        "message": hint + (
            " 已删除刚建的特征，草图保留，可换 direction 后用 solidworks_extrude_sketch 重建。" if deleted
            else f" 删除特征失败，凸台仍在特征树里，请手动 solidworks_delete_feature。"),
        **({"errors": [f"删除特征 {name} 失败: {delete_error}"]} if not deleted else {}),
        **{k: v for k, v in fields.items() if k != "status"},
    }
    return fields, err


def _boss_theory_volume_mm3(params, sketch_xy):
    """凸台理论体积增量（mm³）；形状无法精确算时返回 None。"""
    d = params.depth_mm
    if params.shape == "circle":
        return math.pi * params.radius_mm ** 2 * d
    if params.shape == "rectangle":
        return params.width_mm * params.height_mm * d
    if params.shape == "corner_rectangle":
        (x1, y1), (x2, y2) = sketch_xy[0], sketch_xy[1]
        return abs(x2 - x1) * abs(y2 - y1) * 1e6 * d  # 草图坐标是米
    if params.shape == "slot":
        (x1, y1), (x2, y2) = sketch_xy[0], sketch_xy[1]
        length = math.hypot(x2 - x1, y2 - y1) * 1000.0
        r = params.radius_mm
        return (2 * r * length + math.pi * r * r) * d
    return None


def _model_summary(model) -> Dict[str, Any]:
    """Return a compact active document summary."""
    return {
        "title": get_com_member(model, "GetTitle"),
        "path": get_com_member(model, "GetPathName"),
        "type": get_com_member(model, "GetType"),
    }


def _component_summary(component) -> Dict[str, Any]:
    """Return a compact component summary."""
    return {
        "name": get_com_member(component, "Name2"),
        "path": get_com_member(component, "GetPathName"),
        "suppressed": bool(get_com_member(component, "IsSuppressed")),
        "visible": get_com_member(component, "Visible"),
    }


def _set_component_fixed(asm_model, component, fixed: bool = True) -> bool:
    """Fix or float an assembly component through the active selection."""
    asm_model.ClearSelection2(True)
    selected = False
    try:
        selected = bool(component.Select4(False, create_empty_dispatch_variant(), False))
    except Exception:
        selected = False
    if not selected:
        selected = bool(
            asm_model.Extension.SelectByID2(
                get_com_member(component, "Name2"),
                "COMPONENT",
                0,
                0,
                0,
                False,
                0,
                create_empty_dispatch_variant(),
                0,
            )
        )
    if not selected:
        raise RuntimeError(f"Failed to select component: {get_com_member(component, 'Name2')}")
    member_name = "FixComponent" if fixed else "UnfixComponent"
    result = get_com_member(asm_model, member_name)
    asm_model.ClearSelection2(True)
    return bool(result) if result is not None else True


def _result(payload: Dict[str, Any], response_format: ResponseFormat) -> str:
    """Format a tool response as JSON or Markdown."""
    payload = normalize_tool_payload(payload)
    if response_format == ResponseFormat.JSON:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    lines = [f"# {payload.get('status', 'result')}"]
    for key, value in payload.items():
        if key == "status":
            continue
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, ensure_ascii=False, indent=2)
            lines.append(f"- **{key}**:\n```json\n{rendered}\n```")
        else:
            lines.append(f"- **{key}**: {value}")
    return "\n".join(lines)


def _artifact_access():
    """@brief 使用既有 CAD Studio 工作目录存账本；输出根由操作员配置。"""
    import tempfile
    from apps.desktop.cad_workbench.queue_worker import default_tauri_queue_dir
    root = os.environ.get("SW_MCP_OUTPUT_ROOT") or str(Path(tempfile.gettempdir()) / "solidworks-automation-artifacts")
    queue = os.environ.get("SW_MCP_QUEUE_DIR") or str(default_tauri_queue_dir())
    return ArtifactAccess(root, queue)


def _tool_error(exc: Exception, response_format: ResponseFormat = ResponseFormat.JSON) -> str:
    """Return actionable tool error content."""
    payload = {
        "status": "error",
        "error_type": type(exc).__name__,
        "message": str(exc),
        "suggestion": (
            "Confirm SolidWorks is installed/running, the active document is correct, "
            "components are resolved, and file paths are absolute Windows paths."
        ),
    }
    code = getattr(exc, "code", None)
    if code:
        payload["error_code"] = str(code)
        payload["retryable"] = False
        if str(code) == "SW_HOLE_NOT_CREATED":
            payload["diagnostics"] = exc.diagnostics
            payload["suggestion"] = (
                "Retain the failed sketch and inspect its selection, plane, cut direction and body intersection. "
                "If the material lies on the opposite side of the sketch plane, retry explicitly with "
                "reverse_direction=true after confirming the geometry. Record the SolidWorks revision and a copy "
                "of the reproduction part; do not automatically retry."
            )
        if isinstance(getattr(exc, "details", None), dict) and exc.details:
            payload["details"] = exc.details
        if hasattr(exc, "warnings") and hasattr(exc, "error_code"):
            payload["file_load_errors"] = exc.error_code
            payload["file_load_warnings"] = exc.warnings
        if str(code) == "SW_FEATURE_POSITION_MISMATCH":
            payload["suggestion"] = (
                "The feature was built but its read-back axis misses the requested model-space point. Inspect it, "
                "delete it with solidworks_delete_feature, then retry with corrected coordinates; do not automatically retry."
            )
        if str(code) == "SW_INSTANCE_NOT_RESPONDING":
            payload["suggestion"] = (
                "SolidWorks 已注册但探活超时，可能在忙或已卡死。稍后重试；检查是否有弹框（solidworks_recover）；"
                "确认已卡死且没有未存盘文档后调用 solidworks_restart（卡死时读不到未存盘清单，需要 confirm=true 加 force=true 才会杀）。"
                "不要连续重试，探活线程仍卡着时调用会立即失败。"
            )
        if str(code) in {"SW_DOCUMENT_BUDGET", "SW_DOCUMENT_STATE_UNAVAILABLE", "SW_INSTANCE_NOT_READY", "SW_INSTANCE_NOT_RESPONDING", "SW_PROCESS_STATE_UNAVAILABLE", "SW_VERSION_MISMATCH", "SW_INSTANCE_MISMATCH", "SW_PACK_AND_GO_TIMEOUT", "SW_PACK_AND_GO_WORKER_PROTOCOL", "SW_TYPELIB_UNAVAILABLE", "SW_RESTART_RATE_LIMITED"}:
            payload["status"] = "blocked"
    return _result(payload, response_format)


def _verified_host_years(capability_id: str) -> list[int]:
    """返回能力（或清单默认）声明的已验证 SolidWorks 年份。"""
    from scripts.capabilities import capability_index, load_capabilities, verified_years

    manifest = load_capabilities()
    item = capability_index(manifest).get(capability_id, {})
    years = verified_years(item.get("verified_versions"))
    if not years:
        years = verified_years(manifest.get("verified_versions", {}).get("solidworks", []))
    return sorted(years)


def _host_version_blocked(sw, capability_id: str) -> dict[str, Any] | None:
    """连接版本不在能力已验证年份内时返回 blocked；读取失败不阻断既有流程。"""
    try:
        from scripts.sw_connect import get_sw_version

        info = get_sw_version(sw)
    except Exception:
        return None
    year = info.get("year")
    years = _verified_host_years(capability_id)
    if year is None or not years or int(year) in years:
        return None
    return {
        "status": "blocked",
        "error_code": "SW_HOST_VERSION_UNVERIFIED",
        "capability_id": capability_id,
        "host_version": int(year),
        "host_revision": info.get("revision"),
        "verified_versions": years,
        "retryable": False,
        "manual_review_required": True,
        "message": (
            f"SolidWorks {int(year)}（RevisionNumber={info.get('revision')}）不在已验证版本 {years} 内；"
            "该能力在未验证主机上可能失败或改变语义，已阻止执行。"
            "请在已验证版本上复测，或人工审查后改用交互模式并核对几何回读。"
        ),
    }


def _lock_suggestion(holder: Dict[str, Any]) -> str:
    """锁被占用时给调用方的下一步建议：冷启动中不要杀进程，否则去关对话框。"""
    if str(holder.get("operation") or "").startswith(LAUNCHING_PREFIX):
        return "SolidWorks 正在冷启动加载，请等待它启动完成后重试，不要结束进程。"
    return (
        "检查 SolidWorks 主窗口是否有等待确认的对话框（模板选择/许可证/文件覆盖），"
        "手动关闭后调用 solidworks_recover 复检；必要时重启 SolidWorks。"
    )


def _holder_label(holder: Dict[str, Any]) -> str:
    """锁持有者的人话描述：优先 operation（连接/重启会写），其次工具名。"""
    return str(holder.get("operation") or holder.get("tool") or "另一个操作")


def _acquire_sw_lock(timeout_seconds: float) -> bool:
    """带超时抢 SW 操作锁；成功后登记持有者信息。"""
    if not _sw_lock.acquire(timeout=timeout_seconds):
        return False
    # 一次 update，不拿锁的 recover / health_check 不会读到写了一半的状态。
    _lock_state.update({
        "acquired_at": time.time(),
        "thread": threading.current_thread().name,
        "operation": None,
        "tool": getattr(_tool_context, "name", None),
        "review_clean_paths": None,
    })
    return True


def _release_sw_lock() -> None:
    _lock_state.update({"acquired_at": None, "thread": None, "operation": None, "tool": None, "review_clean_paths": None})
    _sw_lock.release()


def _finish_payload(payload: Dict[str, Any], response_format: ResponseFormat) -> str:
    """工具结果统一收尾：归一化、发布产物引用、按格式序列化。"""
    payload = normalize_tool_payload(payload)
    if payload.get("status") not in {"error", "failed", "fail", "blocked"}:
        refs = _artifact_access().publish(payload)
        if refs:
            payload["artifact_refs"] = refs
    return _result(payload, response_format)


def _run_unlocked(operation, response_format: ResponseFormat, load_automation: bool = False):
    """
    不拿 SW 锁运行诊断类操作（recover / health_check 的外层）。

    COM 探活等需要串行的步骤由 operation 内部自己试锁；这里只负责 COM 套间、stdout 和统一收尾。
    """
    try:
        if load_automation:
            _load_automation_modules()
        _coinitialize()
        with _stdout_to_stderr():
            payload = operation()
        return _finish_payload(payload, response_format)
    except Exception as exc:
        return _tool_error(exc, response_format)


def _run_locked(operation, response_format: ResponseFormat, load_automation: bool = True,
                timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS, on_busy=None):
    """
    Run one SolidWorks COM operation under the global lock.

    锁带超时：SolidWorks 弹出模态对话框（模板选择、许可证提示、文件覆盖确认）
    时 COM 调用会永久阻塞，若无超时的锁会让整个 MCP server 变成砖头——所有后
    续调用都排队等一个永远不会释放的锁。超时后返回结构化错误并提示调用
    solidworks_recover。

    工具在线程池里并发进入这里；锁保证同一时刻只有一个线程碰 SolidWorks，拿到锁的线程
    各自 CoInitialize（STA），只用本线程的连接缓存，COM 对象不跨线程。
    """
    # 在线程池里排队的时间也算进锁超时。
    # 嵌套调用（同线程已在 _run_locked 里）只有最外层按排队时间扣减、检查取消、清缓存。
    depth = getattr(_tool_context, "depth", 0)
    outermost = depth == 0
    queued_at = getattr(_tool_context, "queued_at", None) if outermost else None
    remaining = timeout_seconds if queued_at is None else timeout_seconds - (time.monotonic() - queued_at)
    # 剩余时间用完时仍非阻塞试一次：锁正好空着就不该报超时。
    if not _acquire_sw_lock(max(remaining, 0.0)):
        holder = dict(_lock_state)
        if on_busy is not None:  # 调用方愿意在锁被占时另走一条路（solidworks_restart 的抢占）
            try:
                return _finish_payload(on_busy(holder), response_format)
            except Exception as exc:
                return _tool_error(exc, response_format)
        payload = {
            "status": "error",
            "error_type": "SolidWorksBusyTimeout",
            "message": (
                f"等待 SolidWorks 操作锁超过 {timeout_seconds:.0f} 秒仍未获得（含线程池排队时间）。"
                f"上一个操作可能被模态对话框阻塞。"
            ),
            "holder": holder,
            "suggestion": _lock_suggestion(holder),
        }
        return _result(payload, response_format)

    _tool_context.depth = depth + 1
    try:
        cancelled = getattr(_tool_context, "cancelled", None) if outermost else None
        if cancelled is not None and cancelled.is_set():
            # 客户端已取消这次请求（多半是超时后重试了）；不能在锁释放后静默再执行一遍。
            return _result({
                "status": "error",
                "error_type": "Cancelled",
                "message": "请求已被客户端取消，拿到 SolidWorks 锁后未执行任何操作。",
            }, response_format)
        if load_automation:
            _load_automation_modules()
        _coinitialize()
        with _stdout_to_stderr():
            payload = operation()
        return _finish_payload(payload, response_format)
    except Exception as exc:
        return _tool_error(exc, response_format)
    finally:
        # 草图选择缓存按线程隔离且只在一次工具调用内有效：在持锁线程里释放锁之前清掉，
        # 避免 ISketch 引用留在池线程里，也不会跨线程释放 COM 对象。
        _tool_context.depth = depth
        clear_cache = globals().get("clear_sketch_selection_cache") if outermost else None
        if clear_cache is not None:
            try:
                clear_cache()
            except Exception:
                pass
        _release_sw_lock()


@mcp.tool(
    name="cadstudio_resolve_backend",
    title="Resolve CAD Language Backend",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def cadstudio_resolve_backend(params: CadStudioBackendRouteInput) -> str:
    """Select Python, C#, C++, SWBasic, OCCT, AutoCAD .NET, or an external solver."""

    def op():
        from scripts.capabilities import resolve_operation_backend

        return resolve_operation_backend(
            params.operation_id,
            available_backends=params.available_backends or None,
            available_requirements=params.available_requirements,
            solidworks_revision=params.solidworks_revision,
            exact_api=params.exact_api,
        )

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_write_open_format",
    title="Write No-CAD Open Format Artifacts",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def cadstudio_write_open_format(params: CadStudioOpenFormatInput) -> str:
    """Write STEP/IGES/BREP/STL/OBJ/GLB/DXF/SVG/PDF/PNG without SolidWorks or AutoCAD."""

    def op():
        from scripts.headless_cad_writer import export_headless

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        return export_headless(input_path, output_dir, params.formats)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_build_dxf_preview_scene",
    title="Build Safe DXF Preview Scene",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_build_dxf_preview_scene(params: CadStudioDxfPreviewInput) -> str:
    """Convert an existing DXF into a whitelisted PreviewScene JSON without running scripts."""

    def op():
        from scripts.dxf_preview_scene import dxf_to_preview_scene

        source = Path(os.path.expandvars(params.source_path)).expanduser().resolve()
        output = Path(os.path.expandvars(params.output_path)).expanduser().resolve()
        scene = dxf_to_preview_scene(source, output)
        return {
            "status": "pass",
            "backend": "ezdxf-preview-scene",
            "source": source.name,
            "output": str(output),
            "entityCount": len(scene["entities"]),
            "layerCount": len(scene["layers"]),
            "limitations": scene["limitations"],
        }

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_check_drc",
    title="Review Neutral CAD Design Rules",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def cadstudio_check_drc(params: CadStudioDrcReviewInput) -> str:
    """Check supplied design evidence; missing evidence requires review. Writes a versioned JSON report."""
    def op():
        from scripts.design_rule_check import write_drc_report

        def path(value: str) -> Path:
            return Path(os.path.expandvars(value)).expanduser().resolve()

        return write_drc_report(path(params.input_path), path(params.output_path),
                                profiles=[path(value) for value in params.profile_paths],
                                rule_packs=params.rule_packs,
                                baseline=path(params.baseline_path) if params.baseline_path else None,
                                regression_gate=params.regression_gate)
    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_list_drc_rules",
    title="List Design Audit Rules",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def cadstudio_list_drc_rules() -> str:
    """List design audit rules and available declarative rule packs."""
    def op():
        from scripts.design_rule_check import list_rules
        from scripts.design_rule_profiles import list_rule_packs
        return {**list_rules(), "rulePacks": list_rule_packs()}
    return _run_locked(op, ResponseFormat.JSON, load_automation=False)


@mcp.tool(
    name="cadstudio_check_dfm",
    title="Review Neutral CAD DFM Risks",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_check_dfm(params: CadStudioDfmReviewInput) -> str:
    """Run whitelisted DFM checks for machining, sheet metal, laser cutting, or 3D printing."""

    def op():
        from scripts.dfm_review import write_dfm_report

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_path = Path(os.path.expandvars(params.output_path)).expanduser().resolve()
        profile_paths = [Path(os.path.expandvars(value)).expanduser().resolve() for value in params.profile_paths]
        brep_evidence = Path(os.path.expandvars(params.brep_evidence_path)).expanduser().resolve() if params.brep_evidence_path else None
        return write_dfm_report(input_path, output_path, process=params.process, profiles=profile_paths, brep_evidence=brep_evidence)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_check_routing",
    title="Review Neutral Routing",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_check_routing(params: CadStudioRoutingReviewInput) -> str:
    """Review neutral routing topology, bend radius, clearance, supports, and BOM evidence."""

    def op():
        from scripts.routing_review import review_routing_file

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_path = Path(os.path.expandvars(params.output_path)).expanduser().resolve()
        return review_routing_file(input_path, output_path)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_routing_preflight",
    title="Probe SolidWorks Routing Backend",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def cadstudio_routing_preflight(params: CadStudioRoutingPreflightInput = CadStudioRoutingPreflightInput()) -> str:
    """Probe SolidWorks Routing type library, add-in registration, and license evidence."""

    def op():
        from scripts.routing_review import probe_solidworks_routing

        return probe_solidworks_routing()

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="solidworks_addin_host_status",
    title="Probe SolidWorks C# Add-in Host",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_addin_host_status(
    params: SolidWorksAddinHostStatusInput = SolidWorksAddinHostStatusInput(),
) -> str:
    """Inspect the Add-in assembly, exact registration scopes, diagnostics, and blockers."""

    def op():
        from scripts.sw_addin_host import probe_addin_host

        return probe_addin_host(params.assembly_path)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_fea_preflight",
    title="Probe Open FEA Solver",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def cadstudio_fea_preflight(params: CadStudioFeaPreflightInput = CadStudioFeaPreflightInput()) -> str:
    """Discover approved CalculiX or Elmer solver executables without running arbitrary commands."""

    def op():
        from scripts.fea_analysis import discover_solver

        return discover_solver(params.solver)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_prepare_fea",
    title="Prepare Whitelisted FEA Input",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_prepare_fea(params: CadStudioFeaPrepareInput) -> str:
    """Generate a versioned CalculiX .inp file from a structured FEA 1.0 request."""

    def op():
        from scripts.fea_analysis import build_calculix_input, validate_analysis

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        request = validate_analysis(input_path)
        if params.solver != "auto":
            request["solver"] = params.solver
        if request["solver"] == "elmer":
            return {
                "schemaVersion": "1.0",
                "status": "blocked",
                "stage": "generate_input",
                "checks": [],
                "artifacts": [],
                "manual_review_required": True,
                "retryable": False,
                "error_code": "fea_elmer_adapter_not_implemented",
                "message": "Elmer 安全输入适配器尚未实现；当前 prepare_fea 只生成 CalculiX .inp。",
            }
        output_dir.mkdir(parents=True, exist_ok=True)
        return build_calculix_input(request, output_dir / f"{request['analysisId']}.inp")

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_run_fea",
    title="Run Approved Local FEA Solver",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_run_fea(params: CadStudioFeaRunInput) -> str:
    """Run a structured FEA 1.0 request through an approved local solver without arbitrary command execution."""

    def op():
        from scripts.fea_analysis import run_analysis

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        return run_analysis(input_path, output_dir, timeout_seconds=params.timeout_seconds)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_run_fea_convergence",
    title="Run FEA Mesh Convergence Sequence",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_run_fea_convergence(params: CadStudioFeaConvergenceInput) -> str:
    """Run 3-8 approved CalculiX meshes and compare displacement/stress convergence."""

    def op():
        from scripts.fea_convergence import run_convergence_study

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        return run_convergence_study(
            input_path,
            output_dir,
            timeout_seconds_per_case=params.timeout_seconds_per_case,
        )

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_review_advanced_geometry",
    title="Review Advanced Geometry Plan",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_review_advanced_geometry(params: CadStudioAdvancedGeometryInput) -> str:
    """Validate advanced surface/mold plans and return pilot/blocked preflight evidence."""

    def op():
        from scripts.advanced_geometry import write_preflight_report

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_path = Path(os.path.expandvars(params.output_path)).expanduser().resolve()
        return write_preflight_report(input_path, output_path)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_create_ocp_loft",
    title="Create Restricted OCP Loft",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_create_ocp_loft(params: CadStudioOcpLoftInput) -> str:
    """Create and reopen a real parameterized OCP loft without arbitrary geometry code execution."""

    def op():
        from scripts.advanced_geometry_ocp import execute_ocp_loft

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        return execute_ocp_loft(input_path, output_dir)

    return _run_locked(op, params.response_format, load_automation=False)


@mcp.tool(
    name="cadstudio_create_ocp_surface",
    title="Create Restricted OCP Advanced Surface",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def cadstudio_create_ocp_surface(params: CadStudioOcpSurfaceInput) -> str:
    """Create smooth loft, sweep, knit, or thicken geometry through a strict structured whitelist."""

    def op():
        from scripts.advanced_surface_ocp import execute_advanced_surface

        input_path = Path(os.path.expandvars(params.input_path)).expanduser().resolve()
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        return execute_advanced_surface(input_path, output_dir)

    return _run_locked(op, params.response_format, load_automation=False)


def _connect_with_auto_restart(**kwargs):
    """connect_solidworks；进程在而 COM 不可达（SW_INSTANCE_NOT_READY）或已注册但无响应
    （SW_INSTANCE_NOT_RESPONDING，探活超时）时，有卡死证据才自动重启后再连一次。

    返回 ((sw, model), 自动重启信息或 None)。SW_MCP_AUTO_RESTART=0 可关闭。
    """
    from scripts.sw_restart import connect_with_auto_restart

    def connect():
        _lock_state["operation"] = "solidworks_connect（可能正在自动重启 SolidWorks，最长约 3 分钟）"
        return connect_solidworks(**kwargs)

    result, info = connect_with_auto_restart(connect, platform=_restart_platform())
    if info:
        _forget_restarted_instance()
    return result, info


def _restart_platform():
    """重启用的系统调用集合；内存读取复用本文件的 _process_private_mb。"""
    from scripts.sw_restart import Platform

    return Platform(memory_mb=_process_private_mb)


def _forget_restarted_instance() -> None:
    """重启后旧实例的 COM 代理和草图缓存都已失效，立即清掉。"""
    connect = sys.modules.get("scripts.sw_connect")  # 没加载过就没有缓存，不为清缓存去导入 COM 依赖
    try:
        if connect is not None:
            connect._connection_state.application = None
            clear_sketch_selection_cache()
    except Exception:
        pass


@mcp.tool(
    name="solidworks_connect",
    title="Connect to SolidWorks",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_connect(params: SolidWorksConnectInput = SolidWorksConnectInput()) -> str:
    """Connect to a running SolidWorks instance or start one; return the SolidWorks version (revision) and active document status."""

    def op():
        kwargs = {"wait_seconds": params.wait_seconds, "visible": params.visible, "return_metadata": True}
        if params.version is not None:
            kwargs["version"] = params.version
        connected, auto_restart = _connect_with_auto_restart(**kwargs)
        sw, model, *rest = connected
        metadata = rest[0] if rest else {}
        try:
            process_id = int(get_com_member(sw, "GetProcessID"))
            if process_id <= 0:
                process_id = None
        except Exception:
            process_id = None
        revision = str(get_com_member(sw, "RevisionNumber"))
        try:
            year = int(revision.split(".", 1)[0]) + 1992
        except (ValueError, IndexError):
            year = None
        payload = {
            "status": "ok",
            "revision": revision,
            "year": year,
            "process_id": process_id,
            "active_document": _model_summary(model) if model else None,
        }
        if metadata.get("launch_method"):  # 本次调用拉起了新实例：executable 进 ROT；dispatch 兜底不进 ROT
            payload["launch_method"] = metadata["launch_method"]
        if metadata.get("warnings"):
            payload["warnings"] = list(metadata["warnings"])
        if auto_restart:
            payload["auto_restarted"] = True
            payload["message"] = auto_restart["message"]
            payload["auto_restart"] = auto_restart
        return payload

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_restart",
    title="Restart SolidWorks",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_restart(params: SolidWorksRestartInput = SolidWorksRestartInput()) -> str:
    """Force-kill SLDWORKS.exe, start a new instance and wait until it registers with COM; needs confirm=true, refuses without force=true when documents are unsaved or unreadable. With force=true and the SolidWorks lock held by a stuck request, kills the service's SLDWORKS.exe without the lock (refuses if unsaved documents are readable)."""

    def op():
        from scripts.sw_restart import restart_solidworks

        _lock_state["operation"] = f"solidworks_restart（重启中，最长约 {int((params.start_timeout_seconds or 120) + 30)} 秒）"
        cancelled = getattr(_tool_context, "cancelled", None)
        result = restart_solidworks(confirm=params.confirm, force=params.force, reason="solidworks_restart 调用",
                                    timeout_seconds=params.start_timeout_seconds, platform=_restart_platform(),
                                    on_progress=_report_progress, is_cancelled=cancelled.is_set if cancelled else None)
        if result.get("restarted"):
            _forget_restarted_instance()
        return result

    if not params.force:
        timeout = DEFAULT_LOCK_TIMEOUT_SECONDS if params.lock_timeout_seconds is None else params.lock_timeout_seconds
        return _run_locked(op, params.response_format, load_automation=False, timeout_seconds=timeout)
    timeout = _restart_lock_timeout() if params.lock_timeout_seconds is None else params.lock_timeout_seconds
    return _run_locked(op, params.response_format, load_automation=False, timeout_seconds=timeout,
                       on_busy=lambda holder: _preempt_restart(params, holder))


def _restart_lock_timeout() -> float:
    """force 重启先等锁多久再抢占：SW_MCP_RESTART_LOCK_TIMEOUT，默认 60 秒（给正在保存/导出的操作留时间）。"""
    try:
        return max(0.0, float(os.environ.get("SW_MCP_RESTART_LOCK_TIMEOUT", "") or 60.0))
    except ValueError:
        return 60.0


# 持锁工具只有明确是只读类才允许抢占（白名单，按 policy.py 的分级）；写操作一律不抢占：
# 保存、导出、关闭并保存、改单位等都可能在写盘，被杀会留下残缺文件或丢掉正在写的内容。
# solidworks_connect 在 policy 里算写（可能拉起实例），但没有冷启动标记的 connect 只是连接/探活，
# 不写文档，卡在这里正是抢占要救的场景，所以单独放行；冷启动的 connect 由 LAUNCHING_PREFIX 挡住。
# solidworks_review_active / solidworks_review_drawing 同样单独放行：policy 里算写，是因为会落盘预览 BMP 和报告，
# 但代码路径（scripts/sw_review.py 的 run_review、drawing_review 的 review_drawing_artifacts 和
# inspect_drawing_structure）没有对模型文档调 Save/Save3/SaveAs/CloseDoc，只做 ForceRebuild3、缩放、
# 切视图、SaveBMP 和写 output 目录里的报告；review_drawing 以只读方式打开工程图。它们被杀不丢用户数据，
# 又是长时间截图/重建里最容易卡死的操作，正是抢占要救的场景。
_PREEMPT_EXTRA_ALLOWED_TOOLS = frozenset({"solidworks_connect", "solidworks_review_active", "solidworks_review_drawing"})


def _holder_preemptable(tool: str) -> bool:
    """持锁工具是否允许被抢占：只读类（policy 分级为 READ）或 solidworks_connect；工具名未知按写处理。"""
    if not tool:
        return False
    if tool in _PREEMPT_EXTRA_ALLOWED_TOOLS:
        return True
    try:
        from policy import Effect, classify
    except ImportError:
        from .policy import Effect, classify
    return classify(tool)[0] is Effect.READ


# 最近一次抢占：{"until": 单调时钟截止, "pids": 被杀的 PID}。冷启动窗口内，再次抢占不杀窗口内起来的新实例。
_preempt_state: Dict[str, Any] = {"until": 0.0, "pids": []}


def _preempt_refusal(holder: Dict[str, Any], params: "SolidWorksRestartInput") -> Optional[Dict[str, Any]]:
    """不该抢占时返回 blocked 结果：持锁的是保存/导出类、冷启动或另一次重启，或刚抢占过且新实例还在冷启动窗口内。"""
    operation = str(holder.get("operation") or "")
    tool = str(holder.get("tool") or "")
    if operation.startswith(LAUNCHING_PREFIX):
        reason = f"持锁的是冷启动（{operation}），不要结束进程，等它启动完成"
    elif operation.startswith("solidworks_restart"):
        reason = "另一次重启正在进行，等它结束"
    else:
        reason = None
    if reason:
        return {"status": "blocked", "error_code": "SW_RESTART_PREEMPT_REFUSED", "restarted": False,
                "message": f"锁被占用，不抢占：{reason}。", "holder": holder}
    if not _holder_preemptable(tool):
        return {"status": "blocked", "error_code": "SW_RESTART_HOLDER_IS_WRITE", "restarted": False,
                "holder_tool": tool or None,
                "message": (f"持锁的是 {tool or '未知操作'}，不是只读类工具，可能正在写盘（保存/导出/改文档），"
                            "抢占会打断它，已拒绝。等它结束，或到 SolidWorks 里处理对话框后再试。"),
                "holder": holder}
    if time.monotonic() < float(_preempt_state["until"]):
        killed = set(_preempt_state["pids"])
        alive = _restart_platform().list_pids() or []
        if any(pid not in killed for pid in alive):
            return {"status": "blocked", "error_code": "SW_RESTART_PREEMPT_IN_PROGRESS", "restarted": False,
                    "message": "上一次抢占重启后新实例仍在冷启动窗口内，不再结束它；等它启动完成，用 solidworks_recover 或 "
                               "solidworks_list_documents 确认。", "holder": holder}
    return None


def _preempt_restart(params: "SolidWorksRestartInput", holder: Dict[str, Any]) -> Dict[str, Any]:
    """
    锁被占时的抢占重启（#69）：不拿锁，直接结束服务连着的那个 SLDWORKS.exe。

    先等满 lock_timeout（force 默认 60 秒）才会走到这里；持锁的是保存/导出/冷启动时不抢占（blocked）。
    结束进程后持锁线程的 COM 调用会抛 RPC 错误并释放锁；这里最多等 release_wait_seconds，
    拿到锁后在持锁状态下拉起并附着新实例；没有进程可杀时同样先拿锁再拉起，避免和排队的请求各起一个。
    等不到锁：持锁者没变就说原请求仍未退出（只能等它退出或重启 MCP 服务），变了说明排队请求已接手冷启动。
    抢占后在冷启动窗口内再次抢占不会杀掉窗口内起来的新实例。目标是服务最近连过的 PID
    （scripts.sw_connect.last_connected_pid），没有就取唯一的同会话实例（返回里 target_source 写明）。
    """
    from scripts.sw_restart import restart_solidworks

    refusal = _preempt_refusal(holder, params)
    if refusal:
        return refusal
    held = {"value": False}

    def before_kill(_pids):
        """杀进程前一刻再核对：持锁者的工具名和代次没变，且仍是只读类；否则放弃（探活读文档可能已过去几秒）。"""
        now_holder = dict(_lock_state)
        if now_holder.get("acquired_at") != holder.get("acquired_at") or now_holder.get("tool") != holder.get("tool"):
            return {"error_code": "SW_RESTART_HOLDER_CHANGED",
                    "message": ("探活期间持锁的请求已经换了（原卡住的操作结束，排队的请求接手）；"
                                "未结束进程，请稍后确认 SolidWorks 状态后再试。"),
                    "holder": now_holder}
        return None
    window = float((params.start_timeout_seconds or 120) + 30 + params.release_wait_seconds)

    def protect_new_instance(pid):
        _preempt_state.update({"until": time.monotonic() + window, "pids": [pid]})

    def after_kill(killed):
        deadline = time.monotonic() + params.release_wait_seconds
        while True:
            if cancelled and cancelled.is_set():
                return {"error_code": "SW_RESTART_CANCELLED", "message": "抢占已取消，未启动新实例。"}
            remaining = max(0.0, deadline - time.monotonic())
            if _acquire_sw_lock(min(0.25, remaining)):
                held["value"] = True
                _lock_state["operation"] = f"solidworks_restart（抢占后重启中，最长约 {int((params.start_timeout_seconds or 120) + 30)} 秒）"
                return None
            if time.monotonic() >= deadline:
                break
        now_holder = dict(_lock_state)
        if now_holder.get("acquired_at") != holder.get("acquired_at"):
            return {"error_code": "SW_RESTART_HOLDER_CHANGED",
                    "message": ("SolidWorks 已结束，但锁已被别的排队请求接手（很可能正在冷启动 SolidWorks）；"
                                "请稍后用 solidworks_list_documents 确认，不要再次强制重启。"),
                    "holder": now_holder}
        tail = ("SolidWorks 已结束，但原请求的线程仍未退出" if killed else "SolidWorks 已不在，但原请求的线程仍占着锁")
        return {"error_code": "SW_RESTART_HOLDER_STILL_RUNNING",
                "message": (f"{tail}（等了 {params.release_wait_seconds:.0f} 秒仍占着锁）；未拉起新实例。"
                            "线程退出后再调用 solidworks_restart(confirm=true, force=true) 会拉起；"
                            "若它永远不退出，锁不会再释放，只能重启 MCP 服务。"),
                "holder": now_holder}

    connect_module = sys.modules.get("scripts.sw_connect")
    pid = getattr(connect_module, "last_connected_pid", None)
    rebuild_dirty = holder.get("review_clean_paths") if holder.get("tool") == "solidworks_review_active" else None
    try:
        cancelled = getattr(_tool_context, "cancelled", None)
        result = restart_solidworks(
            confirm=params.confirm, force=True, reason="solidworks_restart 抢占（锁被占用）",
            timeout_seconds=params.start_timeout_seconds, platform=_restart_platform(),
            on_progress=_report_progress, is_cancelled=cancelled.is_set if cancelled else None,
            only_pids=[pid] if pid else None, preempt=True, rebuild_dirty_paths=rebuild_dirty, before_kill=before_kill,
            on_kill_requested=protect_new_instance, after_kill=after_kill)
        result.setdefault("holder", holder)
        if result.get("restarted"):
            _forget_restarted_instance()
            _preempt_state.update({"until": 0.0, "pids": []})  # 新实例已注册，窗口结束
        elif result.get("status") == "blocked" and result.get("error_code") == "SW_RESTART_CONFIRM_REQUIRED":
            result["holder"] = holder
            result["message"] += "（SW 操作锁正被占用，force 会抢占：不等锁直接结束进程。）"
        return result
    finally:
        if held["value"]:
            _release_sw_lock()


@mcp.tool(
    name="solidworks_lookup_api",
    title="查证 SolidWorks API 接口",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
)
async def solidworks_lookup_api(params: SolidWorksApiLookupInput) -> str:
    """按接口或自然语言任务查证目标版本 API；只给 interface 时列出全部成员；默认按需配置依赖，可关闭自动安装和联网。"""
    from scripts.sw_api_lookup import list_members, lookup_api, lookup_task

    cancelled = threading.Event()
    try:
        kwargs = {"process_id": params.process_id, "online": not params.offline,
                  "parallel_fallback": params.parallel_fallback, "auto_install": params.auto_install,
                  "cancelled": cancelled.is_set}
        if params.task:
            result = await asyncio.to_thread(lookup_task, params.task, params.version, **kwargs)
        elif not params.member:
            result = await asyncio.to_thread(list_members, params.interface, params.version,
                                             name_filter=params.name_filter, process_id=params.process_id,
                                             cancelled=cancelled.is_set)
        else:
            result = await asyncio.to_thread(lookup_api, params.interface, params.member, params.version, **kwargs)
        return _result(result, params.response_format)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except Exception as exc:
        return _tool_error(exc, params.response_format)


def _process_private_mb(pid):
    """@brief 读取 SolidWorks 进程私有内存（Windows）；失败时返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(ProcessMemoryCounters)
        try:
            ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        finally:
            kernel32.CloseHandle(handle)
        return round(counters.PrivateUsage / (1024 * 1024), 1) if ok else None
    except Exception:
        return None


@mcp.tool(
    name="solidworks_health_check",
    title="Check SolidWorks Automation Health",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_health_check(params: SolidWorksHealthCheckInput = SolidWorksHealthCheckInput()) -> str:
    """Check Python dependencies, SolidWorks COM registration, optional live connection, and Motion typelib."""

    def op():
        missing = missing_com_dependencies()
        checks: Dict[str, Any] = {
            "python_executable": sys.executable,
            "python_version": sys.version.split()[0],
            "platform": platform.platform(),
            "missing_com_dependencies": missing,
            "solidworks_detected": solidworks_installed(),
            "server_path": str(SERVER_DIR / "server.py"),
        }
        if params.check_motion_type_library and not missing:
            _load_automation_modules()
            motion_tlb = ensure_motion_type_library(raise_on_error=False)
            checks["motion_type_library"] = motion_tlb
            checks["motion_type_library_ready"] = bool(motion_tlb)
        elif params.check_motion_type_library:
            checks["motion_type_library"] = None
            checks["motion_type_library_ready"] = False
        live_busy = None
        if params.start_solidworks and not missing:
            # 只有在线连接需要串行；依赖和注册检查不拿锁，SW 被占用时也能照常返回。
            if not _acquire_sw_lock(params.lock_timeout_seconds):
                live_busy = dict(_lock_state)
                checks["live_check"] = "skipped_busy"
                checks["holder"] = live_busy
            else:
                try:
                    _load_automation_modules()
                    _coinitialize()
                    (sw, model), auto_restart = _connect_with_auto_restart(wait_seconds=1)
                    if auto_restart:
                        checks["auto_restart"] = auto_restart
                    checks["solidworks_revision"] = get_com_member(sw, "RevisionNumber")
                    checks["active_document"] = _model_summary(model) if model else None
                    try:
                        process_id = get_com_member(sw, "GetProcessID")
                        checks["documents"] = {
                            "open_total": len(get_com_member(sw, "GetDocuments") or ()),
                            "top_level": count_top_level_documents(sw),
                            "budget": document_budget(),
                        }
                        checks["process_memory_mb"] = _process_private_mb(process_id)
                    except Exception as error:
                        checks["resource_status_error"] = str(error)
                finally:
                    _release_sw_lock()
        issues = []
        if checks["missing_com_dependencies"]:
            issues.append("Missing Python COM dependencies.")
        if not checks["solidworks_detected"]:
            issues.append("SolidWorks COM registration or installation was not detected.")
        if params.check_motion_type_library and not checks.get("motion_type_library_ready"):
            issues.append("Motion Study type library was not found; rotary motor tools may fail.")
        if checks.get("auto_restart"):
            issues.append(checks["auto_restart"]["message"])
        if live_busy is not None:
            issues.append(f"SW 正被 {_holder_label(live_busy)} 占用，已跳过在线连接检查。"
                          + _lock_suggestion(live_busy))
        return {
            "status": "ok" if not issues else "warning",
            "checks": checks,
            "issues": issues,
        }

    return _run_unlocked(op, params.response_format)


def _enumerate_solidworks_windows():
    """
    枚举 SolidWorks 顶层窗口，找出疑似模态对话框。

    返回 (main_window, dialogs)。模态对话框是 COM 调用永久阻塞的根因：SolidWorks
    在等待用户点击时不会响应 Automation 调用，而且不会超时。这里只枚举和报告，
    默认不代为点击——自动关闭对话框可能丢弃用户尚未保存的更改或接受错误的模板。
    """
    try:
        import win32gui  # type: ignore
    except Exception:
        return None, [], "win32gui 不可用，无法枚举窗口（pywin32 未安装或不完整）"

    dialogs = []
    main_window = None

    def visit(handle, _param):
        """@brief EnumWindows 回调，按窗口标题归类。"""
        nonlocal main_window
        if not win32gui.IsWindowVisible(handle):
            return True
        title = win32gui.GetWindowText(handle)
        if not title:
            return True
        class_name = win32gui.GetClassName(handle)
        if "SolidWorks" in class_name and "SldWorks" in class_name:
            main_window = {"handle": handle, "title": title, "class": class_name}
            return True
        # SolidWorks 的模态提示多为 #32770 标准对话框，标题常含版本号或功能名。
        if class_name == "#32770" and (
            "SolidWorks" in title or "SOLIDWORKS" in title
        ):
            dialogs.append({"handle": handle, "title": title, "class": class_name})
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception as exc:
        return main_window, dialogs, f"枚举窗口失败: {exc}"

    return main_window, dialogs, None


@mcp.tool(
    name="solidworks_recover",
    title="Diagnose and Recover a Blocked SolidWorks Session",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_recover(params: SolidWorksRecoverInput = SolidWorksRecoverInput()) -> str:
    """Diagnose a blocked SolidWorks session and optionally dismiss blocking modal dialogs."""

    def op():
        snapshot = dict(_lock_state)  # 不拿锁读一份快照，避免前后两次读取不一致
        probe: Dict[str, Any] = {
            "lock": {
                "acquired_at": snapshot["acquired_at"],
                "held_seconds": (
                    round(time.time() - snapshot["acquired_at"], 1)
                    if snapshot["acquired_at"]
                    else None
                ),
                "thread": snapshot["thread"],
                "operation": snapshot["operation"],
                "tool": snapshot.get("tool"),
            },
            "server_alive": True,
        }

        main_window, dialogs, window_error = _enumerate_solidworks_windows()
        probe["main_window"] = main_window
        probe["blocking_dialogs"] = dialogs
        if window_error:
            probe["window_probe_error"] = window_error

        dismissed = []
        if params.dismiss_dialogs and dialogs:
            try:
                import win32con  # type: ignore
                import win32gui  # type: ignore
            except Exception as exc:
                probe["dismiss_error"] = f"无法发送关闭消息: {exc}"
            else:
                for dialog in dialogs:
                    try:
                        # WM_CLOSE 等价于点击标题栏关闭；不自动按"确定"，
                        # 以免在模板/覆盖确认框上做出用户未授权的选择。
                        win32gui.PostMessage(dialog["handle"], win32con.WM_CLOSE, 0, 0)
                        dismissed.append(dialog["title"])
                    except Exception as exc:
                        probe["dismiss_error"] = f"{dialog['title']}: {exc}"
        probe["dismissed_dialogs"] = dismissed

        # 探测 COM 是否恢复响应。只有这一步需要串行，用 probe_timeout_seconds 试锁；
        # 上面的锁状态、窗口枚举、关对话框都不拿锁，所以 SW 真卡死时也能给出诊断。
        com_status = "not_checked"
        com_detail = None
        holder = None
        try:
            if not missing_com_dependencies():
                if _acquire_sw_lock(params.probe_timeout_seconds):
                    try:
                        _load_automation_modules()
                        _coinitialize()
                        sw, model = connect_solidworks(wait_seconds=1)
                        com_detail = {
                            "revision": get_com_member(sw, "RevisionNumber"),
                            "active_document": _model_summary(model) if model else None,
                        }
                        com_status = "responsive"
                    finally:
                        _release_sw_lock()
                else:
                    com_status = "locked"
                    holder = dict(_lock_state)
                    com_detail = "操作锁仍被占用，说明上一个操作尚未返回。"
        except Exception as exc:
            com_status = "error"
            com_detail = f"{type(exc).__name__}: {exc}"
        probe["com_status"] = com_status
        probe["com_detail"] = com_detail

        if com_status == "responsive":
            next_step = "会话正常，可以继续调用建模工具。"
        elif com_status == "locked" and str(holder.get("operation") or "").startswith(LAUNCHING_PREFIX):
            next_step = f"{holder['operation']}。请等它启动完成后重试，不要结束进程。"
        elif com_status == "locked":
            next_step = (
                "会话仍被占用。请切到 SolidWorks 窗口手动关闭对话框；若窗口无响应，"
                "在任务管理器中结束 SolidWorks 进程后重新调用 solidworks_connect。"
            )
        else:
            next_step = "COM 未恢复，建议重启 SolidWorks 后重新连接。"

        result = {
            "status": com_status,
            "probe": probe,
            "next_step": next_step,
        }
        if com_status == "locked":
            # 被占用时把“谁占着、有哪些对话框”放在顶层，调用方不用翻 probe。
            result["holder"] = holder
            result["dialogs"] = list(dialogs)
        return result

    return _run_unlocked(op, params.response_format)


@mcp.tool(
    name="solidworks_new_document",
    title="Create SolidWorks Document",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_new_document(params: SolidWorksNewDocumentInput) -> str:
    """Create a new part, assembly, or drawing document from a SolidWorks template."""

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        model = new_document(sw, params.doc_type.value, template_path=params.template_path)
        return {"status": "ok", "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_create_basic_part",
    title="Create Basic SolidWorks Part",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_create_basic_part(params: SolidWorksCreateBasicPartInput) -> str:
    """Create a simple cylinder or box part with optional color and save path."""

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        model = new_document(sw, "part")
        with sketch(model, params.plane_name) as sketch_name:
            if params.shape == BasicPartShape.CYLINDER:
                sketch_circle(model, 0.0, 0.0, mm(params.radius_mm))
            elif params.shape == BasicPartShape.BOX:
                sketch_rectangle(model, 0.0, 0.0, mm(params.width_mm), mm(params.height_mm))
            else:
                raise ValueError(f"Unsupported shape: {params.shape}")
            from scripts.sw_sketch_quality import fully_define_sketch
            sketch_quality = fully_define_sketch(model)
        feature = extrude_boss(model, sketch_name, mm(params.depth_mm))
        appearance_ok = None
        if params.color:
            appearance_ok = set_document_appearance(model, params.color)
        save_ok = None
        if params.output_path:
            save_ok = save_document(model, params.output_path)
        rebuild_ok = bool(model.ForceRebuild3(False))
        return {
            "status": "ok",
            "shape": params.shape.value,
            "sketch_quality": sketch_quality,
            "rebuild_ok": rebuild_ok,
            "feature_created": feature is not None,
            "feature_name": get_com_member(feature, "Name") if feature else None,
            "appearance_ok": appearance_ok,
            "saved": save_ok,
            "output_path": str(Path(os.path.expandvars(params.output_path)).expanduser().resolve()) if params.output_path else None,
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


def _edge_spec_from(params) -> Dict[str, Any]:
    """Build a semantic edge filter spec from a fillet/chamfer input model."""
    spec: Dict[str, Any] = {"axis": params.axis}
    if getattr(params, "convex_only", False):
        spec["convex_only"] = True
    if getattr(params, "concave_only", False):
        spec["concave_only"] = True
    for field in ("min_length_mm", "max_length_mm"):
        value = getattr(params, field, None)
        if value is not None:
            spec[field] = value
    return spec


def _run_feature_with_edges(params, edge_spec, create_feature):
    """
    Select edges by geometry, then create an edge-based feature.

    A feature tool must never fall through to "operate on whatever is currently
    selected": that silently fillets the wrong edges. So this helper refuses to
    create the feature when nothing matched, and always clears the selection
    afterwards so the next tool starts from a known state.
    """
    sw, model = _active_part_required()
    selection = select_edges(model, edge_spec)

    payload: Dict[str, Any] = {
        "status": selection["status"],
        "edge_spec": edge_spec,
        "selected_count": selection.get("selected_count", 0),
        "selected_edges": selection.get("selected", [])[:50],
    }
    if selection.get("rejected_count"):
        payload["rejected_count"] = selection["rejected_count"]
        payload["rejected_sample"] = selection.get("rejected_sample", [])[:10]
    if selection.get("errors"):
        payload["errors"] = selection["errors"][:10]

    if selection["status"] != "ok":
        payload["suggestion"] = (
            "No edges matched. Call solidworks_list_edges to see the available edges, "
            "then widen axis/length/convexity filters."
        )
        return payload

    if params.dry_run:
        payload["dry_run"] = True
        payload["note"] = "Edges match; no feature was created because dry_run=True."
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        return payload

    try:
        feature = create_feature(model, selection)
    finally:
        try:
            model.ClearSelection2(True)
        except Exception:
            pass

    payload["feature_created"] = feature is not None
    payload["feature_name"] = get_com_member(feature, "Name") if feature else None
    if feature is None:
        payload["status"] = "error"
        payload["suggestion"] = (
            "Edges were selected but the feature did not build. The most common cause is an "
            "oversized radius/distance causing self-intersection — reduce the value and retry."
        )
    elif payload["status"] != "ok":
        payload["status"] = "warn"
    return payload


@mcp.tool(
    name="solidworks_list_edges",
    title="List SolidWorks Model Edges",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_list_edges(params: SolidWorksEdgeInspectionInput = SolidWorksEdgeInspectionInput()) -> str:
    """List model edges with geometry (length, midpoint, direction, diameter, convexity).

    Use this before fillet/chamfer to find out what edge filters will match. Do not guess
    edge names: SelectByID2 edge names depend on coordinates that change whenever the model
    is edited.

    Large imported parts: the scan stops at timeout_s and returns what it has with
    partial=true. With more than max_unfiltered_edges edges and no filter, only a summary is
    returned. Narrow with bbox_filter / face_filter, and page with limit/offset (next_offset).
    """

    def op():
        sw, model = _active_part_required()
        return list_model_edges(
            model,
            axis=params.axis,
            circular=params.circular,
            diameter_mm=params.diameter_mm,
            diameter_tolerance_mm=params.diameter_tolerance_mm,
            min_length_mm=params.min_length_mm,
            max_length_mm=params.max_length_mm,
            bbox_mm=params.bbox_filter,
            face_type=params.face_filter,
            offset=params.offset,
            limit=params.limit,
            scan_from=params.scan_from,
            include_convexity=params.include_convexity,
            timeout_s=params.timeout_s,
            max_unfiltered_edges=params.max_unfiltered_edges,
        )

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_sketch_and_extrude",
    title="Sketch a Profile and Extrude It",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_sketch_and_extrude(params: SolidWorksSketchOnPlaneInput) -> str:
    """Draw a circle, rectangle, slot, or polygon on a plane and extrude it as a boss or cut.

    This is the main modeling entry point: one call creates a sketch and the feature built
    from it, so the sketch object reference is never lost between calls.

    Position: center/corner/slot-end x_mm/y_mm fields are sketch coordinates (the sketch's own
    X/Y axes). On a reference plane or a face give the *_model_mm fields instead (model-space
    points, converted into the sketch; circle and slot positions are read back and must match).
    With face_point_mm and no center the profile is centered on that point. On non-standard
    planes the result's sketch_plane gives the sketch frame (origin, x/y axes, normal) and each
    point in both sketch and model coordinates.
    """

    def op():
        sw, model = _active_part_required()

        if params.shape == "circle" and params.radius_mm is None:
            raise ValueError("shape='circle' requires radius_mm.")
        if params.shape == "rectangle" and (params.width_mm is None or params.height_mm is None):
            raise ValueError("shape='rectangle' requires width_mm and height_mm.")
        center = _model_or_sketch_point(params, "center_model_mm", "center_x_mm", "center_y_mm", default_to_face=True)
        corner2 = _model_or_sketch_point(params, "corner2_model_mm", "corner_x2_mm", "corner_y2_mm")
        slot_end = _model_or_sketch_point(params, "slot_end_model_mm", "slot_end_x_mm", "slot_end_y_mm")
        if params.shape == "corner_rectangle" and corner2 is None:
            raise ValueError("shape='corner_rectangle' requires corner_x2_mm and corner_y2_mm (or corner2_model_mm).")
        if params.shape == "slot" and slot_end is None:
            raise ValueError("shape='slot' requires slot_end_x_mm, slot_end_y_mm (or slot_end_model_mm) and radius_mm.")
        if params.shape == "slot" and params.radius_mm is None:
            raise ValueError("shape='slot' requires radius_mm (slot half-width).")

        named = _check_named_dimensions(params.shape, params.named_dimensions)
        named_results = {}
        profile_names = {k: v for k, v in named.items() if k != "depth"}
        prompt_original = None
        if profile_names:
            # 画草图之前读选项原值：读不到就直接报错，不留下没有特征的草图
            from scripts.sw_part import read_dimension_prompt
            prompt_original = read_dimension_prompt(sw)
        plane = _sketch_plane_arg(params)
        points = [center] + ([corner2] if params.shape == "corner_rectangle" else []) + (
            [slot_end] if params.shape == "slot" else [])
        sketch_ref = None
        try:
            with sketch(model, plane) as sketch_ref:
                # 模型坐标点在这里按草图坐标系换算；非标准面时顺带返回草图坐标系
                active = getattr(sketch_ref, "sketch", None)
                if active is None and not sw_ref_plane.is_standard_plane(plane):
                    active = get_com_member(model.SketchManager, "ActiveSketch")
                sketch_xy, placement = sw_ref_plane.place_points(active, points, plane)
                (cx, cy) = sketch_xy[0]
                segments = None
                if params.shape == "circle":
                    segments = sketch_circle(model, cx, cy, mm(params.radius_mm))
                elif params.shape == "rectangle":
                    segments = sketch_rectangle(model, cx, cy, mm(params.width_mm), mm(params.height_mm))
                elif params.shape == "corner_rectangle":
                    segments = sketch_corner_rectangle(model, cx, cy, sketch_xy[1][0], sketch_xy[1][1])
                elif params.shape == "slot":
                    sketch_slot(model, cx, cy, sketch_xy[1][0], sketch_xy[1][1], mm(params.radius_mm))
                elif params.shape == "polygon":
                    sketch_polygon(model, cx, cy, mm(params.radius_mm or 10.0), params.sides)
                # 命名尺寸先加，再 fully_define：自动补的尺寸只补剩下的自由度
                if profile_names:
                    from scripts.sw_part import add_profile_named_dimensions, dimension_prompt_off
                    with dimension_prompt_off(sw, prompt_original):
                        named_results.update(add_profile_named_dimensions(
                            model, params.shape, segments, profile_names,
                            center=(cx, cy), radius=mm(params.radius_mm) if params.radius_mm else None))
                sketch_quality = None
                if params.fully_define:
                    from scripts.sw_sketch_quality import fully_define_sketch
                    try:
                        sketch_quality = fully_define_sketch(model)
                    except Exception as error:
                        sketch_quality = {"status": "error", "error": str(error)}
        except sw_ref_plane.RefPlaneError as error:
            # 草图里按模型坐标换算失败：退出草图后留下空草图，尽力删掉
            if sketch_ref is not None:
                sw_ref_plane.discard_sketch_after_error(model, sketch_ref, error)
            raise

        # 318 实测：direction=True 时凸台逆草图法向、切除顺草图法向；面上草图法向朝外，默认取 False
        direction = _face_cut_into_material(params, "direction", False)
        check_boss = not params.cut
        volume_before = _safe_volume_mm3(model) if check_boss else None
        if params.midplane and params.cut:
            feature = extrude_cut_midplane(model, sketch_ref, mm(params.depth_mm))
        elif params.midplane:
            feature = extrude_midplane(model, sketch_ref, mm(params.depth_mm))
        elif params.cut:
            feature = extrude_cut(model, sketch_ref, mm(params.depth_mm), direction=direction, flip=params.flip)
        else:
            feature = extrude_boss(model, sketch_ref, mm(params.depth_mm), direction=direction)

        if feature is None:
            return {
                "status": "error",
                "shape": params.shape,
                "feature_created": False,
                "sketch_name": str(sketch_ref),
                **({"sketch_plane": sw_ref_plane.public_placement(placement)} if placement is not None else {}),
                "suggestion": (
                    "The sketch was created but the feature did not build. Check that the profile is "
                    "closed and does not self-intersect, and that the depth is non-zero in the "
                    "extrude direction."
                ),
            }

        # 按 feature_name 改名并回读；改名失败（重名等）不报错，放进 warnings，返回实际名字
        warnings = []
        if params.feature_name:
            # 复用孔工具的改名回读（失败时返回当前实际名称，不抛错）
            feature_name_of = importlib.import_module("scripts.sw_hole_features")._feature_name
            actual_name = str(feature_name_of(feature, params.feature_name))
            if actual_name != params.feature_name:
                warnings.append(
                    f"特征未能改名为 {params.feature_name!r}（可能重名），实际名称是 {actual_name!r}。")

        if "depth" in named:
            from scripts.sw_part import name_feature_dimension
            try:
                named_results["depth"] = name_feature_dimension(
                    model, str(get_com_member(feature, "Name")), named["depth"])
            except Exception as error:
                named_results["depth"] = {"name": named["depth"], "error": str(error)}
        named_warnings = _named_dimension_warnings(named_results)

        # 按模型坐标给的圆心、槽端回读圆柱面轴核对；对不上报错（特征已建，提示删除）
        checks = None
        if params.shape in ("circle", "slot"):
            checks = sw_ref_plane.check_feature_axes(
                feature, placement, mm(params.radius_mm), str(get_com_member(feature, "Name")))
        volume_fields = {}
        if check_boss:
            volume_fields, volume_error = _boss_volume_check(
                model, volume_before, _boss_theory_volume_mm3(params, sketch_xy), feature,
                params.fail_on_no_volume_change)
            if volume_error is not None:
                volume_error.update(shape=params.shape, sketch_name=str(sketch_ref))
                return volume_error
        sketch_plane = sw_ref_plane.public_placement(placement)
        if sketch_plane is not None:
            if params.face_point_mm is not None:
                sketch_plane["face_point_mm"] = list(params.face_point_mm)
            if checks is not None:
                sketch_plane["axis_check"] = checks
        warnings = warnings + volume_fields.pop("warnings", []) + named_warnings
        status = volume_fields.pop("status", "ok")
        if named_warnings and status == "ok":
            status = "warning"
        return {
            "status": status,
            "shape": params.shape,
            "feature_created": True,
            "feature_name": get_com_member(feature, "Name"),
            **volume_fields,
            **({"warnings": warnings} if warnings else {}),
            "sketch_name": str(sketch_ref),
            "depth_mm": params.depth_mm,
            "operation": "cut" if params.cut else ("midplane" if params.midplane else "boss"),
            "fully_defined": bool(sketch_quality and sketch_quality.get("status") == "pass"),
            "sketch_quality": sketch_quality,
            **({"named_dimensions": named_results} if named else {}),
            "dimensions": list_feature_dimensions(model, str(sketch_ref)),
            "feature_dimensions": list_feature_dimensions(model, str(get_com_member(feature, "Name"))),
            "document": _model_summary(model),
            **({"sketch_plane": sketch_plane} if sketch_plane is not None else {}),
        }

    return _run_locked(op, params.response_format)


_NAMED_DIMENSION_ROLES = {
    "rectangle": ("width", "height", "depth"),
    "corner_rectangle": ("width", "height", "depth"),
    "circle": ("diameter", "depth"),
    "slot": ("depth",),
    "polygon": ("depth",),
}


def _check_named_dimensions(shape, named):
    """校验 named_dimensions：角色要和形状对得上，名字不能带 @、不能重复。画图前就报错。"""
    if not named:
        return {}
    from scripts.sw_part import check_dimension_name
    allowed = _NAMED_DIMENSION_ROLES.get(shape, ("depth",))
    result = {}
    for role, name in named.items():
        key = str(role).strip().lower()
        if key not in allowed:
            raise ValueError(
                f"named_dimensions 的 {role!r} 不适用于 shape={shape!r}，可用的是 {', '.join(allowed)}。")
        if key in result:
            raise ValueError(f"named_dimensions 的键 {role!r} 和另一个键重复（不分大小写），每个角色只能给一个名字。")
        result[key] = check_dimension_name(name)
    names = [value.lower() for value in result.values()]
    duplicated = sorted({value for value in names if names.count(value) > 1})
    if duplicated:
        raise ValueError(f"named_dimensions 里的尺寸名重复：{', '.join(duplicated)}。")
    return result


def _named_dimension_warnings(results):
    """命名尺寸没加上、没改上名或被判成从动时给出提示。"""
    warnings = []
    for role, item in results.items():
        name = item.get("name")
        if item.get("error"):
            warnings.append(f"命名尺寸 {role}={name!r} 没加上：{item['error']}")
        elif item.get("renamed") is False:
            warnings.append(
                f"尺寸 {role} 没能改名为 {name!r}（可能重名），实际是 {item.get('full_name')!r}。")
        if item.get("driving") is False:
            warnings.append(
                f"尺寸 {item.get('full_name') or name!r} 和已有约束冲突，SolidWorks 把它当成从动尺寸，"
                "update_dimension 改不了它。")
    return warnings


@mcp.tool(
    name="solidworks_extrude_sketch",
    title="Extrude An Existing Sketch",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_extrude_sketch(params: SolidWorksExtrudeSketchInput) -> str:
    """Extrude an existing sketch, so a deleted feature can be recreated without redrawing or rebuilding."""

    def op():
        _sw, model, scope = _active_edit_model(params.component)
        depth = mm(params.depth_mm)
        check_boss = not params.cut
        volume_before = _safe_volume_mm3(model) if check_boss else None
        if params.cut and params.midplane:
            feature = extrude_cut_midplane(model, params.sketch_name, depth, direction=params.direction, flip=params.flip)
        elif params.cut:
            feature = extrude_cut(model, params.sketch_name, depth, direction=params.direction, flip=params.flip)
        elif params.midplane:
            feature = extrude_midplane(model, params.sketch_name, depth)
        else:
            feature = extrude_boss(model, params.sketch_name, depth, direction=params.direction)
        if feature is None:
            return {
                "status": "error",
                "sketch_name": params.sketch_name,
                "feature_created": False,
                "suggestion": "Check that the sketch is closed and the depth/direction reaches existing material.",
                "scope": scope,
                "document": _model_summary(model),
            }
        feature_name = str(get_com_member(feature, "Name") or "")
        volume_fields = {}
        if check_boss:
            # 已有草图的形状未知，没有理论增量，只认体积几乎没变
            volume_fields, volume_error = _boss_volume_check(
                model, volume_before, None, feature, params.fail_on_no_volume_change)
            if volume_error is not None:
                volume_error.update(sketch_name=params.sketch_name, scope=scope)
                return volume_error
        return {
            "status": volume_fields.pop("status", "ok"),
            "feature_created": True,
            "feature_name": feature_name,
            **volume_fields,
            "sketch_name": params.sketch_name,
            "operation": "cut" if params.cut else ("midplane" if params.midplane else "boss"),
            "dimensions": list_feature_dimensions(model, feature_name),
            "scope": scope,
            "component": params.component or None,
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_revolve",
    title="Revolve a Sketch Profile",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_revolve(params: SolidWorksRevolveInput) -> str:
    """Revolve a profile to add or remove material and check the signed volume change."""

    def op():
        _, model = _active_part_required()
        before = _safe_volume_mm3(model)
        create = revolve_cut if params.cut else revolve_boss
        feature = create(model, params.sketch_name, math.radians(params.angle_deg),
                         params.axis_sketch_name, reverse=params.reverse_direction)
        after = _safe_volume_mm3(model)
        delta = None if before is None or after is None else after - before
        result = {
            "status": "ok",
            "operation": "cut" if params.cut else "boss",
            "feature_created": True,
            "feature_name": get_com_member(feature, "Name"),
            "angle_deg": params.angle_deg,
            "volume_before_mm3": before,
            "volume_after_mm3": after,
            "volume_delta_mm3": delta,
            "volume_check": "unavailable" if delta is None else "ok",
            "document": _model_summary(model),
        }
        if delta is None or (-delta if params.cut else delta) >= _volume_threshold_mm3(before):
            return result

        hint = ("旋转切除未有效减少体积，检查草图绕轴旋转后是否与实体相交，或旋转方向是否反了。"
                if params.cut else "旋转凸台未有效增加体积，检查轮廓是否完全落在已有材料中。")
        message = f"{hint} volume_before_mm3={before}, volume_after_mm3={after}, volume_delta_mm3={delta}"
        strict = params.fail_on_no_volume_change
        if strict is None:
            strict = params.cut
        if not strict:
            return {**result, "status": "warning", "volume_check": "no_change", "warning": message}

        # Select only the returned feature. Zero excludes absorbed sketches and children.
        try:
            model.ClearSelection2(True)
            try:
                deleted = feature.Select2(False, 0) and model.Extension.DeleteSelection2(0)
            finally:
                model.ClearSelection2(True)
        except Exception as exc:
            raise RuntimeError(f"{message} 回滚失败，{result['feature_name']}: {exc}") from exc
        rollback = "已回滚，保留草图" if deleted else "回滚失败，请检查特征树"
        raise RuntimeError(f"{message} {result['feature_name']} {rollback}")

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_fillet",
    title="Fillet Edges Selected by Geometry",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_fillet(params: SolidWorksFilletInput) -> str:
    """Round the edges that match geometric filters (axis, length, convexity).

    Use dry_run=True first to confirm which edges match. Edge names produced by
    SelectByID2 are coordinate-based and break as soon as the model is edited, so
    this tool selects by B-Rep geometry instead.
    """

    def op():
        edge_spec = _edge_spec_from(params)
        return _run_feature_with_edges(
            params, edge_spec,
            lambda model, selection: fillet(model, mm(params.radius_mm)),
        )

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_chamfer",
    title="Chamfer Edges Selected by Geometry",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_chamfer(params: SolidWorksChamferInput) -> str:
    """Chamfer the edges that match geometric filters (axis, convexity)."""

    def op():
        edge_spec = _edge_spec_from(params)
        return _run_feature_with_edges(
            params, edge_spec,
            lambda model, selection: chamfer(model, mm(params.distance_mm), params.angle_deg),
        )

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_shell",
    title="Shell the Active Part",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_shell(params: SolidWorksShellInput) -> str:
    """Hollow out the active part with a uniform wall thickness."""

    def op():
        sw, model = _active_part_required()
        faces = None
        if params.face_to_remove:
            try:
                model.ClearSelection2(True)
                model.Extension.SelectByID2(params.face_to_remove, "FACE", 0, 0, 0, False, 0,
                                            create_empty_dispatch_variant(), 0)
                faces = None
            except Exception as exc:
                return {
                    "status": "error",
                    "suggestion": f"Could not select face {params.face_to_remove!r}: {exc}. "
                                  "Use solidworks_list_edges / the SolidWorks UI to confirm the face name.",
                }
        feature = shell(model, mm(params.thickness_mm), faces)
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        if feature is None:
            return {
                "status": "error",
                "feature_created": False,
                "suggestion": (
                    "Shell failed. Thickness is usually too large relative to the smallest local "
                    "radius or wall; reduce thickness_mm."
                ),
            }
        return {
            "status": "ok",
            "feature_created": True,
            "feature_name": get_com_member(feature, "Name"),
            "thickness_mm": params.thickness_mm,
            "open_face": params.face_to_remove,
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_pattern",
    title="Pattern a Feature",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_pattern(params: SolidWorksPatternInput) -> str:
    """Create a linear or circular pattern of an existing feature (e.g. a hole or boss)."""

    def op():
        sw, model = _active_part_required()
        if params.pattern_type == "linear":
            direction = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}[params.direction]
            feature = linear_pattern(
                model, params.feature_name,
                direction[0], direction[1], direction[2],
                mm(params.spacing_mm), params.count,
            )
        else:
            if not params.axis_name:
                return {
                    "status": "error",
                    "suggestion": "Circular pattern requires axis_name (a reference axis or a circular edge).",
                }
            feature = circular_pattern(
                model, params.feature_name, params.axis_name,
                math.radians(params.angle_deg), params.count, params.equal_spacing,
            )
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        if feature is None:
            return {
                "status": "error",
                "feature_created": False,
                "suggestion": (
                    f"Pattern failed for feature {params.feature_name!r}. Confirm the feature name exists "
                    "(solidworks_inspect_configurations or the FeatureManager tree) and that the seed "
                    "feature has a valid direction/axis."
                ),
            }
        return {
            "status": "ok",
            "feature_created": True,
            "feature_name": get_com_member(feature, "Name"),
            "pattern_type": params.pattern_type,
            "count": params.count,
            "seed_feature": params.feature_name,
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_mirror_feature",
    title="Mirror a Feature About a Plane",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_mirror_feature(params: SolidWorksMirrorInput) -> str:
    """Mirror an existing feature about a reference plane."""

    def op():
        sw, model = _active_part_required()
        feature = mirror_feature(model, params.feature_name, params.mirror_plane_name)
        try:
            model.ClearSelection2(True)
        except Exception:
            pass
        if feature is None:
            return {
                "status": "error",
                "feature_created": False,
                "suggestion": (
                    f"Mirror failed. Confirm {params.feature_name!r} exists and "
                    f"{params.mirror_plane_name!r} is a valid plane."
                ),
            }
        return {
            "status": "ok",
            "feature_created": True,
            "feature_name": get_com_member(feature, "Name"),
            "mirror_plane": params.mirror_plane_name,
            "source_feature": params.feature_name,
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_mass_properties",
    title="Read Mass Properties",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_mass_properties(params: SolidWorksMassPropertiesInput = SolidWorksMassPropertiesInput()) -> str:
    """Read mass, volume, surface area, centre of mass, and inertia of the active document.

    If the document has no material assigned, SolidWorks falls back to its default density,
    so the reported mass is flagged as unreliable rather than silently returned as fact.
    """

    def op():
        sw, model = _active_model_required()
        result = collect_mass_properties(model, density_kg_m3=params.density_kg_m3)
        result["status"] = "warn" if result.get("errors") else "ok"
        result["document"] = _model_summary(model)
        if not result.get("material_assigned"):
            result["suggestion"] = (
                "Assign a material in the document (or pass density_kg_m3) before using mass for "
                "engineering decisions such as motor sizing or shipping weight."
            )
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_bounding_box",
    title="Read Bounding Box",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_bounding_box(params: SolidWorksBoundingBoxInput = SolidWorksBoundingBoxInput()) -> str:
    """Read the active document's approximate bounding box in millimetres.

    Use for rough sizing only. For dimensional tolerance checks, use exact part extents.
    """

    def op():
        sw, model = _active_model_required()
        result = collect_bounding_box(model)
        result["status"] = "warn" if result.get("errors") else "ok"
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_interference_check",
    title="Check Assembly Interference",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_interference_check(params: SolidWorksInterferenceInput = SolidWorksInterferenceInput()) -> str:
    """Run interference detection on the active assembly and report volumes and assembly-space bounds.

    Each item includes bounds_mm (min, max, size, center) or null. bounds_source identifies
    the interference body, an approximate component box intersection, or unavailable data.
    Check marked_dirty and dirty_warning before closing. This tool never saves the assembly.

    Always requires human review: zero interferences does not prove the assembly is correct
    (suppressed components are skipped), and non-zero interferences are not always defects
    (press fits and weldments interfere by design).
    """

    def op():
        sw, asm_model = _active_assembly_required()
        result = inspect_interference(
            asm_model,
            treat_subassemblies_as_components=params.treat_subassemblies_as_components,
            treat_coincidence_as_interference=params.treat_coincidence_as_interference,
        )
        result = sw_output_summary.shape_interference(
            result, summary_only=params.summary_only, limit=params.limit,
            offset=params.offset, name_filter=params.name_filter)
        result["document"] = _model_summary(asm_model)
        result["review_note"] = (
            "Interference results require engineering review: suppression state, press fits, and "
            "weldments all affect interpretation."
        )
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_document_units",
    title="Read or Set Document Units",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_document_units(params: SolidWorksUnitsInput = SolidWorksUnitsInput()) -> str:
    """Read the active document's linear and angular units, and optionally change them.

    Mixed metric/imperial documents are a common source of 25.4x errors. Read the units
    before trusting any dimension value another tool reports.
    """

    def op():
        sw, model = _active_model_required()
        changes = []

        def read_pref(preference):
            try:
                return sw.GetUserPreferenceIntegerValue(preference)
            except Exception as exc:
                return f"<unreadable: {exc}>"

        before = {
            "linear_unit_enum": read_pref(SW_UNITS_LINEAR_PREF),
            "angular_unit_enum": read_pref(SW_UNITS_ANGULAR_PREF),
            "decimals": read_pref(SW_UNITS_DECIMALS_PREF),
        }
        before["linear_unit"] = _LINEAR_UNIT_BY_ENUM.get(before["linear_unit_enum"])
        before["angular_unit"] = _ANGULAR_UNIT_BY_ENUM.get(before["angular_unit_enum"])

        if params.linear_unit is not None:
            enum_value = _LINEAR_UNIT_ENUM.get(params.linear_unit)
            if enum_value is None:
                return {"status": "error", "suggestion": f"Unsupported linear_unit {params.linear_unit!r}."}
            sw.SetUserPreferenceIntegerValue(SW_UNITS_LINEAR_PREF, enum_value)
            changes.append(f"linear_unit -> {params.linear_unit}")

        if params.angular_unit is not None:
            enum_value = _ANGULAR_UNIT_ENUM.get(params.angular_unit)
            if enum_value is None:
                return {"status": "error", "suggestion": f"Unsupported angular_unit {params.angular_unit!r}."}
            sw.SetUserPreferenceIntegerValue(SW_UNITS_ANGULAR_PREF, enum_value)
            changes.append(f"angular_unit -> {params.angular_unit}")

        if params.decimals is not None:
            sw.SetUserPreferenceIntegerValue(SW_UNITS_DECIMALS_PREF, int(params.decimals))
            changes.append(f"decimals -> {params.decimals}")

        after = {}
        if changes:
            after = {
                "linear_unit_enum": read_pref(SW_UNITS_LINEAR_PREF),
                "angular_unit_enum": read_pref(SW_UNITS_ANGULAR_PREF),
                "decimals": read_pref(SW_UNITS_DECIMALS_PREF),
            }
            after["linear_unit"] = _LINEAR_UNIT_BY_ENUM.get(after["linear_unit_enum"])
            after["angular_unit"] = _ANGULAR_UNIT_BY_ENUM.get(after["angular_unit_enum"])

        return {
            "status": "ok",
            "units_before": before,
            "changes_applied": changes,
            "units_after": after or None,
            "document": _model_summary(model),
            "note": "SolidWorks API calls always use metres and radians; these units affect display and drawings only.",
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="design_spec_validate",
    title="Validate a Design Spec",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def design_spec_validate(params: DesignSpecValidateInput) -> str:
    """Validate a design spec JSON file without touching SolidWorks.

    Returns every problem at once (not just the first) plus manufacturing warnings such as
    a fillet radius exceeding half the plate thickness.
    """
    result = load_design_spec(params.spec_path)
    return _result(result, params.response_format)


@mcp.tool(
    name="design_spec_build",
    title="Build a Part From a Design Spec",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def design_spec_build(params: DesignSpecBuildInput) -> str:
    """Build a SolidWorks part from a validated design spec file.

    This is the reproducible-design entry point: the spec file is the version-controlled
    source of truth, and each run produces the same feature structure and reports back the
    measured geometry so the result can be checked against the spec's verify section.
    """

    def op():
        validation = load_design_spec(params.spec_path)
        if validation["status"] != "ok":
            validation["suggestion"] = (
                "Fix the spec errors and retry. Call design_spec_validate to iterate without "
                "creating a document."
            )
            return validation

        normalized = validation["normalized"]
        sw, _ = connect_solidworks(wait_seconds=1)
        model = new_document(sw, "part", params.template_path)

        try:
            model.ClearSelection2(True)
        except Exception:
            pass

        audit = build_from_spec(
            model, normalized,
            apply_fillets=params.apply_fillets,
            verify_geometry=params.verify_geometry,
        )

        saved = None
        resolved_output = None
        if params.output_path:
            resolved_output = str(Path(os.path.expandvars(params.output_path)).expanduser().resolve())
            saved = save_document(model, resolved_output)

        audit["spec_path"] = validation.get("source_path")
        audit["part_name"] = normalized["part_name"]
        audit["spec_warnings"] = validation.get("warnings", [])
        audit["saved"] = saved
        audit["output_path"] = resolved_output
        audit["document"] = _model_summary(model)
        if params.output_path and not saved:
            audit["errors"].append(f"模型已构建但保存失败: {resolved_output}")
            audit["status"] = "error"
        return audit

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_open_document",
    title="Open SolidWorks Document",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_open_document(params: SolidWorksOpenDocumentInput) -> str:
    """Open a SolidWorks document by absolute path and make it the active document. Returns load_warnings and needs_rebuild, plus session pending documents for assemblies. reused=true means it was already open; fails if it cannot be activated."""

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        state: Dict[str, Any] = {}
        model = open_document(
            sw,
            params.path,
            read_only=params.read_only,
            silent=params.silent,
            raise_on_error=True,
            state=state,
        )
        document = _model_summary(model)
        if document["type"] == 2:
            pending = [_model_summary(doc) for doc in sw_documents.read_open_documents(sw)
                       if sw_documents.read_needs_rebuild(doc)]
            state.update(needs_rebuild_count=len(pending), needs_rebuild_documents=pending)
        return {"status": "ok", "document": document, **state}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_list_documents",
    title="List Open SolidWorks Documents",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_list_documents(params: SolidWorksListDocumentsInput = SolidWorksListDocumentsInput()) -> str:
    """List open documents (title, path, unsaved flag, needs_rebuild, visible). With more than a few documents the default is a compact paged list (limit/offset/name_filter); detail=true adds type, read-only, active and top_level. top_level=false means the document is a component of some open assembly (it may still have its own window)."""

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        result = sw_output_summary.shape_documents(
            list_open_documents(sw, with_visible=True), summary_only=params.summary_only,
            detail=params.detail, limit=params.limit, offset=params.offset, name_filter=params.name_filter)
        result["status"] = "ok"
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_activate_document",
    title="Activate Open SolidWorks Document",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_activate_document(params: SolidWorksActivateDocumentInput) -> str:
    """Bring an already-open document to the foreground (by full path or unique file name) and verify ActiveDoc; optionally open it first (full path only)."""

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        return activate_open_document(
            sw,
            params.path,
            open_if_needed=params.open_if_needed,
            open_fn=lambda app, p: open_document(app, p, silent=True, raise_on_error=True),
        )

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_add_component",
    title="Add Component To Active Assembly",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_add_component(params: SolidWorksAddComponentInput) -> str:
    """Add an existing part/subassembly to the active assembly, optionally rotated (rot3x3) and fixed."""

    def op():
        sw, asm = _active_assembly_required()
        add_errors = []
        component = assembly_add_component(
            asm,
            params.path,
            mm(params.x_mm),
            mm(params.y_mm),
            mm(params.z_mm),
            config_name=params.config_name,
            sw=sw,
            error_sink=add_errors,
        )
        if component is None:
            raise RuntimeError(f"AddComponent failed: {params.path}（{add_errors[-1] if add_errors else '未知步骤'}）")
        resolve_component(component)
        fixed = None
        transform = None
        if params.rot3x3 is not None:
            ops = sw_component_state.ComponentOps(make_transform=assembly_create_math_transform)
            transform = sw_component_state.place_inserted_component(
                sw, asm, ops, component, [params.x_mm, params.y_mm, params.z_mm], params.rot3x3,
                fix_after=params.fix_component)
            fixed = transform["fixed"]
        elif params.fix_component:
            fixed = _set_component_fixed(asm, component, fixed=True)
        return {
            "status": "ok",
            "component": _component_summary(component),
            "fixed": fixed,
            "transform": transform,
            "component_count": len(get_components(asm)),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_component_fixed",
    title="Fix Or Float Assembly Component",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_set_component_fixed(params: SolidWorksSetComponentFixedInput) -> str:
    """Fix or float a component in the active assembly by component name keyword; returns before/after fixed (read back from IsFixed)."""

    def op():
        _sw, asm = _active_assembly_required()
        component = find_component_by_name(asm, params.component_keyword)
        result = sw_component_state.set_fixed_with_readback(
            asm, component, params.fixed, lambda a, c, f: _set_component_fixed(a, c, fixed=f))
        return {
            **result,
            "component": _component_summary(component),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


def _component_state_target(params):
    """Resolve the target assembly; under a bound document only the bound active one is allowed."""
    if has_bound_document() or not params.assembly_path:
        sw, active = _active_model_required()
        if params.assembly_path:
            same = os.path.normcase(os.path.normpath(str(get_com_member(active, "GetPathName"))))
            if same != os.path.normcase(os.path.normpath(params.assembly_path)):
                raise RuntimeError("已绑定文档时 assembly_path 必须是当前激活的装配体。")
        return sw, sw_component_state.resolve_assembly(sw, active, None)
    sw, _model = connect_solidworks(wait_seconds=1)
    return sw, sw_component_state.resolve_assembly(sw, None, params.assembly_path)


@mcp.tool(
    name="solidworks_list_components",
    title="List Assembly Components",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_list_components(params: SolidWorksListComponentsInput = SolidWorksListComponentsInput()) -> str:
    """List components with name/path/config/suppressed/hidden/fixed/xyz_mm/rot3x3 (read-only)."""

    def op():
        _sw, asm = _component_state_target(params)
        result = sw_component_state.list_components(
            asm, sw_component_state.ComponentOps(), params.name_filter, params.recursive, params.limit,
            params.offset, params.summary_only)
        return {"status": "ok", **result, "document": _model_summary(asm)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_get_selection",
    title="Get Current Selection",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_get_selection(params: SolidWorksGetSelectionInput = SolidWorksGetSelectionInput()) -> str:
    """Read the active document's current selection: type, owning component, selection point (mm), face/edge geometry, feature (read-only). Items picked in the FeatureManager tree have no valid selection point (null)."""

    def op():
        _sw, model = _active_model_required()
        result = sw_selection.get_selection(model, params.max_items)
        return {"status": "ok", **result, "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_measure_clearance",
    title="Measure Clearance Between Components",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_measure_clearance(params: SolidWorksMeasureClearanceInput) -> str:
    """Shortest distance (mm) and closest points (assembly coords, mm) between two groups of components, plus which pair it falls between. Optional poses temporarily move a top-level group_a component or group_b subassembly through a batch of transforms, then restore it (read back); nothing is saved."""

    def op():
        sw, asm = _component_state_target(params)
        poses = [p.model_dump(exclude_none=True) for p in params.poses] if params.poses else None
        result = sw_clearance.measure_clearance(
            sw, asm, sw_component_state.ComponentOps(), params.group_a, params.group_b,
            bodies_a=params.bodies_a, bodies_b=params.bodies_b,
            pose_component=params.pose_component, poses=poses)
        return {"status": "ok", **result, "document": _model_summary(asm)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_component_state",
    title="Set Assembly Component State",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_set_component_state(params: SolidWorksSetComponentStateInput) -> str:
    """Move or rotate an existing assembly component (absolute xyz_mm/rot3x3, or relative delta_mm), and hide/show or suppress/resolve it.

    Use this tool to move or rotate an existing component. A fixed component is unfixed, moved and re-fixed
    automatically (keep_fixed=True). The result is read back; if the position did not change (mate-constrained)
    it errors and lists the component's mates. Components inside a sub-assembly are rejected. Returns before/after values."""

    def op():
        sw, asm = _component_state_target(params)
        result = sw_component_state.set_component_state(
            sw, asm, sw_component_state.ComponentOps(), params.component,
            hidden=params.hidden, suppressed=params.suppressed,
            xyz_mm=params.xyz_mm, rot3x3=params.rot3x3,
            delta_mm=params.delta_mm, keep_fixed=params.keep_fixed)
        return {"status": "ok", **result, "document": _model_summary(asm)}

    return _run_locked(op, params.response_format)


def _insert_imported_part(sw, asm, path, params):
    """把导入后存好的新零件插入装配体：位置按零件原点放，默认单位旋转（与 solidworks_add_component 同一套流程）。"""
    component = assembly_add_component(
        asm, path, mm(params.x_mm), mm(params.y_mm), mm(params.z_mm), config_name="", sw=sw)
    if component is None:
        raise RuntimeError(f"AddComponent failed: {path}")
    resolve_component(component)
    identity = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    ops = sw_component_state.ComponentOps(make_transform=assembly_create_math_transform)
    transform = sw_component_state.place_inserted_component(
        sw, asm, ops, component, [params.x_mm, params.y_mm, params.z_mm],
        params.rot3x3 or identity, fix_after=params.fix_component)
    return {"component": _component_summary(component), "fixed": transform["fixed"], "transform": transform,
            "component_count": len(get_components(asm))}


@mcp.tool(
    name="solidworks_import_step_into_active",
    title="Import STEP Into Active Part Or Assembly",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_import_step_into_active(params: SolidWorksImportStepIntoActiveInput) -> str:
    """Import a STEP file into the active document without needing it saved: a part gets the STEP solids as imported features (optionally fused), an assembly gets a new part saved under output_dir and inserted as a component.

    Turns off the import prompts for the read and restores them; the temporary STEP document is closed by path, or (it has no path) renamed to a one-off unique title and closed by that title; if renaming fails, by its own title only when that title is unique and differs from the target (never closes the target; reported if it cannot be closed). Returns body count, volume and bounding box (mm) read back from the document next to the STEP's own values; on a mismatch the new features are removed. A part target is left unsaved.
    """

    def op():
        sw, model = _active_model_required()
        result = sw_import_step.import_step_into_active(
            sw, model, params.step_path, merge=params.merge_bodies,
            use_3d_interconnect=params.use_3d_interconnect,
            output_dir=params.output_dir, part_name=params.part_name,
            insert=lambda path: _insert_imported_part(sw, model, path, params))
        return {**result, "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_rebuild_check",
    title="Rebuild and Check SolidWorks Documents",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_rebuild_check(params: SolidWorksRebuildCheckInput = SolidWorksRebuildCheckInput()) -> str:
    """Run EditRebuild3 and compare dirty flags, NeedsRebuild2 and geometry after NeedsRegen. Only save_dirty=true backs up and saves matching dirty documents bottom-up across the session."""

    def op():
        from scripts.sw_rebuild import rebuild_check

        sw, model = _active_model_required()
        return rebuild_check(sw, model, **params.model_dump(exclude={"response_format"}))

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_save_document",
    title="Save Active SolidWorks Document",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_save_document(params: SolidWorksSaveDocumentInput = SolidWorksSaveDocumentInput()) -> str:
    """Save the active SolidWorks document, optionally using Save As."""

    def op():
        _sw, model = _active_model_required()
        success = save_document(model, params.path)
        return {
            "status": "ok" if success else "failed",
            "success": bool(success),
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


def _save_before_close(model) -> bool:
    """关闭前保存：装配体连同有未保存修改的组件一起存，否则组件修改会随装配体关闭被丢弃。"""
    return save_document(model, save_referenced=get_com_member(model, "GetType") == 2)


@mcp.tool(
    name="solidworks_close_documents",
    title="Close SolidWorks Documents",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_close_documents(params: SolidWorksCloseDocumentsInput = SolidWorksCloseDocumentsInput()) -> str:
    """Close specific documents (`paths`), path-less unsaved documents by title (`pathless_titles`), or, with no target, only the ACTIVE document (possibly opened by another session) or all documents (`close_all`).

    With `paths` (full path or file name), only the listed documents are closed, without activating them;
    the previously active document is restored and the result reports what was closed and the active document afterwards.
    `save_changes` saves changed documents before closing (an assembly together with its changed components);
    otherwise unsaved changes are discarded.
    """

    def op():
        if params.pathless_titles:
            sw, _ = connect_solidworks(wait_seconds=1)
            try:
                return sw_documents.close_pathless_documents(
                    sw, params.pathless_titles, on_closed=clear_sketch_selection_cache,
                    top_level=read_top_level_paths)
            except sw_documents.CloseTargetError as exc:
                return {"status": "error", "error_type": "CloseTargetError", "message": str(exc)}
        if params.paths:
            sw, _ = connect_solidworks(wait_seconds=1)
            try:
                result = close_open_documents(
                    sw, params.paths, save_changes=params.save_changes,
                    save=_save_before_close, on_closed=clear_sketch_selection_cache,
                    top_level=read_top_level_paths,
                )
            except CloseTargetError as exc:
                return {"status": "error", "error_type": "CloseTargetError", "message": str(exc)}
            result["save_changes"] = params.save_changes
            return result
        if params.close_all:
            sw, _ = connect_solidworks(wait_seconds=1)
            try:
                return sw_documents.close_all_documents(
                    sw, save_changes=params.save_changes, save_doc=_save_before_close)
            finally:
                clear_sketch_selection_cache()
        sw, model = _active_model_required()
        title = get_com_member(model, "GetTitle")
        saved = False
        # 和按路径关闭同一套判定：装配体没改、只有它的组件改了也要先存，否则 CloseDoc 会丢掉组件修改
        if params.save_changes and document_needs_save(sw, model, top_level=read_top_level_paths):
            if not _save_before_close(model):
                return {"status": "error", "error_type": "SaveFailed", "message": f"保存失败，未关闭: {title}"}
            saved = True
        sw.CloseDoc(title)
        clear_sketch_selection_cache(model)
        # 不叫顶层 saved：normalize_tool_payload 把顶层 saved:false 当成“必要步骤失败”，没东西要存也会报 error
        return {"status": "ok", "closed": title, "saved_before_close": saved, "save_changes": params.save_changes}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_add_coincident_mate",
    title="Add Plane Coincident Mate",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_add_coincident_mate(params: SolidWorksPlaneCoincidentMateInput) -> str:
    """Add a coincident mate between named planes/features inside two assembly components."""

    def op():
        _sw, asm = _active_assembly_required()
        component_a = find_component_by_name(asm, params.component_a_keyword)
        component_b = find_component_by_name(asm, params.component_b_keyword)
        entity_a = get_component_feature_entity(component_a, params.feature_a_name)
        entity_b = get_component_feature_entity(component_b, params.feature_b_name)
        select_entities_for_mate(asm, entity_a, entity_b, mark=1)
        mate = add_mate5_checked(
            asm,
            SW_MATE_COINCIDENT,
            name=params.mate_name,
        )
        return {
            "status": "ok",
            "mate_created": mate is not None,
            "mate_name": params.mate_name or (get_com_member(mate, "Name") if mate else None),
            "component_a": get_com_member(component_a, "Name2"),
            "component_b": get_com_member(component_b, "Name2"),
            "mate_features": collect_mate_feature_summary(asm),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_add_distance_mate",
    title="Add Plane Distance Mate",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_add_distance_mate(params: SolidWorksPlaneDistanceMateInput) -> str:
    """Add a distance mate between named planes/features inside two assembly components."""

    def op():
        _sw, asm = _active_assembly_required()
        component_a = find_component_by_name(asm, params.component_a_keyword)
        component_b = find_component_by_name(asm, params.component_b_keyword)
        entity_a = get_component_feature_entity(component_a, params.feature_a_name)
        entity_b = get_component_feature_entity(component_b, params.feature_b_name)
        select_entities_for_mate(asm, entity_a, entity_b, mark=1)
        mate = add_mate5_checked(
            asm,
            SW_MATE_DISTANCE,
            distance=mm(params.distance_mm),
            name=params.mate_name,
        )
        return {
            "status": "ok",
            "mate_created": mate is not None,
            "mate_name": params.mate_name or (get_com_member(mate, "Name") if mate else None),
            "distance_mm": params.distance_mm,
            "component_a": get_com_member(component_a, "Name2"),
            "component_b": get_com_member(component_b, "Name2"),
            "mate_features": collect_mate_feature_summary(asm),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_add_concentric_mate",
    title="Add Concentric Mate By Cylinders",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_add_concentric_mate(params: SolidWorksConcentricMateInput) -> str:
    """Add a concentric mate between two components by locating matching cylinder faces."""

    def op():
        _sw, asm = _active_assembly_required()
        component_a = find_component_by_name(asm, params.component_a_keyword)
        component_b = find_component_by_name(asm, params.component_b_keyword)
        mate = add_concentric_mate_by_cylinders(
            asm,
            component_a,
            component_b,
            radius_a=(mm(params.radius_a_min_mm), mm(params.radius_a_max_mm) if params.radius_a_max_mm is not None else None),
            radius_b=(mm(params.radius_b_min_mm), mm(params.radius_b_max_mm) if params.radius_b_max_mm is not None else None),
            name=params.mate_name,
            lock_rotation=params.lock_rotation,
        )
        return {
            "status": "ok",
            "mate_created": mate is not None,
            "mate_name": params.mate_name or (get_com_member(mate, "Name") if mate else None),
            "lock_rotation": params.lock_rotation,
            "component_a": get_com_member(component_a, "Name2"),
            "component_b": get_com_member(component_b, "Name2"),
            "mate_features": collect_mate_feature_summary(asm),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_appearance",
    title="Set SolidWorks Appearance",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_set_appearance(params: SolidWorksSetAppearanceInput) -> str:
    """Set appearance color on the active document or an assembly component."""

    def op():
        _sw, model = _active_model_required()
        if params.target == AppearanceTarget.DOCUMENT:
            ok = set_document_appearance(model, params.color)
            component = None
        elif params.target == AppearanceTarget.COMPONENT:
            if not params.component_keyword:
                raise ValueError("component_keyword is required when target=component.")
            if int(get_com_member(model, "GetType")) != 2:
                raise RuntimeError("Component appearance requires an active assembly.")
            component = find_component_by_name(model, params.component_keyword)
            ok = set_component_appearance(component, params.color)
        else:
            raise ValueError(f"Unsupported target: {params.target}")
        model.ForceRebuild3(False)
        return {
            "status": "ok" if ok else "failed",
            "target": params.target.value,
            "color": params.color,
            "component": _component_summary(component) if component else None,
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_export_active",
    title="Export Active SolidWorks Document",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_export_active(params: SolidWorksExportInput) -> str:
    """Export the active SolidWorks document to STEP, STL, IGES, Parasolid, PDF, or DXF."""

    def op():
        _sw, model = _active_model_required()
        exporters = {
            ExportFormat.STEP: lambda: export_to_step(model, params.output_path),
            ExportFormat.STL: lambda: export_to_stl(model, params.output_path, quality=params.stl_quality),
            ExportFormat.IGES: lambda: export_to_iges(model, params.output_path),
            ExportFormat.PARASOLID: lambda: export_to_parasolid(model, params.output_path),
            ExportFormat.DXF: lambda: export_to_dxf(model, params.output_path),
        }
        if params.export_format == ExportFormat.PDF:
            blocked = _host_version_blocked(_sw, "export_delivery")
            if blocked:
                return blocked
            success = bool(export_to_pdf(model, params.output_path, sw=_sw))
        else:
            success = bool(exporters[params.export_format]())
        return {
            "status": "ok" if success else "failed",
            "success": success,
            "output_path": str(Path(os.path.expandvars(params.output_path)).expanduser().resolve()),
            "format": params.export_format.value,
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_inspect_configurations",
    title="Inspect SolidWorks Configurations",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_inspect_configurations(
    params: SolidWorksConfigurationInspectInput = SolidWorksConfigurationInspectInput(),
) -> str:
    """Inspect configuration names and the active configuration without modifying the document."""

    def op():
        _sw, model = _active_model_required()
        result = inspect_configurations(model)
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_create_configuration",
    title="Create SolidWorks Configuration",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_create_configuration(params: SolidWorksConfigurationCreateInput) -> str:
    """Create, optionally activate, rebuild, save, and read back a configuration."""

    def op():
        _sw, model = _active_model_required()
        result = create_configuration(
            model,
            params.configuration_name,
            comment=params.comment,
            alternate_name=params.alternate_name,
            options=params.options,
            if_exists=params.if_exists,
            activate=params.activate,
            rebuild=params.rebuild,
            save=params.save,
        )
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_activate_configuration",
    title="Activate SolidWorks Configuration",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_activate_configuration(params: SolidWorksConfigurationActivateInput) -> str:
    """Activate an existing configuration and verify the active configuration by readback."""

    def op():
        _sw, model = _active_model_required()
        result = activate_configuration(
            model,
            params.configuration_name,
            rebuild=params.rebuild,
            save=params.save,
        )
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_edit_sketch_points",
    title="Move Existing SolidWorks Sketch Points",
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_edit_sketch_points(params: SolidWorksEditSketchPointsInput) -> str:
    """Move existing sketch points in mm, rebuild and verify. Check for partial edits before retrying."""

    def op():
        _sw, model, scope = _active_edit_model(None)
        result = edit_sketch_points(model, params.feature, [m.model_dump(by_alias=True) for m in params.moves],
                                    tolerance_mm=params.tolerance_mm)
        result["scope"] = scope
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_update_dimension",
    title="Update Named SolidWorks Dimension",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_update_dimension(params: SolidWorksDimensionUpdateInput) -> str:
    """Update an exact named dimension, rebuild, optionally save, and return before/after evidence."""

    def op():
        _sw, model, scope = _active_edit_model(params.component)
        result = update_dimension_mm(
            model,
            params.dimension_name,
            params.value_mm,
            configuration_mode=params.configuration_mode,
            configuration_names=params.configuration_names,
            rebuild=params.rebuild,
            save=params.save,
        )
        result["scope"] = scope
        result["component"] = params.component or None
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_list_dimensions",
    title="List Editable Dimensions",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_list_dimensions(params: SolidWorksDimensionListInput) -> str:
    """List named dimensions so the agent can edit geometry in place instead of rebuilding it."""

    def op():
        _sw, model, scope = _active_edit_model(params.component)
        result = list_dimensions(model, limit=params.limit)
        result["scope"] = scope
        result["component"] = params.component or None
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_delete_feature",
    title="Delete One Feature For Local Repair",
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_delete_feature(params: SolidWorksDeleteFeatureInput) -> str:
    """Delete a feature and its absorbed sketches by default. Set delete_absorbed=false to retain sketches."""

    def op():
        _sw, model, scope = _active_edit_model(params.component)
        result = delete_feature(
            model, params.feature_name, allow_sketch=params.allow_sketch,
            delete_absorbed=params.delete_absorbed, delete_children=params.delete_children,
        )
        result["scope"] = scope
        result["component"] = params.component or None
        result["document"] = _model_summary(model)
        result["next_step"] = (
            result.get("error") or
            ("Reuse the retained sketch or draw a corrected sketch." if result["sketch_kept"]
             else "Review deleted_features and deleted_sketches before recreating the feature.")
        )
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_material",
    title="Set SolidWorks Part Material",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_set_material(params: SolidWorksMaterialInput) -> str:
    """Assign and verify a part material from a database name or .sldmat path. Return density and mass."""

    def op():
        sw, model = _active_model_required()
        result = set_material(sw, model, params.material, params.database, params.configuration)
        result["status"] = "warn" if result.get("errors") else "ok"
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_custom_properties",
    title="Set SolidWorks Custom Properties",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_set_custom_properties(params: SolidWorksCustomPropertiesInput) -> str:
    """Set and read back file-level or configuration-level custom properties."""

    def op():
        _sw, model = _active_model_required()
        result = set_custom_properties(
            model,
            params.properties,
            configuration_name=params.configuration_name,
            property_type=params.property_type,
            save=params.save,
        )
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_batch_export_files",
    title="Batch Export SolidWorks Files",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_batch_export_files(params: SolidWorksBatchExportInput) -> str:
    """Export multiple local SolidWorks files and verify every output was produced this run."""

    def op():
        sw, _model = connect_solidworks(wait_seconds=1)
        return batch_export_formats(
            sw,
            params.file_paths,
            params.output_dir,
            params.formats,
            overwrite=params.overwrite,
            close_documents=params.close_documents,
            stl_quality=params.stl_quality,
        )

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_export_assembly_bom",
    title="Export Reviewed Assembly BOM CSV",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_export_assembly_bom(params: SolidWorksBomExportInput) -> str:
    """Export a component/property BOM CSV; the result always requires native BOM review."""

    def op():
        _sw, model = _active_assembly_required()
        result = export_assembly_bom_csv(
            model,
            params.output_path,
            include_excluded=params.include_excluded,
            overwrite=params.overwrite,
        )
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_pack_and_go",
    title="Native SolidWorks Pack and Go",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_pack_and_go_tool(params: SolidWorksPackAndGoInput) -> str:
    """Run the native Pack and Go API into a protected output directory."""

    def op():
        sw, model = _active_model_required()
        result = pack_and_go(
            model,
            params.output_dir,
            sw=sw,
            include_drawings=params.include_drawings,
            include_simulation_results=params.include_simulation_results,
            include_toolbox_components=params.include_toolbox_components,
            include_suppressed=params.include_suppressed,
            flatten=params.flatten,
            overwrite=params.overwrite,
            fallback_policy=params.fallback_policy,
        )
        result["document"] = _model_summary(model)
        return result

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_review_active",
    title="Review Active SolidWorks Document",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_review_active(params: SolidWorksReviewInput = SolidWorksReviewInput()) -> str:
    """Export preview BMPs and a JSON review report for the active SolidWorks document.

    All parameters are optional. Pick views, zoom to given components (optionally hiding the rest);
    view orientation/zoom, component visibility and user preferences are restored afterwards, and anything that
    could not be restored is listed in ``restore_failures``.
    """

    def op():
        sw, model = _active_model_required()
        clean = []  # 抢占重启用（#87）：review 开始前干净的已打开文档（含装配体子件），review 的重建会把它们标脏
        try:
            for doc in sw_documents.read_open_documents(sw):
                try:
                    if sw_documents.read_save_flag(doc) is False:
                        clean.append(str(sw_documents.get_com_member(doc, "GetPathName") or ""))
                except Exception:
                    pass  # 读不到的不算干净：抢占时照样拦
        except Exception:
            pass
        _lock_state["review_clean_paths"] = clean
        now = datetime.now()
        output_dir = params.output_dir or str(
            SERVER_DIR.parent / "output" / "review" / f"{now:%Y%m%d-%H%M%S}-{now.microsecond // 1000:03d}"
        )
        cancelled = getattr(_tool_context, "cancelled", None)
        # 计时从进入工具（含排队等锁）开始，客户端的空闲超时也是从发出请求算起
        budget = ReviewBudget(
            timeout_s=params.timeout_s,
            cancelled=cancelled.is_set if cancelled is not None else None,
            progress=_report_progress,
            log=lambda message: print(f"[solidworks_review_active] {message}", file=sys.stderr, flush=True),
            started_at=getattr(_tool_context, "queued_at", None),
        )
        if budget.expired():
            # 排队等锁就用完了时限：什么都没截，别让调用方以为截过了；也省掉隐藏、恢复组件的白忙
            waited = round(time.monotonic() - getattr(_tool_context, "queued_at", time.monotonic()), 1)
            return {
                "status": "not_run",
                "reason": "queued_past_budget",
                "message": f"排队等 SolidWorks 就用掉了 {waited} 秒，超过 timeout_s={params.timeout_s:g}（或请求已取消），"
                           "没有执行任何审查步骤，也没有截图。加大 timeout_s，或等前一个操作结束后再调。",
                "waited_s": waited,
                "timeout_s": params.timeout_s,
                "output_dir": output_dir,
            }
        # 视角、显隐、偏好由 ReviewStateGuard 包在 run_review 外面恢复：到时或取消时 run_review 照常返回，
        # 恢复照做；预算和降级通过 run_review 的 budget 参数透传给 preview_saver。
        outcome = sw_review_views.run_review_with_state_guard(
            sw, model, output_dir, params.basename,
            views=params.views,
            zoom_to_components=params.zoom_to_components,
            hide_others=params.hide_others,
            image_width=params.image_width,
            image_height=params.image_height,
            run_review=run_review,
            budget=budget,
        )
        report, report_path = outcome["report"], outcome["report_path"]
        restore = outcome["restore"]
        evaluation = report.get("evaluation") or {}
        status = "failed" if evaluation.get("status") == "fail" else "review_required" if evaluation.get("manual_review_required") else "ok"
        result = {
            # 审查结论 fail 时保持 failed；恢复失败此时只体现在 restore_failures
            "status": "restore_failed" if restore["failures"] and status != "failed" else status,
            "output_dir": output_dir,
            "views": list(params.views) if params.views else None,
            "zoomed_components": outcome["zoomed_components"],
            "hidden_components": outcome["hidden_components"],
            "restore": {key: value for key, value in restore.items() if key != "failures"},
            "restore_failures": restore["failures"],
            "report_path": report_path,
            "evaluation": report.get("evaluation"),
            "checks": report.get("checks"),
            "previews": report.get("previews", []),
            "sketch_quality": report.get("sketch_quality"),
            "manual_review_required": bool(evaluation.get("manual_review_required")),
            "document": _model_summary(model),
        }
        for key in ("partial", "stop_reason", "skipped_steps", "completed_steps", "degraded"):
            if key in report:
                result[key] = report[key]
        return result

    return _run_locked(op, params.response_format)


def _drawing_report_path(output_dir: Path, basename: str) -> Path:
    """@brief 返回工程图子技能报告路径。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / f"{basename}.json"


@mcp.tool(
    name="solidworks_generate_drawing_from_recipe",
    title="Generate Associative Drawing From Reusable Recipe",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_generate_drawing_from_recipe(params: SolidWorksDrawingRecipeInput) -> str:
    """Generate a simple-title A3 drawing, native dimensions, PDF and saved-file verification in one session."""
    def op():
        from scripts.native_drawing import generate_drawing
        source = str(Path(os.path.expandvars(params.source_model)).expanduser().resolve()) if params.source_model else None
        return generate_drawing(params.recipe_path, params.output_dir, source_model=source, version=params.version)
    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_generate_drawing",
    title="Generate SolidWorks Engineering Drawing",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_generate_drawing(params: SolidWorksGenerateDrawingInput) -> str:
    """按 DrawingSpec 自动创建工程图、原生尺寸/基本尺寸、基准及单框/复合 GD&T（公共基准、投影公差带、轮廓偏置、CZ/SZ），保存重开核验并导出 PDF、预览和审视报告（原生标注限 SW2026，设计公差须明确）。"""

    def op():
        return drawing_generate_package(params.spec_path, params.output_dir, params.drawing_filename, overwrite=params.overwrite)

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_review_drawing",
    title="Review SolidWorks Engineering Drawing",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_review_drawing(params: SolidWorksReviewDrawingInput) -> str:
    """打开工程图并执行 DrawingSpec、布局、尺寸、孔槽和 PDF 证据审视。"""

    def op():
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        report_path = _drawing_report_path(output_dir, params.basename)
        sw, _active = connect_solidworks(wait_seconds=1, visible=True)
        drawing_model = open_document(sw, params.drawing_path, read_only=True, silent=True, raise_on_error=True)
        structure = drawing_inspect_structure(drawing_model)
        previews = drawing_save_review_previews(
            drawing_model,
            output_dir / "previews",
            basename=params.basename,
            views=("front", "top", "right"),
        )
        preview_evidence = [drawing_inspect_bmp_preview(path) for path in previews]
        review = drawing_review_artifacts(
            params.spec_path,
            structure=structure,
            pdf_path=params.pdf_path,
            preview_evidence=preview_evidence,
        )
        payload = {"status": review.get("status"), "drawingPath": str(Path(params.drawing_path).resolve()), "structure": structure, "previews": preview_evidence, "review": review, "manual_review_required": bool(review.get("manual_review_required", True))}
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        payload["reportPath"] = str(report_path)
        return payload

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_inspect_drawing",
    title="Inspect SolidWorks Drawing Structure",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_inspect_drawing(params: SolidWorksInspectDrawingInput) -> str:
    """只读读取工程图页、视图、尺寸、注释和表格结构，并生成预览证据。"""

    def op():
        output_dir = Path(os.path.expandvars(params.output_dir)).expanduser().resolve()
        report_path = _drawing_report_path(output_dir, params.basename)
        sw, _active = connect_solidworks(wait_seconds=1, visible=True)
        drawing_model = open_document(sw, params.drawing_path, read_only=True, silent=True, raise_on_error=True)
        structure = drawing_inspect_structure(drawing_model, paper_size_hint=params.paper_size_hint)
        previews = drawing_save_review_previews(
            drawing_model,
            output_dir / "previews",
            basename=params.basename,
            views=("front", "top", "right"),
        )
        payload = {"status": structure.get("status"), "drawingPath": str(Path(params.drawing_path).resolve()), "structure": structure, "previews": [drawing_inspect_bmp_preview(path) for path in previews], "manual_review_required": True}
        report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        payload["reportPath"] = str(report_path)
        return payload

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_create_hole_feature",
    title="Create SolidWorks Hole or Semicircular Slot",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_create_hole_feature(params: SolidWorksHoleFeatureInput) -> str:
    """Create a constrained blind/through/compound hole or semicircular slot on the active part.

    Set reverse_direction=true when the material lies on the opposite side of the sketch plane
    so the one-sided cut extends into the body; omitting it keeps the existing direction.

    Position: center_x_mm/center_y_mm are sketch coordinates (the sketch's own X/Y axes; on the
    standard planes these are the usual Front/Top/Right sketch axes). On a reference plane or a
    face (face_point_mm) give center_model_mm instead: the tool converts it into the sketch,
    reads the hole axis back and fails if it misses the point. With face_point_mm and no center the
    hole is centered on that point. On non-standard planes feature_evidence.placement returns the
    sketch frame (origin, x/y axes, normal) and each point in both sketch and model coordinates.
    """

    def op():
        _sw, model = _active_part_required()
        blocked = _host_version_blocked(_sw, "holes_and_finishing")
        if blocked:
            return blocked
        plane = _sketch_plane_arg(params)
        if params.feature_kind == HoleFeatureKind.COUNTERSINK and (
                params.face_point_mm is not None or params.center_model_mm is not None
                or not sw_ref_plane.is_standard_plane(params.plane_name)):
            raise ValueError("倒锥孔入口棱按标准基准面的草图坐标定位，暂不支持参考面、面上取点或模型坐标孔心")
        center = _model_or_sketch_point(params, "center_model_mm", "center_x_mm", "center_y_mm", default_to_face=True)
        common = {
            "plane_name": plane,
            "name": params.feature_name,
            "reverse_direction": _face_cut_into_material(params, "reverse_direction", True),
        }
        if params.feature_kind == HoleFeatureKind.BLIND:
            if params.depth_mm is None:
                raise ValueError("depth_mm is required for a blind hole")
            evidence = create_blind_hole(model, center, mm(params.diameter_mm), mm(params.depth_mm), **common)
        elif params.feature_kind == HoleFeatureKind.THROUGH:
            evidence = create_through_hole(model, center, mm(params.diameter_mm), **common)
        elif params.feature_kind == HoleFeatureKind.COUNTERBORE:
            if params.secondary_diameter_mm is None or params.secondary_depth_mm is None:
                raise ValueError("secondary_diameter_mm and secondary_depth_mm are required for a counterbore")
            evidence = create_counterbore_hole(
                model,
                center,
                mm(params.diameter_mm),
                mm(params.secondary_diameter_mm),
                mm(params.secondary_depth_mm),
                **common,
            )
        elif params.feature_kind == HoleFeatureKind.COUNTERSINK:
            if params.secondary_diameter_mm is None:
                raise ValueError("secondary_diameter_mm is required for a countersink")
            evidence = create_countersink_hole(
                model,
                center,
                mm(params.diameter_mm),
                mm(params.secondary_diameter_mm),
                included_angle_deg=params.included_angle_deg,
                **common,
            )
        else:
            slot_end = _model_or_sketch_point(params, "slot_end_model_mm", "slot_end_x_mm", "slot_end_y_mm")
            if slot_end is None:
                raise ValueError("slot_end_x_mm and slot_end_y_mm (or slot_end_model_mm) are required for a semicircular slot")
            evidence = create_semicircular_slot(
                model,
                center,
                slot_end,
                width=mm(params.diameter_mm),
                depth=mm(params.depth_mm) if params.depth_mm is not None else 0.0,
                **common,
            )
        get_com_member(model, "ForceRebuild3", False)
        return {"status": "ok", "feature_evidence": evidence, "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_create_ref_plane",
    title="Create Offset Reference Plane",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_create_ref_plane(params: SolidWorksRefPlaneInput) -> str:
    """Create a reference plane offset from a plane or planar face, then read back its origin, normal and offset.

    The new plane name can be passed as plane_name to solidworks_sketch_and_extrude and
    solidworks_create_hole_feature. Sketches on it follow the standard-plane direction rules: when
    the material lies on the opposite side of the returned normal, cut with direction=false or
    reverse_direction=true.
    """

    def op():
        _sw, model = _active_part_required()
        result = sw_ref_plane.create_offset_ref_plane(
            model, params.offset_mm, base_plane_name=params.base_plane_name,
            face_point_mm=params.face_point_mm, reverse=params.reverse, feature_name=params.feature_name)
        return {"status": "ok", **result, "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_replace_imported_body",
    title="Replace Imported Body In Place",
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
def solidworks_replace_imported_body(params: SolidWorksReplaceImportedBodyInput) -> str:
    """Replace the single imported solid of a part with a new STEP body in place, keeping the part file and its internal IDs (components in assemblies stay, no "ID mismatch").

    Mates and dimensions that reference faces/edges of the old imported body WILL break (error code 51)
    and must be re-mated afterwards; only the part file and component identity are preserved. With
    parent_assembly_path every mate's error code is read before and after and the newly broken mates are
    listed (top-level mates_newly_broken counts them); broken mates do not fail the call unless
    revert_if_mates_break=true, which also restores the part when a mate vanished or became unreadable.
    Without parent_assembly_path the result always carries a warning that mates were not checked.

    Backs the part file up first, refuses (touching nothing) unless the feature tree holds exactly one
    imported feature and no other modelling feature, swaps the body via CreateFeatureFromBody3, reads
    back volume, face count and bounding box against the STEP body, optionally rebuilds the parent
    assembly, compares mates and runs interference, then saves the part. On any failure after the backup
    it reports the failing stage, the backup path and whether the part was changed, restores the part by
    reloading it from disk (discarding in-memory changes, read back and verified) and never saves a
    half-replaced part.
    """

    def op():
        sw, _ = connect_solidworks(wait_seconds=1)
        return sw_replace_body.replace_imported_body(
            sw, params.step_path, part_path=params.part_path,
            backup_dir=params.backup_dir, parent_path=params.parent_assembly_path,
            revert_if_mates_break=params.revert_if_mates_break)

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_inspect_hole_features",
    title="Inspect SolidWorks Hole Geometry",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_inspect_hole_features(params: SolidWorksHoleInspectionInput = SolidWorksHoleInspectionInput()) -> str:
    """Read B-Rep holes, compound segments, slot arcs, and optional hole-position acceptance.

    Many holes: default is a summary (count, counts by diameter); page details with section/limit/offset or
    detail=true. A failed expected_holes check returns only the reason and the mismatched items (detail=true adds measurements).
    """

    def op():
        _sw, model = _active_part_required()
        measurements = collect_geometry_measurements(model)
        expected = [item.model_dump() for item in params.expected_holes]
        position_checks = None
        if expected:
            position_checks = validate_hole_positions(
                measurements,
                expected,
                position_tolerance_mm=params.position_tolerance_mm,
                diameter_tolerance_mm=params.diameter_tolerance_mm,
            )
        shaped = sw_output_summary.shape_hole_result(
            measurements, position_checks, summary_only=params.summary_only, detail=params.detail,
            limit=params.limit, offset=params.offset, section=params.section)
        return {
            "status": "ok" if position_checks is None or position_checks["status"] == "pass" else "failed",
            **shaped,
            "document": _model_summary(model),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_add_rotary_motor",
    title="Add Motion Study Rotary Motor",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def solidworks_add_rotary_motor(params: SolidWorksRotaryMotorInput) -> str:
    """Create a Motion Study on the active assembly and add a constant-speed rotary motor by cylinder faces."""

    def op():
        _sw, asm = _active_model_required()
        if int(get_com_member(asm, "GetType")) != 2:
            raise RuntimeError("Active document must be an assembly (.SLDASM) to add a Motion Study motor.")
        shaft_comp = find_component_by_name(asm, params.shaft_component_keyword)
        rotor_comp = find_component_by_name(asm, params.rotor_component_keyword)
        study = create_motion_study(
            asm,
            name=params.study_name,
            duration=params.duration_seconds,
        )
        feature = add_constant_speed_rotary_motor_by_cylinders(
            study,
            shaft_component=shaft_comp,
            rotor_component=rotor_comp,
            shaft_radius=(mm(params.shaft_radius_min_mm), mm(params.shaft_radius_max_mm) if params.shaft_radius_max_mm is not None else None),
            rotor_radius=(mm(params.rotor_radius_min_mm), mm(params.rotor_radius_max_mm) if params.rotor_radius_max_mm is not None else None),
            rpm=params.rpm,
            name=params.motor_name,
        )
        calculated = None
        if params.calculate:
            calculated = calculate_and_play(study, play=params.play)
        return {
            "status": "ok",
            "study_name": params.study_name,
            "motor_name": params.motor_name,
            "motor_feature_created": feature is not None,
            "calculated": calculated,
            "rpm": params.rpm,
            "shaft_component": get_com_member(shaft_comp, "Name2"),
            "rotor_component": get_com_member(rotor_comp, "Name2"),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_inspect_motion_studies",
    title="Inspect Motion Studies",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_inspect_motion_studies(params: SolidWorksMotionAuditInput = SolidWorksMotionAuditInput()) -> str:
    """Inspect Motion Study definitions, motor/force counts, and whether results are stale."""

    def op():
        _sw, asm = _active_assembly_required()
        return {
            "status": "ok",
            "motion": collect_motion_study_summary(asm),
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_validate_motion_study",
    title="Validate Motion Study Delivery Evidence",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def solidworks_validate_motion_study(params: SolidWorksMotionValidationInput = SolidWorksMotionValidationInput()) -> str:
    """Enforce Motion Study type, duration, motor count, result presence, and freshness requirements."""

    def op():
        _sw, asm = _active_assembly_required()
        audit = validate_motion_studies(
            asm,
            study_name=params.study_name,
            expected_study_type=params.expected_study_type,
            minimum_duration_seconds=params.minimum_duration_seconds,
            minimum_motor_count=params.minimum_motor_count,
            require_results=params.require_results,
        )
        return {
            "status": audit["validation"]["status"],
            "motion": audit,
            "document": _model_summary(asm),
        }

    return _run_locked(op, params.response_format)


class SolidWorksInspectFeaturesInput(BaseInput):
    """Input for the read-only feature tree / sketch / file dependency query."""

    document_path: Optional[str] = Field(
        default=None, max_length=1024,
        description="Full path (or unique file name) of an already-open part or assembly; omitted = active document (never opens or activates).")
    include: list[Literal["features", "sketches", "dependencies"]] = Field(
        default_factory=lambda: ["features"], min_length=1, max_length=3,
        description="What to read: features (tree order, type, suppressed, visible, parents/children), sketches (plane or face, segment count, fully defined), dependencies (referenced files, missing ones flagged).")
    max_features: int = Field(
        default=500, ge=1, le=5000,
        description="Max top-level features scanned (also bounds sketches); beyond it truncated=true. Assembly components are not expanded.")
    traverse_dependencies: bool = Field(
        default=False, description="dependencies only: true = include nested references, false = direct references.")
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON, description="Return format.")


def _inspect_features_target(params):
    """Resolve the document to read; under a bound document only the bound active one is allowed."""
    if has_bound_document() or not params.document_path:
        sw, active = _active_model_required()
        if params.document_path and sw_documents.find_open_document([active], params.document_path) is None:
            raise RuntimeError("已绑定文档时 document_path 必须是当前激活的文档。")
        return sw, sw_feature_tree.resolve_target(sw, active, None)
    sw, _model = connect_solidworks(wait_seconds=1)
    return sw, sw_feature_tree.resolve_target(sw, None, params.document_path)


@mcp.tool(
    name="solidworks_inspect_features",
    title="Inspect Feature Tree, Sketches And File Dependencies",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_inspect_features(params: SolidWorksInspectFeaturesInput = SolidWorksInspectFeaturesInput()) -> str:
    """Read-only: feature tree (name/type/suppressed/visible/parents/children), sketches (plane or face with source, segments, fully defined) and file dependencies (missing flagged) of a part or assembly; top-level features only (no sub-features such as mates under a mate group); never opens, activates, edits or saves."""

    def op():
        sw, model = _inspect_features_target(params)
        result = sw_feature_tree.inspect_features(
            sw, model, list(dict.fromkeys(params.include)), params.max_features, params.traverse_dependencies)
        return {"status": "ok", **result, "document": _model_summary(model)}

    return _run_locked(op, params.response_format)


class VisibilityScope(BaseInput):
    types: Optional[list[str]] = Field(None, description="Allowed feature types: " + ", ".join(sw_visibility.TYPES))
    recursive: bool = Field(True, description="Include loaded nested components in listing or hide_all.")
    response_format: ResponseFormat = ResponseFormat.JSON


class VisibilityTarget(BaseInput):
    feature_name: str = Field(min_length=1)
    document_path: Optional[str] = Field(None, min_length=1, description="Full component path. Omit for active document.")


class SetVisibilityInput(VisibilityScope):
    hide_all: bool = Field(False, description="Hide all shown features matching types. Incompatible with targets and visible=true.")
    targets: Optional[list[VisibilityTarget]] = Field(None, min_length=1)
    visible: bool = Field(False, description="Show named targets when true, hide when false.")


@mcp.tool(
    name="solidworks_list_visible_sketches_and_ref_geom",
    title="List Visible Sketches and Reference Geometry",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_list_visible_sketches_and_ref_geom(params: VisibilityScope = VisibilityScope()) -> str:
    """List visible sketches and reference geometry in the active part or assembly, grouping instances by document path."""

    def op():
        sw, active = _active_model_required()
        model = sw_feature_tree.resolve_target(sw, active, None)
        return {"status": "ok", **sw_visibility.list_visible(model, params.types, params.recursive)}

    return _run_locked(op, params.response_format)


@mcp.tool(
    name="solidworks_set_sketch_ref_visibility",
    title="Set Sketch and Reference Geometry Visibility",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def solidworks_set_sketch_ref_visibility(params: SetVisibilityInput) -> str:
    """Hide or show sketches and reference geometry by targets, or hide_all (optional types). Verify changes without saving."""

    def op():
        sw, active = _active_model_required()
        model = sw_feature_tree.resolve_target(sw, active, None)
        result = sw_visibility.set_visibility(model, **params.model_dump(exclude={"response_format"}))
        return {"status": "partial" if result["failed"] else "ok", **result}

    return _run_locked(op, params.response_format)


class ArtifactReadInput(BaseInput):
    """@brief 使用交付 ID 取回图片或有界文件块，禁止传任意本地路径。"""
    artifact_id: str = Field(..., pattern=r"^mcp-[0-9a-f]{32}-[0-9]{1,5}$")
    offset: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=1024 * 1024, ge=1, le=MAX_INLINE)
    as_preview: bool = Field(default=True)
    full_size: bool = Field(
        default=False,
        description="Keep the original preview resolution. Default downscales to a 1024px long edge to limit context tokens.",
    )


PREVIEW_MAX_DIMENSION = 1024


def _preview_png_bytes(data: bytes, full_size: bool = False) -> bytes:
    """@brief 将预览图转成内联 PNG；默认限制长边以控制上下文消耗。"""
    import io

    from PIL import Image as PillowImage

    with PillowImage.open(io.BytesIO(data)) as source:
        if source.width * source.height > 20_000_000:
            raise ValueError("预览像素数超过上限")
        if not full_size:
            longest = max(source.width, source.height)
            if longest > PREVIEW_MAX_DIMENSION:
                scale = PREVIEW_MAX_DIMENSION / longest
                resampling = getattr(PillowImage, "Resampling", PillowImage)
                source = source.resize(
                    (max(1, round(source.width * scale)), max(1, round(source.height * scale))),
                    resampling.LANCZOS,
                )
        converted = io.BytesIO()
        source.convert("RGB").save(converted, format="PNG")
    return converted.getvalue()


@mcp.tool(name="cadstudio_read_artifact", title="Read Verified CAD Artifact",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
def cadstudio_read_artifact(params: ArtifactReadInput):
    """Return an in-protocol PNG preview or a hashed file chunk for an issued artifact ID."""
    try:
        path, data, metadata = _artifact_access().read(params.artifact_id, params.offset, params.max_bytes)
        if params.as_preview and params.offset == 0 and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp"}:
            path, data, metadata = _artifact_access().read(params.artifact_id, 0, MAX_INLINE)
            if metadata["next_offset"] is not None:
                raise ValueError("预览图片超过内联大小上限")
            from mcp.server.fastmcp import Image
            encoded = _preview_png_bytes(data, params.full_size)
            if len(encoded) > MAX_INLINE:
                raise ValueError("转换后的 PNG 超过内联大小上限，请取回原始文件块")
            return Image(data=encoded, format="png")
        return _result({"status": "ok", **metadata, "encoding": "base64",
            "data": base64.b64encode(data).decode("ascii")}, params.response_format)
    except Exception as error:
        return _tool_error(error, params.response_format)


@mcp.resource("cad-artifact://delivery/{artifact_id}", mime_type="application/octet-stream")
def read_artifact_resource(artifact_id: str) -> bytes:
    """@brief 原始交付文件资源；超大文件通过有界块工具读取。"""
    _, data, metadata = _artifact_access().read(artifact_id)
    if metadata["next_offset"] is not None:
        raise ValueError("文件超过内联资源大小，请使用 cadstudio_read_artifact 分块读取")
    return data


from scripts.sw_native_wire import register_tools as _register_native_wire_tools
# @brief 连接函数由持锁入口延迟加载，注册时不能提前解析尚未存在的全局名称。
_register_native_wire_tools(
    mcp, lambda **kwargs: connect_solidworks(**kwargs), _run_locked, ResponseFormat,
)


# ---------------------------------------------------------------------------
# 工具发现（默认）与原生完整模式
# ---------------------------------------------------------------------------
# 新版默认只暴露三个入口，把原生工具的 Schema 从上下文里拿掉；老客户端可以
# 设置 SW_MCP_DISCOVERY=full 继续用原来的逐工具界面。
_DISCOVERY_MODE = os.environ.get("SW_MCP_DISCOVERY", "search").strip().lower()
_APPROVAL_MODE = os.environ.get("SW_MCP_APPROVAL", "auto").strip().lower()

from gate import DISCOVERY_TOOLS, ToolGate  # noqa: E402

# @brief 注册表换成网关代理：此时工具已全部注册，之后所有 list/call 都经过它。
_gate = ToolGate(mcp._tool_manager, mode=_DISCOVERY_MODE, approval_mode=_APPROVAL_MODE)
mcp._tool_manager = _gate


@mcp.tool(
    name="sw_search_tools",
    title="Search Tool Catalog",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def sw_search_tools(query: str, limit: int = 5) -> str:
    """按中英文 CAD 术语、命令名或别名检索工具，返回少量候选及其副作用等级；不执行任何操作。"""
    try:
        results = _gate.search(query, limit)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return json.dumps(
        {"query": query, "count": len(results), "results": results},
        ensure_ascii=False,
    )


@mcp.tool(
    name="sw_describe_tool",
    title="Describe Tool",
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def sw_describe_tool(name: str) -> str:
    """返回一个工具的完整输入 Schema、副作用等级，以及执行前是否需要人工批准。"""
    tool = _gate.describe(name)
    if tool is None:
        raise ToolError(f"未知工具: {name}。先用 sw_search_tools 检索。")
    return json.dumps(tool, ensure_ascii=False)


@mcp.tool(
    name="sw_call_tool",
    title="Call Tool by Name",
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
)
async def sw_call_tool(name: str, arguments: Dict[str, Any] | None = None,
                       document_target: Dict[str, Any] | None = None, ctx: Context = None) -> Any:
    """按名称执行工具；可选提供已保存文档路径和 SolidWorks 进程 ID 以核验目标。"""
    if name in DISCOVERY_TOOLS:
        raise ToolError("sw_call_tool 不能调用发现入口自身。")
    if _gate.get_tool(name) is None:
        raise ToolError(f"未知工具: {name}。先用 sw_search_tools 检索。")
    result = await _gate.call_tool(name, arguments or {}, context=ctx, convert_result=True,
                                   document_target=document_target)
    # FastMCP 的嵌套调用可能同时返回 content 和 structuredContent；直接返回
    # tuple 会被外层工具再次转换成纯文本，导致调用方丢失结构化结果。
    if isinstance(result, CallToolResult):
        return result
    if isinstance(result, tuple) and len(result) == 2:
        content, structured = result
        return CallToolResult(content=list(content), structuredContent=structured, isError=False)
    if isinstance(result, dict):
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, indent=2))],
            structuredContent=result,
            isError=False,
        )
    return CallToolResult(content=list(result), isError=False)


def main() -> None:
    """Run the SolidWorks MCP server.

    ``stdio`` stays the default so existing MCP host configurations keep working
    unchanged. ``--transport streamable-http`` serves the same tool surface over
    HTTP for remote clients.
    """
    parser = argparse.ArgumentParser(description="SolidWorks MCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport to serve (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("SW_MCP_HOST", "127.0.0.1"),
        help="Bind address for streamable-http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port for streamable-http (default: 8000)",
    )
    parser.add_argument("--allow-host", action="append", default=[], help="允许的远端 Host，例如 cad.example:*，可重复")
    parser.add_argument("--allow-origin", action="append", default=[], help="允许的浏览器 Origin，可重复")
    parser.add_argument("--output-root", default=os.environ.get("SW_MCP_OUTPUT_ROOT"), help="允许客户端取回的产物目录")
    args = parser.parse_args()

    if sys.stdout is not _MCP_STDOUT:
        sys.stdout = _MCP_STDOUT
    if args.output_root:
        os.environ["SW_MCP_OUTPUT_ROOT"] = args.output_root

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    try:
        args.port = args.port if args.port is not None else int(os.environ.get("SW_MCP_PORT", "8000"))
    except ValueError:
        parser.error("SW_MCP_PORT 必须是整数")
    if not 1 <= args.port <= 65535:
        parser.error("port 必须在 1..65535")
    token = os.environ.get("SW_MCP_TOKEN")
    if args.host not in {"127.0.0.1", "localhost", "::1"} and (not token or not args.allow_host):
        parser.error("远端监听需设置 SW_MCP_TOKEN 并显式指定 --allow-host")

    # streamable-http is served by uvicorn, which FastMCP imports lazily.
    if importlib.util.find_spec("uvicorn") is None:
        raise SystemExit(
            "streamable-http transport requires uvicorn: "
            "python -m pip install uvicorn"
        )
    # FastMCP reads the bind address from its settings, so set them before run().
    mcp.settings.host = args.host
    mcp.settings.port = args.port
    from mcp.server.transport_security import TransportSecuritySettings
    from http_transport import TokenAuthMiddleware
    import uvicorn
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *args.allow_host],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*", *args.allow_origin],
    )
    uvicorn.run(TokenAuthMiddleware(mcp.streamable_http_app(), token), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
