# sw-mcp

面向 SolidWorks 桌面自动化的 MCP Server，兼含上游继承的 Skill、无 CAD 开放格式工具与桌面端源码。

本仓库（[ALHDLIOX/sw-mcp](https://github.com/ALHDLIOX/sw-mcp)）是 [wzyn20051216/solidworks-automation-skill](https://github.com/wzyn20051216/solidworks-automation-skill) 的个人维护 Fork，保留原有 MIT 许可与作者版权。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20streamable--http-blue)](mcp-server/README.md)

## 核心能力与架构

本 Fork 以 `mcp-server/server.py` 为主入口，重点维护工具发现、跨机传输、防卡死恢复和可复用工程图配方。

### MCP 工具面与暴露模式

服务端在 `mcp-server/policy.py` 与 `mcp-server/server.py` 中登记了 89 个命名工具（25 个只读、58 个写操作、6 个破坏性操作），所有工具名均控制在 40 字符以内（当前最长 39 字符，由 `scripts/validate_mcp.py` 校验）。

- **默认发现模式（`SW_MCP_DISCOVERY=search`）**：`tools/list` 只返回 3 个入口（`sw_search_tools`、`sw_describe_tool`、`sw_call_tool`），客户端按需检索并调用全部 89 个工具，减少初始上下文占用。
- **完整模式（`SW_MCP_DISCOVERY=full`）**：直接暴露全部 89 个命名工具，适合需要客户端逐工具展示权限提示的场景。
- **策略与审批（`SW_MCP_APPROVAL`）**：默认 `auto`（发现模式走 `task`，完整模式走 `client`），也可设为 `server`（本地逐次审批账本）、`elicit` 或 `off`。写操作与破坏性操作经过同一套策略分级。

### 本地与跨机传输

服务端同时支持 `stdio` 与 `--transport streamable-http` 两种传输，共用同一套工具注册表和执行检查。

- **本机模式（`stdio`，默认）**：由本机 MCP 客户端作为子进程启动，适合客户端与 SolidWorks 位于同一台 Windows 主机。
- **跨机模式（`--transport streamable-http`）**：通过 HTTP 端点 `/mcp` 暴露工具（需安装可选依赖 `uvicorn`），适合 Mac 或 Linux 客户端经 SSH 隧道或内网调用 Windows 宿主上的 SolidWorks。非回环监听强制要求 `SW_MCP_TOKEN` 和显式 `--allow-host`。

### 并发隔离与防卡死机制

SolidWorks 是单实例桌面 COM 应用，不支持多客户端并发调用。服务端从线程池、串行锁、探活和抢占重启四个环节控制稳定性：

- **专用线程池**：同步工具在 16 线程的 SW 工具池执行，`solidworks_recover` 与 `solidworks_health_check` 走独立的 2 线程诊断池，单个卡住的调用不会阻塞事件循环。
- **全局串行锁**：所有 SolidWorks COM 操作串行排队，锁被占用时后续请求最多等待 300 秒，超时返回 `SolidWorksBusyTimeout`。
- **连接前探活与卡死自动重启**：每次连接先在独立后台探活线程读取实例响应（超时由 `SW_MCP_PROBE_TIMEOUT` 控制，默认 12 秒）；已注册实例连续满足卡死证据达 `SW_MCP_HUNG_RESTART_SECONDS`（默认 300 秒）时才自动重启，可设 `SW_MCP_AUTO_RESTART=0` 关闭。
- **手动恢复与抢占重启**：`solidworks_recover` 不拿锁即可读取锁状态并枚举或关闭阻塞对话框；`solidworks_restart` 支持强杀重连（需 `confirm=true`，存在未存盘文档或读不到文档时需 `force=true`）。当只读工具或白名单只写预览工具卡死占锁时，`solidworks_restart(confirm=true, force=true)` 会在等待 `lock_timeout_seconds`（默认 60 秒）后执行抢占重启，正在写入或保存文档的持锁操作不会被抢占。

### 可复用工程图配方

给已有 `SLDPRT` 出图时，本 Fork 用 JSON 配方代替一次性 COM 脚本，提供 CLI（`scripts/draw_from_recipe.py`）和 MCP（`solidworks_generate_drawing_from_recipe`）两个入口。

- 配方定义视图位置与比例、基于模型实体或模型坐标选点/选边的关联尺寸（水平、竖直、对齐、直径）、可选剖视图（`section_views`）、带指引线注释和六字段 A3 标题栏。
- 执行器在单次 SolidWorks 会话内完成出图、保存重开尺寸回读、最终 PDF 文字校验与 PNG 预览渲染，并保护已有输出文件不被覆盖。
- 本地运行产物统一放在 `output/<part-or-task>/`（已在 `.gitignore` 中忽略，不入库）：`model/` 放原生模型与交换格式，`delivery/` 放当前工程图、PDF 和预览，`history/` 放旧版，`verification/` 或 `debug/` 放核对证据。

## 主要工具分组

服务端暴露的 89 个工具按用途分为六组，完整工具清单、参数与副作用分级见 [`mcp-server/README.md`](mcp-server/README.md) 与 [`capabilities.yaml`](capabilities.yaml)。

| 分组 | 代表工具 | 用途 |
|---|---|---|
| 建模与草图 | `solidworks_create_basic_part`、`solidworks_sketch_and_extrude`、`solidworks_revolve`、`solidworks_create_hole_feature`、`solidworks_create_ref_plane`、`solidworks_fillet`、`solidworks_chamfer`、`solidworks_shell`、`solidworks_pattern`、`solidworks_mirror_feature`、`solidworks_edit_sketch_points`、`solidworks_update_dimension`、`solidworks_extrude_sketch`、`solidworks_delete_feature`、`solidworks_build_round_sweeps` | 零件建模、草图编辑、参考面、孔槽、局部返修与尺寸修改 |
| 装配与配合 | `solidworks_add_component`、`solidworks_set_component_fixed`、`solidworks_set_component_state`、`solidworks_add_coincident_mate`、`solidworks_add_distance_mate`、`solidworks_add_concentric_mate`、`solidworks_import_step_into_active`、`solidworks_import_step_part`、`solidworks_replace_imported_body`、`solidworks_replace_component`、`solidworks_add_rotary_motor` | 插入/定位组件、添加配合、STEP 导入替换与旋转马达算例 |
| 检查、测量与清理 | `solidworks_inspect_features`、`solidworks_list_visible_sketch_ref`、`solidworks_set_sketch_ref_visibility`、`solidworks_rebuild_check`、`solidworks_interference_check`、`solidworks_measure_clearance`、`solidworks_mass_properties`、`solidworks_bounding_box`、`solidworks_get_selection`、`solidworks_list_dimensions`、`solidworks_set_material`、`solidworks_set_custom_properties`、`solidworks_inspect_configurations`、`solidworks_review_active` | 特征树检查、外露草图/参考几何清理、重建核对、干涉与间隙测量、材质属性与多视角预览 |
| 工程图与导出 | `solidworks_generate_drawing_from_recipe`、`solidworks_generate_drawing`、`solidworks_review_drawing`、`solidworks_inspect_drawing`、`solidworks_export_active`、`solidworks_batch_export_files`、`solidworks_export_assembly_bom`、`solidworks_pack_and_go` | 配方或 DrawingSpec 出图、图纸审查、多格式导出、BOM 与 Pack and Go |
| 连接、文档与恢复 | `solidworks_health_check`、`solidworks_connect`、`solidworks_recover`、`solidworks_restart`、`solidworks_lookup_api`、`solidworks_list_documents`、`solidworks_open_document`、`solidworks_new_document`、`solidworks_activate_document`、`solidworks_save_document`、`solidworks_close_documents` | 环境诊断、连接/重启、卡死恢复、API 查证与文档生命周期管理 |
| 无 CAD 开放格式与复核 | `cadstudio_write_open_format`、`cadstudio_create_ocp_loft`、`cadstudio_create_ocp_surface`、`cadstudio_build_dxf_preview_scene`、`cadstudio_read_artifact`、`cadstudio_check_dfm`、`cadstudio_check_drc`、`cadstudio_check_routing`、`cadstudio_prepare_fea`、`cadstudio_run_fea`、`design_spec_validate`、`design_spec_build` | OCCT 无头几何写入、DXF 预览、产物取回与 DFM/DRC/Routing/FEA 复核 |

## 快速开始

### 环境要求

- **操作系统与 CAD**：原生 SolidWorks COM 工具需要 Windows 10/11 和本机已安装并获得许可的 SolidWorks（安装后至少手动启动一次完成 COM 注册）。仅调用无 CAD 开放格式工具时不要求安装 SolidWorks。
- **Python**：3.10 及以上。
- **Node.js**：可选，20 及以上，仅在使用 MCP 多客户端自动注册脚本、Skill 安装器或前端构建时需要。

### 克隆、安装依赖与只读自检

```powershell
git clone https://github.com/ALHDLIOX/sw-mcp.git
cd sw-mcp
python -m pip install -r requirements.txt -r mcp-server/requirements.txt

# 仅在使用无 CAD 开放格式（OCCT）工具时安装：
python -m pip install -r requirements-occt.txt
```

运行只读环境自检（不会启动或关闭 SolidWorks）：

```powershell
python scripts/cad_doctor.py
python scripts/sw_capability_probe.py
```

模板与材料库默认自动探测；非标准安装路径配置见 [`config/README.md`](config/README.md) 与 [`config/runtime.example.json`](config/runtime.example.json)。

### 接入 MCP：本机 stdio

自动注册到 Codex、Claude Code、Claude Desktop、Cursor 或 Windsurf（写入前会生成 `.bak` 备份）：

```powershell
node mcp-server/register_all_ai_mcp.js --clients codex,claude-code,cursor
```

或在客户端配置中直接以 stdio 方式拉起服务端：

```powershell
python mcp-server/server.py
```

### 接入 MCP：跨机 streamable-http

在运行 SolidWorks 的 Windows 主机上安装 `uvicorn` 并启动 HTTP 传输：

```powershell
python -m pip install uvicorn
$env:SW_MCP_TOKEN = "<替换为随机共享密钥>"
python mcp-server/server.py --transport streamable-http --host 127.0.0.1 --port 8000 --output-root "C:\cad-output"
```

在 Mac 或 Linux 客户端通过 SSH 端口转发访问 `http://127.0.0.1:8000/mcp`，并在请求头附带 `Authorization: Bearer <共享密钥>`。如果需要直接监听非回环地址（如 `--host 0.0.0.0`），必须同时设置 `SW_MCP_TOKEN` 并通过 `--allow-host` 指定允许的 Host。完整参数、审批账本与远端产物取回见 [`mcp-server/README.md`](mcp-server/README.md)。

### 运行可复用工程图配方

```powershell
# 离线校验配方格式
python scripts/draw_from_recipe.py --recipe examples/peek_bracket_drawing.json --validate-only

# 在 Windows 真机调用 SolidWorks 生成工程图、PDF 和 PNG 预览
python scripts/draw_from_recipe.py --recipe examples/peek_bracket_drawing.json --model output/peek_bracket/model/PEEK_CONNECTING_BRACKET.SLDPRT --out-dir output/peek_bracket/delivery --version 2024
```

配方字段、剖视图与模型坐标选边规则见 [`subskills/solidworks-engineering-drawing/references/recipe-workflow.md`](subskills/solidworks-engineering-drawing/references/recipe-workflow.md)。

## 验证与运行边界

离线测试和真机验收不能互相替代：

- **离线测试与托管 CI**：`.github/workflows/windows-release.yml` 运行在 GitHub 托管的 `windows-2022` 环境中，包含 `governance-gate`、`python-tests`（`pytest`、`scripts/validate_skill.py`、`scripts/validate_mcp.py`、`scripts/release_check.py`）、`frontend-tests`、`rust-tests`、`package-build`，并汇总为必需检查 `test-and-build`。托管 CI 不安装也不启动真实 SolidWorks 或 AutoCAD。
- **Windows 真机验收**：原生 COM 建模、装配、干涉检查、工程图与运动算例必须在装有许可 SolidWorks 的 Windows 主机上执行验收。各项能力已记录的验证版本（含 2024、2026 等不同条目）、状态等级（`verified` / `stable` / `pilot` / `blocked`）与具体限制以 [`capabilities.yaml`](capabilities.yaml) 为准。换机器或换版本前应先跑自检，并按实际目标任务复核产物。

本地离线基础检查命令：

```powershell
python scripts/validate_skill.py
python scripts/validate_mcp.py
python -m pytest -q
```

## 继承自上游的其余组件

仓库保留了上游的配套组件，按需取用即可：

- **Skill 与子技能**：根目录 [`SKILL.md`](SKILL.md) 与 [`subskills/`](subskills/) 组织了工程图、螺纹孔、CNC 圆角、VibeCAD 等专项工作流；可通过 `npx github:ALHDLIOX/sw-mcp --target claude` 或克隆后执行 `node install.js` 安装，索引见 [`SUBSKILLS.md`](SUBSKILLS.md)。
- **CAD Studio 桌面端源码**：[`apps/workbench-ui/`](apps/workbench-ui/README.md) 为 React + Tauri 桌面工作台源码。本 Fork 目前直接从源码维护，不分发预编译安装包；构建与使用见 [`apps/workbench-ui/README.md`](apps/workbench-ui/README.md) 和 [`docs/CAD_STUDIO_USER_MANUAL.md`](docs/CAD_STUDIO_USER_MANUAL.md)。
- **无 SolidWorks 开放格式能力**：通过 OCCT/OCP 隔离进程无头读写 `STEP`、`IGES`、`BREP`、`STL`、`OBJ`、`GLB`、`DXF`、`SVG`、`PDF`、`PNG` 并输出几何与 SHA-256 证据，不生成原生 `SLDPRT` / `SLDASM` / `SLDDRW`，详情见 [`capabilities.yaml`](capabilities.yaml)。
- **AutoCAD 子技能**：位于 [`subskills/autocad-automation/README.md`](subskills/autocad-automation/README.md)，提供无头 DXF 预览以及受限的 AutoCAD 2024 脚本和 .NET 桥接能力（ActiveX COM 路径当前仍受限，具体边界见 [`capabilities.yaml`](capabilities.yaml)）。

## 文档导航

| 主题 | 文档 |
|---|---|
| MCP 配置、审批、防卡死与全部 89 个工具 | [`mcp-server/README.md`](mcp-server/README.md) |
| 可复用工程图配方工作流 | [`subskills/solidworks-engineering-drawing/references/recipe-workflow.md`](subskills/solidworks-engineering-drawing/references/recipe-workflow.md) |
| 能力矩阵与版本限制 | [`capabilities.yaml`](capabilities.yaml) |
| 原生圆截面路径与 STEP 替换工具 | [`docs/native-wire-tools.md`](docs/native-wire-tools.md) |
| 子技能索引 | [`SUBSKILLS.md`](SUBSKILLS.md) |
| 执行层架构与可靠性评估 | [`docs/architecture/execution-core.md`](docs/architecture/execution-core.md) · [`docs/architecture/v2-evaluation.md`](docs/architecture/v2-evaluation.md) |
| API 查证与排障 | [`references/api-lookup.md`](references/api-lookup.md) · [`references/troubleshooting.md`](references/troubleshooting.md) |
| 模板与非标准路径配置 | [`config/README.md`](config/README.md) |
| CAD Studio 桌面端源码与手册 | [`apps/workbench-ui/README.md`](apps/workbench-ui/README.md) · [`docs/CAD_STUDIO_USER_MANUAL.md`](docs/CAD_STUDIO_USER_MANUAL.md) |
| 示例与配方样例 | [`examples/`](examples/) · [`examples/peek_bracket_drawing.json`](examples/peek_bracket_drawing.json) |
| 贡献说明 | [`CONTRIBUTING.md`](CONTRIBUTING.md) |

## License & Attribution

- 许可证：[MIT](LICENSE)
- 问题反馈：[ALHDLIOX/sw-mcp Issues](https://github.com/ALHDLIOX/sw-mcp/issues)
- 上游致谢：本项目 Fork 自 [wzyn20051216/solidworks-automation-skill](https://github.com/wzyn20051216/solidworks-automation-skill)，保留原有 MIT 许可与贡献者版权。

## English

`sw-mcp` is a personal fork of [wzyn20051216/solidworks-automation-skill](https://github.com/wzyn20051216/solidworks-automation-skill), maintained at [ALHDLIOX/sw-mcp](https://github.com/ALHDLIOX/sw-mcp) with a primary focus on the SolidWorks MCP Server. It exposes 89 named tools (all within the 40-character limit) for part modeling, assembly mates, inspection and cleanup, engineering drawings, export, and headless open-format workflows, offering a default 3-tool discovery mode (`SW_MCP_DISCOVERY=search`) and an optional full tool surface (`SW_MCP_DISCOVERY=full`). The server supports both local `stdio` and remote `--transport streamable-http`, serializes SolidWorks COM calls behind a global lock on dedicated worker threads, and adds pre-connect hang probing plus preemptive restart recovery (`solidworks_recover`, `solidworks_restart`). Reusable JSON drawing recipes (`scripts/draw_from_recipe.py` and `solidworks_generate_drawing_from_recipe`) drive native associative dimensions, optional section views, leader notes, PDF checks, and PNG previews while writing local outputs under Git-ignored `output/<part-or-task>/`. Upstream skills, CAD Studio desktop source, headless OCCT tools, and the AutoCAD subskill remain available in the repository under the MIT License.
