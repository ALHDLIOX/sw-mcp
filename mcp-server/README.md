# SolidWorks MCP Server

### Reusable drawing recipes

`solidworks_generate_drawing_from_recipe` accepts `recipe_path`, `output_dir`, optional `source_model` and `version`. It uses the same validated runner as `python scripts/draw_from_recipe.py`: native associative dimensions, four standard views, optional `section_views` (cut line in model mm, projected onto the parent view), leader notes and dimensions that pick model points or edges by model coordinates (projection-checked; horizontal, vertical, aligned), a simple six-field A3 title block, save/reopen checks, PDF and PNG. Existing output files are protected. Start with `examples/peek_bracket_drawing.json`; see [the recipe workflow](../subskills/solidworks-engineering-drawing/references/recipe-workflow.md). The legacy `solidworks_generate_drawing` DrawingSpec contract is unchanged.

本目录提供一个本地 MCP Server，同时暴露无 CAD 开放格式工具和 SolidWorks COM 白名单工具。MCP 与 CAD Studio、Skill、CLI 共用能力清单和数据协议。

SolidWorks 是 Windows 桌面 COM 应用，不适合远程多客户端并发；因此本 server 默认使用 `stdio`，并在内部用全局锁串行执行所有 SolidWorks 操作。

同步工具都在专用线程池里执行（SW 工具池 16 线程；`solidworks_recover` 和 `solidworks_health_check` 另用 2 线程的诊断池），事件循环不会被一个卡住的工具占住。SolidWorks 操作仍靠全局锁串行：锁被占时后来的工具最多等 300 秒，然后返回 `SolidWorksBusyTimeout`；`solidworks_recover` 不拿锁读锁状态、枚举并可关闭对话框，只在 COM 探活那一步用 `probe_timeout_seconds` 试锁，被占时返回 `status=locked`（带 `holder` 和 `dialogs`）；`solidworks_health_check` 的依赖和注册检查不拿锁，`start_solidworks=true` 时用 `lock_timeout_seconds`（默认 3 秒）试锁，被占时跳过在线检查并报告占用者。每个线程拿到锁后各自 CoInitialize（STA），只用本线程的连接缓存和草图选择缓存。

除 `stdio` 外，还可用 `--transport streamable-http` 把同一套工具以 HTTP 方式暴露，供**不在同一台机器上**的 MCP 客户端连接（例如 Linux 上的 agent 远程驱动 Windows 上的 SolidWorks）。此时全局串行锁依然生效，请仍然只接一个客户端。

## 环境要求

- Windows 10/11
- 仅调用 `cadstudio_write_open_format` 时不需要安装 SolidWorks/AutoCAD
- 原生 SolidWorks 操作以 SolidWorks 2026 为支持与验收目标；安装后至少启动一次，完成 COM 注册
- Python 3.10+
- Python 依赖：

```powershell
pip install -r mcp-server\requirements.txt
```

## 启动

在仓库根目录运行：

```powershell
python mcp-server\server.py
```

该命令通常由 MCP 客户端作为子进程启动，不需要手动长期运行。

## 工具发现模式（默认）

默认 `SW_MCP_DISCOVERY=search`：`tools/list` 只暴露三个发现入口，89 个原生工具可按需检索。
默认信任客户端已取得当前任务授权，任务内调用不再逐次请求服务端批准；需要更严格控制时
可启用 `server` 模式。初始工具列表体积可通过
`python -m pytest -q tests/test_mcp_discovery_quality.py` 验证。

| 入口 | 作用 |
| --- | --- |
| `sw_search_tools` | 按中英文说法检索候选，返回名称、说明、相关度和副作用等级；不执行操作 |
| `sw_describe_tool` | 读取单个工具的完整输入 Schema、副作用等级和是否需要人工批准 |
| `sw_call_tool` | 按名称执行；经过策略检查，审批行为取决于所选模式及其信任边界 |

直接点名调用被隐藏的原生工具同样会经过网关，未知工具一律拒绝。

需要客户端逐工具展示权限提示时，用 `SW_MCP_DISCOVERY=full` 显示全部 89 个命名工具。
两种模式共用同一套执行检查；`stdio` 和 `--transport streamable-http` 行为一致。

### 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SW_MCP_DISCOVERY` | `search` | `search` 发现模式；`full` 原生命名工具 |
| `SW_MCP_APPROVAL` | `auto` | `auto`：发现模式用 `task`、完整模式用 `client`；`task`：信任客户端的任务授权，不逐次确认；`server`：本地逐次审批账本；`client`：交给客户端逐工具审批，仅允许完整模式；`elicit`：走 MCP elicitation（可能被 agent 自动应答）；`off`：关闭服务端审批 |
| `SW_MCP_APPROVAL_DIR` | `%LOCALAPPDATA%\SolidWorksMCP\approvals` | 审批账本目录 |
| `SW_API_LOOKUP_NETWORK` | `on` | 设置 `off` 禁止本项目 API 查证访问官方文档；不控制客户端自己的搜索 |
| `SW_MCP_PROBE_TIMEOUT` | `12` | 连接前探活超时秒数；已注册的 SolidWorks 超过它没响应就报 `SW_INSTANCE_NOT_RESPONDING`；`0` 关闭探活 |
| `SW_MCP_HUNG_RESTART_SECONDS` | `300` | 已注册（ROT 里能看到）的实例卡死时，卡死证据要持续这么久才自动重启；`0` 表示首次判定就重启 |
| `SW_API_LOOKUP_AUTO_INSTALL` | `on` | 设置 `off` 禁止 API 查证自动安装依赖和恢复帮助文件 |
| `SW_AUTO_INSTALL_DEPENDENCIES` | `on` | 设置 `off` 禁止基础 COM 预检和桌面执行器自动安装依赖 |

`solidworks_lookup_api` 支持 `interface` + `member` 或自然语言 `task`，按目标版本查证本机类型库、API Help 和官方文档；直读失败且无缓存时使用匿名 Parallel，仅发送公开版本、接口、成员及官方链接。默认按需自动配置依赖，MCP 注解因此标记为可能修改环境；`auto_install=false` 禁用安装，`offline=true` 禁用联网和安装。服务端会按参数区分副作用，用户配置的服务端审批模式仍然生效。结果区分版本证据、来源和获取时间，不能代替真机验证。多个目标无法确定时不会猜测或启动 SolidWorks。`solidworks_connect` 支持可选 `version` 年份并检查实际连接版本。

### 重启 SolidWorks

`solidworks_restart` 先读出已打开和未存盘的文档写进日志与返回值，再强杀 `SLDWORKS.exe`、重新启动（不删任何文件），轮询 `GetActiveObject` 直到注册，默认等 120 秒（入参 `start_timeout_seconds` 或 `SW_MCP_RESTART_TIMEOUT`）。必须传 `confirm=true`；有未存盘文档、读不出是否未存盘的文档、或有进程但读不到文档列表（COM 不可达，无法确认有没有未存盘修改）时，没传 `force=true` 一律拒绝。手动重启只处理和服务同会话的 `SLDWORKS.exe`，别的会话里的实例在返回的 `untouched_pids` 里列出、不会被碰；文档清单只覆盖 ROT 里的那一个实例，同会话还有其它实例时，它们按“读不到”处理，同样需要 `force=true`。

**锁被占时的抢占重启（#69）**：别的工具卡在模态框或 COM 调用里、一直占着 SW 操作锁时，`solidworks_restart(confirm=true, force=true)` 先等锁 `lock_timeout_seconds`（默认 `SW_MCP_RESTART_LOCK_TIMEOUT` 或 60 秒，给正在保存/导出的操作留时间），仍拿不到才抢占。持锁的是冷启动或另一次重启时**不抢占**（`SW_RESTART_PREEMPT_REFUSED`）；持锁工具不是只读类（按 `policy.py` 分级为 READ，`solidworks_connect`、`solidworks_review_active`、`solidworks_review_drawing` 除外——后两者只写预览图和报告，不保存模型文档；写操作、未登记的新工具、工具名未知一律算写，因为可能正在保存/导出/改文档）也**不抢占**，返回 `SW_RESTART_HOLDER_IS_WRITE`、`holder_tool` 和 `holder`。杀进程前一刻会再核对持锁者的工具名和代次，换人了就放弃并返回 `SW_RESTART_HOLDER_CHANGED`，什么都不杀。抢占不拿锁，直接结束服务最近连过的那个 `SLDWORKS.exe`（只杀这个 PID；记不到或已退出时取唯一的同会话实例，返回 `target_source` 写明来源；同会话有多个分不清则拒绝 `SW_RESTART_PREEMPT_AMBIGUOUS`）。未存盘检查：文档清单必须读自目标 PID 的那个实例，读到别的实例按读不到处理；能读到且有未存盘（含状态读不出）时**即使有 `force` 也拒绝**；读不到（卡死）才凭 `force` 继续，返回 `unsaved_check: "unreadable"` 并写明“无法确认未存盘文档”（杀进程之后的失败返回同样带 `preempted` / `unsaved_check`）。结束进程后原持锁线程的 COM 调用会抛 RPC 错误并释放锁，抢占方最多等 `release_wait_seconds`（默认 30 秒）拿锁，**拿到锁才拉起**并附着新实例（没有进程可杀时也一样，避免和排队的请求各起一个）。等不到锁：持锁者没变返回 `SW_RESTART_HOLDER_STILL_RUNNING`（原请求线程仍未退出，不拉起；它若永远不退出只能重启 MCP 服务）；持锁者已换成排队请求（多半正在冷启动）返回 `SW_RESTART_HOLDER_CHANGED`。抢占后的冷启动窗口内再次抢占，如果窗口内起来了新实例，返回 `SW_RESTART_PREEMPT_IN_PROGRESS`，不杀它。不传 `force` 时锁被占仍返回 `SolidWorksBusyTimeout` 和 `holder`，行为不变。自动重启不受这把锁挡：它在 `solidworks_connect` / `health_check` 里持锁运行；但持锁操作卡在连接之后的 COM 调用里时，没有任何路径会触发自动重启，这种情况只能用上面的抢占。

没有 SolidWorks 进程时，连接会和 `solidworks_restart` 一样按可执行文件启动并轮询 `GetActiveObject` 直到注册进 ROT（同一套超时 `SW_MCP_RESTART_TIMEOUT`、breakaway 和 `SW_MCP_RESTART_TASK`；ROT 之后的就绪等待只用同一期限剩下的时间），不再用 `Dispatch` 经 COM 激活拉起——那样的实例带 `-Embedding`、不在 ROT 里，其它进程、服务重启后的首次连接和 `solidworks_restart` 读文档清单都连不上（#61）。冷启动期间锁状态写“正在启动 SolidWorks，最长约 N 秒”，`solidworks_recover` 据此提示等待、不建议结束进程。已启动但超时仍不在 ROT 里报 `SW_LAUNCH_TIMEOUT`，进了 ROT 但没加载完报 `SW_START_TIMEOUT`，两者都不杀进程，稍后重试即可；启动任务失败报 `SW_RESTART_TASK_FAILED`，其它启动异常报 `SW_LAUNCH_FAILED`。启动前就失败、还没有任何进程的三种情况（找不到对应年份的 `SLDWORKS.exe`、路径含引号、服务所在 Job 不允许 breakaway）才退回 `Dispatch` 兜底，返回的 `launch_method` 为 `dispatch`、`warnings` 写明真实原因和该实例不在 ROT 里。请求了 `version` 时按年份找 exe（安装发现认不出年份的，读 exe 文件版本主号换算）；**设了 `SW_MCP_RESTART_TASK`（任务模式）时不支持 `version`**：任务启动的是任务里写死的 exe，版本不符会在附着后报 `SW_VERSION_MISMATCH` 或等满超时。实例进 ROT 后别的客户端可以附着上去；`SolidWorksSession` 和 `cad_doctor` 对自己拉起的实例，会话结束时没有文档就会关闭它，中途附着的客户端会随之断开。

`solidworks_connect` 和 `solidworks_health_check(start_solidworks=true)` 遇到 `SW_INSTANCE_NOT_READY` 时，**只有拿到卡死证据才自动重启**，结果里写明“已自动重启”和原因。条件全部满足才杀：

- 只处理和 MCP 服务同一 Windows 会话的 `SLDWORKS.exe`；
- 探测 15 秒（不沿用调用方的 `wait_seconds`）内 `GetActiveObject` 始终取不到，取到则报错不杀；
- 进程已超过 120 秒加载保护期，且主窗口持续无响应（`IsHungAppWindow`）或始终没有主窗口；
- 探测期内进程 CPU 时间几乎不增长（增长超过 1 秒说明在重建或打开文件，不算卡死；CPU 时间读不到时同样不杀）。

不满足时照旧报 `SW_INSTANCE_NOT_READY`，信息里写明没重启的原因（权限级别/会话不同导致 ROT 看不见、仍在加载、窗口可响应等），不占频率额度。另外：同一服务进程 10 分钟内自动重启最多 1 次，超过报 `SW_RESTART_RATE_LIMITED`；`SW_MCP_AUTO_RESTART=0` 关闭；进程不存在时 `connect` 照旧直接启动，不算重启。杀进程时读不到未存盘列表，照常重启并在日志里写明。如果根因其实是“COM 启动的实例不在 ROT 里”，此时主窗口响应正常，自动路径按设计不会重启，需要手动调用 `solidworks_restart`。

**已注册但卡死的实例**：每次连接检查（所有工具开头的 `connect_solidworks`，包括缓存的连接）先在一个后台探活线程里取实例并读 `RevisionNumber`，只等 `SW_MCP_PROBE_TIMEOUT`（默认 12 秒：正常是毫秒级，重建/打开大文件可能忙十几秒，又要短于客户端常见的 60 秒超时），超时报 `SW_INSTANCE_NOT_RESPONDING`，不再无限阻塞、不再占着全局锁。探活线程全进程只有一个；它卡在调用里时，后续调用发现那次已卡满超时就立即失败，调用返回后自动恢复。`solidworks_connect` 和 `solidworks_health_check(start_solidworks=true)` 遇到它走和上面同一套卡死证据（探测期内探活始终没恢复，其余条件相同），但已注册的实例很可能正有人在用，所以更谨慎：**证据满足也先只报 `SW_INSTANCE_NOT_RESPONDING`，不立即杀**；从第一次判定卡死起，后续每次检查都连续满足证据达 `SW_MCP_HUNG_RESTART_SECONDS`（默认 300 秒）才自动重启，仍受 `SW_MCP_AUTO_RESTART` 和 10 分钟限频约束。期间只要有一次探活成功（任何工具调用都算）、主窗口有响应、CPU 在涨或取不到进程，计时清零。**计时只在有工具调用进来时推进，没有后台定时器去主动杀进程**：卡死后没有调用就不会有任何动作，所以要在 5 分钟之后的某次调用里才会重启。COM 连不上（`SW_INSTANCE_NOT_READY`）仍按 #48 原逻辑，不受这个时间约束。证据不足（CPU 在涨、窗口能响应、进程太新）只返回错误，不杀。重启前读文档清单也走探活线程：卡死时读不到，照上面的规矩仍重启；读得到说明已恢复，不杀。其它工具遇到它只返回错误（`status: blocked`），建议稍后重试、`solidworks_recover` 查弹框，确认已卡死且无未存盘文档后手动 `solidworks_restart`；手动重启在探活开着时同样经探活线程读清单，卡死读不到就按“读不到”处理，需要 `force=true` 才杀，不会在服务线程上无限阻塞。卡住的探活已满超时时，新调用先给 1 秒宽限，期间它返回了（例如弹框刚被关掉）就重新真探一次，否则才快速失败。

重启日志除返回值外，追加写入 `SW_MCP_RESTART_LOG`（默认 `%TEMP%\sw-mcp-restart.log`）。

新实例不能是 MCP 服务的子进程，否则重启或停止 `sw-mcp-http` 计划任务时会被任务的 Job 一并杀掉。两种启动方式：

- 默认：`CREATE_BREAKAWAY_FROM_JOB | DETACHED_PROCESS` 运行 `cmd /c start "" "<SLDWORKS.exe>"`（路径全程加引号）。Job 不允许 breakaway 时报 `SW_RESTART_BREAKAWAY_DENIED`，不会静默留在 Job 里。
- 设置 `SW_MCP_RESTART_TASK=<任务名>`：改用 `schtasks /Run /TN <任务名>` 启动一个预先建好的任务。建任务示例（管理员，用户和路径按实际改）：`schtasks /Create /TN sw-mcp-launch-sw /TR "\"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe\"" /SC ONCE /ST 00:00 /IT /RU <登录用户> /F`。

### 任务授权和可选逐次审批

默认 `task` 模式由客户端或用户负责界定任务授权；MCP 服务端**不能验证**客户端是否实际
询问过用户，不提供逐工具权限隔离。服务端仍会拒绝未登记的工具，并沿用参数校验、
目标限制与 SolidWorks 串行执行；具备相同本机权限的进程可以绕过本服务。

已保存文档的活动文档操作可选传入 `document_target`（绝对 `path` 和 `process_id`），
服务端将核对目标；不传时沿用工具原有的活动文档行为，以支持未保存文档和现有工作流。

以下是显式选择 `SW_MCP_APPROVAL=server` 时的逐次审批机制。

**信任边界：**审批账本和命令行运行在同一操作系统用户权限下。TTY 检查不能证明
输入来自真人：具有该用户权限的进程可能模拟终端或直接访问账本和签名密钥。因此，
账本适用于可信本地环境中的操作确认，不是隔离同用户 Agent 或恶意进程的安全边界。
需要可靠逐操作的人审时，应使用经过验证的可信客户端/独立审批机制；`client`、
`elicit` 和 `off` 模式也不能单凭配置名称保证存在人工确认。

工具可能使用活动文档、间接路径或输入文件中的引用。目前范围授权已停用，旧范围授权也不会
被消费。`server` / `elicit` 模式下，支持绑定的活动文档操作必须经 `sw_call_tool` 提供
`document_target`，包含已保存文档的绝对 `path` 和 SolidWorks `process_id`。例如先使用
`solidworks_connect` 读取 `process_id` 与 `document.path`，再把两者放进 `document_target`；
服务端将目标与参数一起展示并绑定到批准，在持锁获取活动文档时复核 PID 和路径。

未保存的文档、关闭文档、文档单位设置、添加组件、模型审查、Pack and Go 及原生子进程
操作暂不支持此绑定并保持阻止。PID 和路径用于定位，
不能证明文档内容或外部引用未变化，也不能隔离具有相同系统用户权限的进程。`full` +
`client` 或 `off` 保持原有客户端控制，但服务端不保证其审批有效。本机制尚未完成真实
SolidWorks 的目标切换验证，不应将其当作已验收的安全边界。

模型传入 `approved: true` 或类似参数不会生效。写操作被阻止时，返回内容会给出审批请求 ID，
需要在能访问本机的终端执行：

```powershell
python scripts\sw_mcp_approve.py list
python scripts\sw_mcp_approve.py approve <请求ID>
```

批准与「工具 + 完整参数摘要 + 服务端会话 + 有效期」绑定，一次性使用（默认 15 分钟）；
参数改变、服务端重启或更换会话后需重新请求批准。显式路径包含在参数中，但不代表
已校验输入文件内容、隐式引用或文档状态；不能将该机制用于不可信环境。
请求记录和授权记录各有 1000 条上限；达到上限时服务端安全拒绝新增记录，不自动删除
历史文件。用户需确认记录归属后自行备份和归档，才能继续使用审批。

### 回滚到旧行为

在 MCP 客户端配置里给 server 进程加环境变量：

```jsonc
{
  "command": "python",
  "args": ["C:\\path\\to\\mcp-server\\server.py"],
  "env": { "SW_MCP_DISCOVERY": "full", "SW_MCP_APPROVAL": "client" }
}
```

即恢复全部原生工具可见，并由客户端决定是否逐工具审批。不改环境变量、仅升级版本的客户端默认使用发现模式。

### 协议验证

```powershell
python scripts\validate_mcp.py            # 同时校验 full 和 search
python scripts\validate_mcp.py --mode search
```

发现模式校验会确认 3 个入口可见、每个必需工具都能按名称检索并读到 Schema；完整模式校验
89 个工具全部可见。

## HTTP 传输（streamable-http）

当 MCP 客户端与 SolidWorks 不在同一台机器上时（例如 Linux 上的 agent 驱动 Windows 上的 SolidWorks），无法让客户端直接拉起本机的 stdio 子进程，此时改用 HTTP 传输：

```powershell
python -m pip install uvicorn
$env:SW_MCP_TOKEN = "<替换为随机共享密钥>"
python mcp-server\server.py --transport streamable-http --host 0.0.0.0 --port 8000 `
  --allow-host "192.168.1.10:*" --output-root "C:\cad-output"
```

- 端点：`http://<本机IP>:8000/mcp`（Streamable HTTP，FastMCP 默认路径 `/mcp`）
- `--host` 默认 `127.0.0.1`；局域网访问需显式传 `0.0.0.0`，并放行对应端口的防火墙
- `--port` 默认 `8000`
- 也可用环境变量 `SW_MCP_HOST` / `SW_MCP_PORT` 提供默认值，命令行参数优先
- **`uvicorn` 是可选依赖**：仅在 `--transport streamable-http` 时需要；缺失时会给出明确提示
- 默认值仍是 `stdio`，现有 MCP 客户端配置无需改动
- 非回环监听必须设置 `SW_MCP_TOKEN` 和显式 `--allow-host`；Host 填客户端访问的实际 IP/域名，可重复指定
- 客户端请求携带 `Authorization: Bearer <共享密钥>`；浏览器客户端另需明确 `--allow-origin "https://客户端域名"`
- Host/Origin 校验保持开启；用本机私有测试端点验证过握手、401、错误 Host 与错误 Origin 拒绝
- 通过公网或不可信网络连接时，使用带 TLS 的反向代理或受控隧道保护传输

客户端配置示例（OpenCode / 其他支持 remote MCP 的客户端）：

```jsonc
{
  "mcp": {
    "servers": {
      "solidworks": {
        "type": "remote",
        "url": "http://192.168.1.10:8000/mcp",
        "headers": { "Authorization": "Bearer <共享密钥>" }
      }
    }
  }
}
```

客户端的 URL/headers 配置字段以对应客户端文档为准。该传输使用现有 MCP 进程和 COM 串行锁。

### 取回预览与交付文件

输出文件位于 `--output-root`（或 `SW_MCP_OUTPUT_ROOT`）内时，工具结果附加 `artifact_refs`，包含不透明 `artifact_id`、`uri`、文件大小和 SHA-256。未配置时只允许系统临时目录下的 `solidworks-automation-artifacts`；建议明确指定交付目录。

- 调用 `cadstudio_read_artifact`，参数为 `{"params":{"artifact_id":"<结果中的 ID>"}}`，小图返回标准 PNG 内容块。内联预览默认把长边缩放到 1024 像素以节省上下文；核对细部需要原始分辨率时再传 `full_size:true`。
- 用 `resources/read` 读取结果中的 `cad-artifact://delivery/...` URI，取回不超过 8 MiB 的原始二进制文件。
- 大文件用 `cadstudio_read_artifact`，设置 `as_preview:false`、`offset`、`max_bytes`，按 `next_offset` 拼接 base64 块；完成后比对 SHA-256。
- 读取适配复用既有 Artifact Ledger；文件改变、目录越界或任意路径参数均不能作为已验证产物读取。

远端输入仍需预先放到 CAD 主机；产物读取接口只服务已有交付文件。
工具**当前共 89 个**（含本 Fork 的配方出图工具 `solidworks_generate_drawing_from_recipe`）。发现模式下这些工具不出现在 `tools/list` 中，但检索、Schema 读取和执行行为与完整模式一致。`cadstudio_list_drc_rules` 列出设计审计规则；`cadstudio_check_drc` 检查中性文档并写报告，属于写操作，严格模式需要审批。API 查证可按需配置依赖，其权限行为见上文。

## Windows MCPB 扩展

在支持 MCPB 的桌面客户端中导入正式发布的 `SolidWorks-Automation-Skill-<版本>.mcpb`。
例如，在 Claude Desktop 的扩展设置中进入高级设置，选择 **Install Extension…** 并打开该文件。
原生 SolidWorks 工具需要已安装并获得许可的 SolidWorks。扩展沿用 MCP 服务的发现模式和写操作审批。

启动器会查找 `uv` 并按包内锁文件准备 Python 3.12 环境。首次运行需要能够获取 Python 和依赖。
如果客户端日志显示缺少 `uv`，请运行下列命令，随后完全退出并重开客户端，再启用扩展。
没有 WinGet 时，请参照 [uv 官方安装文档](https://docs.astral.sh/uv/getting-started/installation/)。

```powershell
winget install --id astral-sh.uv -e
```

从 Git 检出的仓库本地打包时，使用发布脚本生成标准包。Smithery 变体从同一个包生成，并从运行时注册表读取实际的工具输入 Schema。

```powershell
$version = (Get-Content package.json -Raw | ConvertFrom-Json).version
python .\scripts\build_mcpb.py
python .\scripts\build_smithery_mcpb.py `
  ".\release-output\SolidWorks-Automation-Skill-$version.mcpb" `
  ".\release-output\SolidWorks-Automation-Skill-$version-smithery.mcpb" --repo-root .
```

文件名带 `-smithery` 的变体用于 Smithery 的工具清单。桌面扩展请选标准包。
Windows 正式发布同时提供 MCPB 和带签名的 CAD Studio 安装包。

## 多客户端自动注册

本仓库提供多客户端注册器，会自动尝试把 `solidworks` MCP Server 注册到：

- Codex
- Claude Code
- Claude Desktop
- Cursor
- Windsurf

在仓库根目录运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\mcp-server\register_all_ai_mcp.ps1 -InstallDependencies
```

只注册指定客户端：

```powershell
powershell -ExecutionPolicy Bypass -File .\mcp-server\register_all_ai_mcp.ps1 -InstallDependencies -Clients codex,claude-code,cursor
```

Node.js 版本可直接用于 `npx` 安装器或 CI：

```powershell
node .\mcp-server\register_all_ai_mcp.js --install-dependencies
```

注册后可按客户端检查：

```powershell
codex mcp list
claude mcp list
```

> 通过本仓库 `npx` 安装时会自动运行多客户端注册器。某些 AI 客户端的纯 skill 导入不会执行安装脚本，需要在本地运行上述注册命令。

## Codex 专用注册

如果只想注册 Codex：

```powershell
powershell -ExecutionPolicy Bypass -File .\mcp-server\register_codex_mcp.ps1 -InstallDependencies
```

## 手动配置

把路径替换为你的本地仓库路径：

```json
{
  "mcpServers": {
    "solidworks": {
      "command": "python",
      "args": [
        "C:\\path\\to\\solidworks-automation-skill\\mcp-server\\server.py"
      ]
    }
  }
}
```

如果你的客户端支持命令行注册，也可以使用类似命令：

```powershell
codex mcp add solidworks -- python C:\path\to\solidworks-automation-skill\mcp-server\server.py
claude mcp add --scope user solidworks -- python C:\path\to\solidworks-automation-skill\mcp-server\server.py
```

## 已暴露工具

| 工具 | 说明 | 是否修改 SolidWorks |
|---|---|---|
| `cadstudio_resolve_backend` | 按能力真源、接口语义、可用运行时、Revision 和加载项条件选择 Python/C#/C++/SWBasic/OCCT 等后端 | 否 |
| `cadstudio_write_open_format` | 从本地 `.cadstudio.json` 白名单写出 STEP/IGES/BREP/STL/OBJ/GLB/DXF/SVG/PDF/PNG、Preview Manifest/Scene 和几何/哈希证据 | 否 |
| `cadstudio_build_dxf_preview_scene` | 只读 DXF 白名单转换为不覆盖旧文件的 `.scene.json` | 否 |
| `cadstudio_read_artifact` | 按交付 ID 返回 PNG 预览或有界二进制块，校验已有 Ledger 的 SHA-256 | 否 |
| `cadstudio_check_dfm` | 对 NeutralCadDocument 执行机加工、钣金、激光切割、3D 打印或注塑声明型 DFM 检查；缺关键输入返回 blocked，规则通过仍需人工复核 | 否 |
| `cadstudio_check_routing` | 校验中性 Routing 端点、分段、长度、弯曲半径、碰撞/间隙、支撑和 Routing BOM | 否 |
| `cadstudio_routing_preflight` | 探测 SOLIDWORKS Routing 类型库、加载项注册和许可证证据；缺证据返回 blocked | 否 |
| `solidworks_addin_host_status` | 只读检查 C# Add-in 程序集、HKCU/HKLM 注册层级、进程内 UI/事件诊断和阻塞码 | 否 |
| `solidworks_lookup_api` | 按目标版本查证 API；默认联网并按需自动安装依赖，不启动或修改 CAD | 按参数：默认可能修改环境；可关闭自动安装 |
| `cadstudio_fea_preflight` | 探测 CalculiX/Elmer 求解器，不执行任意命令 | 否 |
| `cadstudio_prepare_fea` | 从 FEA 1.0/1.1 请求生成版本化 CalculiX `.inp`，不运行任意脚本 | 否 |
| `cadstudio_run_fea` | 运行白名单 CalculiX 线性或受限非线性静力任务并解析位移、应力和收敛证据 | 否 |
| `cadstudio_run_fea_convergence` | 运行 3-8 档白名单网格并比较末两档位移/应力变化 | 否 |
| `cadstudio_review_advanced_geometry` | 校验复杂曲面/模具中性计划并返回 pilot/blocked 门禁证据 | 否 |
| `cadstudio_create_ocp_loft` | 从白名单封闭截面生成真实直纹 Loft STEP/BREP/STL，并重开验证 B-Rep | 否 |
| `cadstudio_create_ocp_surface` | 从严格 JSON 生成平滑 Loft、直线/圆弧 Sweep、闭壳 Knit 或开放面 Thicken，并返回连续性采样证据 | 否 |
| `solidworks_health_check` | 检查 Python 依赖、SolidWorks 检测、Motion 类型库和可选实时连接；连接时附带顶层/全部文档数、文档预算和进程私有内存 | 否 |
| `solidworks_connect` | 连接/启动 SolidWorks 并返回活动文档摘要；`SW_INSTANCE_NOT_READY` / `SW_INSTANCE_NOT_RESPONDING` 且有卡死证据时自动重启，见下方“重启 SolidWorks” | 是，可能自动强杀进程 |
| `solidworks_restart` | 强杀 SLDWORKS.exe 后普通方式重新启动并等 COM 注册，返回新 PID、内存和耗时；需 `confirm=true`，有未存盘或读不到文档时需 `force=true` | 是，未存盘修改会丢失 |
| `solidworks_new_document` | 新建零件/装配体/工程图 | 是 |
| `solidworks_create_basic_part` | 创建基础盒体/圆柱零件，可保存并设置文档颜色 | 是 |
| `solidworks_open_document` | 打开已有 SolidWorks 文档，返回 load_warnings、needs_rebuild 和装配体会话待重建列表 | 是 |
| `solidworks_list_documents` | 列出已打开文档（标题、路径、类型、未保存、needs_rebuild、needs_rebuild_count、只读、是否活动、top_level：false 表示是某个已打开装配体的组件）和 `active_path` | 否 |
| `solidworks_activate_document` | 把已打开文档切到前台并回读核对；可给完整路径或唯一的文件名（不分大小写），可选 `open_if_needed` 先打开（须给完整路径） | 是 |
| `solidworks_add_component` | 向活动装配体添加零件/子装配体，可选旋转（rot3x3，显式设变换并回读）和固定 | 是 |
| `solidworks_set_component_fixed` | 按组件名关键字固定或浮动装配体组件，返回回读的改前改后 `fixed` | 是 |
| `solidworks_list_components` | 列出装配体组件的名称、路径、配置、压缩/隐藏/固定状态和位置（mm、3x3 旋转） | 否 |
| `solidworks_get_selection` | 读活动文档当前选择（只读）：类型、所属组件、选择点（mm）、面/边几何、所属特征；平面给 `outward_normal`（已按 FaceInSurfaceSense 校正），圆柱/圆锥给 `internal`；从特征树里选的项没有有效选择点，返回 null；某项读失败时该项带 `error` | 否 |
| `solidworks_interference_check` | 对活动装配体运行干涉检查（`IAssemblyDoc.InterferenceDetectionManager`），返回干涉组件、体积和包围盒；隐藏实体与已忽略结果参与检查，同一多实体零件内部相交不计入，抑制组件不参与；不保存文档，详见下方“装配干涉检查 API” | 否 |
| `solidworks_measure_clearance` | 量两组组件间最短距离（mm）和两端最近点（装配体坐标），说明落在哪两个组件/实体之间；可选 `poses`（≤500 个，4×4 或 rot3x3+平移）让 group_a 里的一个顶层组件逐个摆位姿批量测距，测完恢复原变换并回读（`restore`）；不保存，文档可能被标成已修改；底层先试 `ClosestDistance` 再试 `IMeasure`（真机待验证）；不给 poses 只读，给了按写操作审批 | 否 |
| `solidworks_set_component_state` | 移动或旋转已有组件用这个工具：按精确名字改显隐、压缩或位置（绝对 `xyz_mm`，或在当前位置上平移的 `delta_mm`，二者不能同给）；固定组件按 `keep_fixed`（默认 true）自动 Unfix → 设变换并强制重建 → 回读核对 → 恢复 Fixed；位置没变（受配合约束）时报错并列出该组件的配合名；返回改前改后值；`rot3x3` 与列表返回同一约定（SolidWorks `ArrayData[0:9]`，第 i 行是组件第 i 根轴在装配体坐标系的方向，即常见列向量 R 的转置） | 是 |
| `solidworks_rebuild_check` | EditRebuild3 重建活动文档并检查几何与未保存状态，默认不写盘。总装同时比较组件位姿和待保存零件的体积与包围盒。保护仅覆盖本次重建，拦截后请人工核对，勿盲目重试。save_dirty=true 会备份并自底向上保存整个会话中符合 only_paths 的脏文档（含原有修改），省略白名单则不限路径。saved_paths 列出已保存的路径。服务端审批模式暂不支持多文档身份校验 | 是 |
| `solidworks_save_document` | 保存或另存为活动文档 | 是 |
| `solidworks_close_documents` | 按 `paths`（路径或文件名）只关指定文档并切回原活动文档；`pathless_titles` 按标题只关没有路径的文档（导入后未保存的），同名的有路径文档保留；不给目标时只关活动文档，`close_all` 关全部；`save_changes` 先保存再关 | 是，可能丢弃未保存修改 |
| `solidworks_add_coincident_mate` | 在两个组件的指定基准面/特征之间添加重合 Mate | 是 |
| `solidworks_add_distance_mate` | 在两个组件的指定基准面/特征之间添加距离 Mate | 是 |
| `solidworks_add_concentric_mate` | 按圆柱面半径范围添加同心 Mate，可选择是否锁转 | 是 |
| `solidworks_set_appearance` | 设置活动文档或指定组件外观颜色 | 是 |
| `solidworks_export_active` | 导出活动文档为 STEP/STL/IGES/Parasolid/PDF/DXF | 是，写输出文件 |
| `solidworks_inspect_configurations` | 读取配置清单和当前活动配置 | 否 |
| `solidworks_create_configuration` | 用 AddConfiguration3 创建/复用配置，可激活、重建、保存并回读 | 是 |
| `solidworks_activate_configuration` | 切换配置并用活动配置名和重建结果回读验证 | 是 |
| `solidworks_edit_sketch_points` | 按草图名 feature 批量移动已有点。moves 示例 `[{"from":[1,2],"to":[3,4]}]`，草图坐标单位 mm，可带 Z（默认 0）。二维草图目标 Z 必须为 0。tolerance_mm 仅用于起点匹配，默认 0.05 mm，重建后目标误差上限为 0.001 mm，匹配不唯一或重复命中时整批拒绝。重建后回读，约束或写入失败可能已部分修改，请核对后再试。 | 是 |
| `solidworks_update_dimension` | 按准确尺寸名修改参数，返回修改前后、重建和保存证据；传 `component` 时在活动装配体内就地修改该组件并保存零件文件 | 是 |
| `solidworks_list_dimensions` | 按特征树列出本地化尺寸名与当前值，可按 `component` 在装配上下文读取 | 否 |
| `solidworks_delete_feature` | 只删除一个出错特征并重建，保留其他特征和配合，用于局部返修 | 是，删除特征 |
| `solidworks_extrude_sketch` | 复用已有草图重新拉伸/切除，用于局部返修而不整件重建 | 是 |
| `solidworks_set_material` | 设置零件 `material`（如 AISI 316L Stainless Steel），按 `database`（默认 SOLIDWORKS Materials 或指定 .sldmat 路径）查找。无法唯一匹配时提示候选。回读校验后返回密度和质量（kg/g）。`configuration` 留空使用当前配置，不自动保存 | 是 |
| `solidworks_set_custom_properties` | 写入并回读文件级或配置级自定义属性 | 是 |
| `solidworks_batch_export_files` | 多文件、多格式批量导出并核验本轮产物 | 是，写输出文件 |
| `solidworks_export_assembly_bom` | 导出装配组件/属性 BOM CSV，强制人工复核 | 是，写输出文件 |
| `solidworks_pack_and_go` | 使用原生 Pack and Go 打包文档与引用 | 是，写输出文件 |
| `solidworks_review_active` | 导出多视角 BMP 预览和 JSON 审查报告；参数全可选（`views`、`zoom_to_components`、`hide_others`、`image_width/height`，`output_dir` 默认 `output/review/<时间戳>`），截完恢复视图、显隐、偏好，未恢复的项写在 `restore_failures`；`hide_others` 可能把文档标成已修改（`restore.save_flag` 给出前后值） | 是，写输出文件 |
| `solidworks_generate_drawing` | 按 DrawingSpec v1 生成 GB/T/ISO 工程图、SLDDRW、PDF、预览和审查报告；将 COM 尺寸位置与最终 PDF 文字框关联 | 是，写输出文件 |
| `solidworks_review_drawing` | 按 DrawingSpec 审查工程图结构、布局、尺寸链、孔槽和最终 PDF 尺寸文字边界 | 否，写审查输出 |
| `solidworks_inspect_drawing` | 只读读取工程图页、视图、尺寸、注释、表格和 BMP 预览证据 | 否，写审查输出 |
| `solidworks_create_hole_feature` | 创建盲孔、通孔、沉孔、沉头孔或半圆端槽，并返回参数证据 | 是 |
| `solidworks_create_ref_plane` | 以基准面（标准面或已建参考面）或平的面（给面上一点，mm）为基准建偏置参考面，可反向，返回新面名及回读的原点、法向、实测偏置；新面名可作 `plane_name` 传给草图拉伸和孔工具，这两个工具也可用 `face_point_mm` 直接在平的面上起草图（按面枚举找面，与视向无关；面上默认凸台向外、切除和孔向里）。参考面和面上的草图 X/Y 由 SolidWorks 定，位置用 `center_model_mm` 等模型坐标给，工具换算并回读孔轴核对；返回里带草图坐标系 | 是 |
| `solidworks_import_step_into_active` | 把 STEP 导入当前文档，不要求已保存。零件：STEP 实体建成导入特征加进当前零件（`merge_bodies` 可先合并，不相连的保持独立），不保存；装配体：先存成 `output_dir` 下的新零件（不覆盖）再插入为组件（位置、`rot3x3`、`fix_component` 同 add_component，默认零件原点放在 x/y/z_mm）。读 STEP 时关掉导入询问选项并在结束时恢复（原值先写进状态文件，进程被杀时下次调用据此恢复）；临时文档没有路径，先改成一次性的唯一标题再按它关（改不了时才退回：标题唯一且与目标不同名才按标题关，否则如实报没关掉），绝不关到目标；与 `solidworks_replace_imported_body` 共用读 STEP 的选项设置和指标比较；合并反复尝试直到不能再并，结果过包围盒和体积核对，不过就退回不合并；插入前后核对活动文档；返回实体数、体积、包围盒（mm）及与 STEP 本身的对比，不符时撤掉新建的特征 | 是 |
| `solidworks_replace_imported_body` | 原地替换零件里唯一的导入实体（STEP → `CreateFeatureFromBody3`），保留的是零件文件和内部 ID（装配体里组件不丢、不会变成 ID 不匹配）；**引用旧导入实体面/边的配合和尺寸会断（错误码 51），替换后需要重新配合**。先备份（默认零件旁带时间戳子目录），特征树里还有别的建模特征就拒绝且不改动；回读体积、面数、包围盒与 STEP 对比。给 `parent_assembly_path` 时替换前后各读一遍父装配体（含子装配体）所有配合的错误码，返回新断掉的配合清单（名字、类型、错误码），重建并干涉检查（不保存父装配体）；配合断了不算失败、照常保存（顶层 `mates_newly_broken` 给计数；不给父装配体时固定在 `warnings` 里提示配合未检查），`revert_if_mates_break=true` 才恢复零件、不保存（有新断、配合消失或读不到的变多都算）。失败时报停在哪一步、备份在哪、零件是否被改，并用 `ReloadOrReplace` 从磁盘重载恢复、回读特征树和实体数核对后如实报 `reverted`；临时 STEP 文档有路径按路径关，没有路径时先改成一次性的唯一标题再按它关（与零件同名也能关掉）；改不了才退回“标题唯一且与零件不同名才按标题关”，关不掉如实提示 | 是，覆盖保存零件 |
| `solidworks_inspect_hole_features` | 读取 B-Rep 孔段、复合孔、槽端圆弧并验证孔位 | 否 |
| `solidworks_inspect_features` | 只读：特征树（名字、类型、压缩状态、visible（shown/hidden/unknown）、父子，按树的顺序，顶层不进组件）、草图（基准面名或面所属特征 + 法向、线段数、是否完全定义）、文件依赖（名字、路径、缺失标记）；`include` 选读哪些，`document_path` 可指已打开文档（不打开、不激活），`max_features` 超了截断并标明 | 否 |
| `solidworks_list_visible_sketch_ref` | 列出活动文档外露草图与参考几何，默认递归已加载组件，按路径合并实例，报告压缩和未加载项。types 可选 ProfileFeature、3DProfileFeature、RefPlane、RefAxis、RefPoint、CoordSys | 否 |
| `solidworks_set_sketch_ref_visibility` | targets 按 feature_name 和可选 document_path 指定目标，visible 默认隐藏，true 显示。hide_all=true 批量隐藏，可用 types 限定，recursive=false 仅活动文档。逐项回读，检查 failed 和 modified_documents，不自动保存。多文档写入暂不支持服务端文档身份审批 | 是 |
| `solidworks_add_rotary_motor` | 在活动装配体中新建 Motion Study 并添加匀速旋转马达 | 是 |
| `solidworks_inspect_motion_studies` | 读取算例、马达/外力数量和结果新鲜度 | 否 |
| `solidworks_validate_motion_study` | 对时长、类型、马达数量、结果存在性和过期状态执行交付门禁 | 否 |

## 基础装配工具示例

创建圆柱零件：

```json
{
  "shape": "cylinder",
  "radius_mm": 25,
  "depth_mm": 50,
  "output_path": "C:\\temp\\cylinder.SLDPRT",
  "color": "#BFC4C8"
}
```

向活动装配体添加组件并固定：

```json
{
  "path": "C:\\temp\\base.SLDPRT",
  "x_mm": 0,
  "y_mm": 0,
  "z_mm": 0,
  "fix_component": true
}
```

添加保留旋转自由度的同心 Mate：

```json
{
  "component_a_keyword": "stand",
  "component_b_keyword": "impeller",
  "radius_a_min_mm": 4.5,
  "radius_a_max_mm": 5.5,
  "radius_b_min_mm": 11,
  "radius_b_max_mm": 13,
  "lock_rotation": false
}
```

添加轴向距离 Mate：

```json
{
  "component_a_keyword": "stand",
  "component_b_keyword": "impeller",
  "feature_a_name": "Front Plane",
  "feature_b_name": "Front Plane",
  "distance_mm": 42
}
```

## Motion Study 示例

前提：活动文档是装配体，里面有一个静止轴/立柱组件和一个叶轮组件；叶轮的同心 Mate 未锁定旋转，且叶轮组件未固定。

调用参数示例：

```json
{
  "shaft_component_keyword": "stand",
  "rotor_component_keyword": "impeller",
  "shaft_radius_min_mm": 4.5,
  "shaft_radius_max_mm": 5.5,
  "rotor_radius_min_mm": 10.5,
  "rotor_radius_max_mm": 11.5,
  "rpm": 60,
  "study_name": "叶轮_60RPM_循环转动",
  "motor_name": "叶轮旋转马达_60RPM",
  "duration_seconds": 4,
  "calculate": true,
  "play": false
}
```

创建复杂沉孔：

```json
{
  "feature_kind": "counterbore",
  "center_x_mm": 20,
  "center_y_mm": 15,
  "diameter_mm": 6,
  "secondary_diameter_mm": 12,
  "secondary_depth_mm": 4,
  "plane_name": "Front Plane",
  "feature_name": "H1_沉孔"
}
```

当材料位于草图基准面的另一侧、默认方向切向空侧时，传入 `"reverse_direction": true` 显式反向单侧切除；省略该参数保持旧行为。

验证 Motion Study：

```json
{
  "study_name": "叶轮_60RPM_循环转动",
  "expected_study_type": 1,
  "minimum_duration_seconds": 4,
  "minimum_motor_count": 1,
  "require_results": true
}
```

## 设计原则

- 不开放任意 Python/VBA 执行工具，避免 MCP 客户端直接执行不受控脚本。
- CAD Studio 无头/门禁工具使用 `cadstudio_` 前缀，SolidWorks 原生工具使用 `solidworks_` 前缀，避免与其他 MCP server 冲突。
- 所有 COM 操作串行执行（全局锁，工具在线程池里排队等锁），降低 SolidWorks 桌面会话崩溃概率。
- 错误返回包含建议动作，方便 LLM 自行纠错。

## 已知限制

- MCP 已覆盖基础盒体/圆柱、复杂孔槽、添加组件、常用 Mate、固定/浮动、外观、导出、审查、旋转马达、Motion 结果门禁，以及 DFM/Routing/FEA/复杂几何的受控入口。
- 受限封闭直纹 Loft 可生成并重开真实 STEP/BREP；平滑 Loft、扫描、自由曲面、G1/G2 和模具仍只开放结构化计划门禁。
- SolidWorks Motion / Simulation 许可证差异可能影响计算能力；缺少合法加载项或授权时返回 `blocked`，不尝试绕过。

## 原生圆截面路径工具

五个受保护的试验性工具支持原生扫描、STEP 导入、实体审查/排除和保持位置的组件替换。规格、限制和审查要求见 [工具说明](../docs/native-wire-tools.md)。

## 装配干涉检查 API

`solidworks_interference_check` 使用 `IAssemblyDoc.InterferenceDetectionManager`，
通过 `GetInterferences()` 计算并读取 `IInterference.Components` 和体积，最后调用
`Done()`。隐藏实体和已忽略结果参与检查；同一个多实体零件内部的相交不计入。
计算失败、计数读取失败、数组数量不一致或结束检查失败均返回 `blocked`，不会误报零干涉。
抑制组件不参与计算；零结果仍需核对组件解析状态和设计意图。
离线回归覆盖调用顺序、失败处理和 SI 体积换算（26 项通过）。
SOLIDWORKS 2026 SP4.1（34.4.1）、Python 3.10 上已通过 MCP 实测正常返回；
该真机样例为零干涉，非零结果读取仍以离线回归为证据。
