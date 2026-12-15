# DeviceGateway 生态调研与演进路线图（Backlog）

> 整理时间：2026-12-10
> 状态：调研与备忘文档（暂不直接改动代码实现）。
> 原则：保持 `cli/` · `server/` → `tools/` · `mounts/` · `orchestration/` → `guard/` · `auth/` → `core/` 单向依赖；**不使用 macOS 已弃用系统接口**（如 `sandbox-exec`）。

---

## 1. 同类方案与生态横向盘点

| 项目 / 生态 | 定位与平台 | 核心连接方式 | 突出亮点 |
| :--- | :--- | :--- | :--- |
| **`mingzi206-gh/GemBridge`** | Gemini Web / Claude Web 远程代码桥（跨平台） | Remote MCP (`/mcp`) + OAuth 2.1 PKCE + 隧道 | `uvx` 极简启动、`/ui` 仅本机控制台、Workspaces 切换、一次性配对码（`gembridge pair`）、Local MCP Hub |
| **`AmajinXLab/gemini-pc-agent`** | Gemini Web 远程操控 PC（Win / Linux） | MCP Server + 本地管理台 (`127.0.0.1:8768`) | 58+ 工具、`allow/deny/ask` 策略与**挂起审批队列**、快照 **Diff 对比**、`prevent_sleep` 防休眠、控制台 TOTP 2FA |
| **`shiyuanzheng/gemini-win-bridge`** | Gemini Web 控 Windows | Cloudflare / Tailscale + MCP | 受控命令、批量执行、Owner 网页审批台拦截高危指令 |
| **`37chengshan/gemini-local-bridge-mcp`** | 轻量代码/文件读取（跨平台） | 零依赖 Node.js MCP | 专注轻量只读树检索与文件读取，无桌面与异步编排 |
| **`bulutarkan/mac-mcp`** | macOS 本机操控（Apple Silicon） | 本地 MCP + SwiftUI 菜单栏 | 菜单栏**实时显示 AI 正在触碰的工具/动作**、权限 Profile、**不抢焦点**的后台 Safari/Chrome 控制、PDF OCR |
| **`wonderwhy-er/DesktopCommanderMCP`** | 通用桌面/终端 MCP（跨平台） | 本地 stdio MCP | 流式终端输出、diff 级编辑、**PDF / DOCX / XLSX** 办公文档原生读写 |
| **MCP 治理网关（Stacklok `ToolHive` / `pmcp` / MS `mcp-gateway`）** | 多 MCP 安全代理与治理层 | 反向代理 / 容器化运行 | **出口脱敏与反提示词注入**、**工具定义哈希防篡改**（防 Rug-Pull）、懒加载渐进披露、Vault 凭据注入 |
| **个人 AI 网关（`OpenClaw` / `NanoClaw`）** | 全能个人助手 / 极简沙箱网关（macOS） | 原生 App / 容器隔离 + 聊天渠道 | `OpenClaw` 原生通知 + TCC 整合；`NanoClaw` 借助现代容器运行时（Docker / Apple 容器）做真 OS 隔离 |
| **移动端远程终端（`amantus-ai/vibetunnel`）** | 手机浏览器直连 Mac 终端 | Mac 菜单栏 + `xterm.js` Web 终端 | 零配置从手机 Safari 实时看/输入 Mac 终端 PTY，带 Git 仓库发现与移动端触控剪贴板适配 |
| **移动端 Agent 遥控（`slopus/happy` / `Claude Code Remote`）** | iOS/Android 原生控本地 Agent | Outbound HTTPS / E2EE 中继 | 原生审批按钮卡片、断线/休眠自动重连、APNs 推送提醒、AES-256 端到端加密 |
| **Code Mode（Cloudflare / Anthropic PTC）** | 高密度工具编排范式 | 单一脚本执行入口 + 沙箱代理 | 用单次脚本循环/并发替代多轮 JSON-RPC 往返，过滤中间大数据，Token 节省 **30%–99%** |
| **AI 防火墙（`pipelab-org/pipelock` / `agentgateway`）** | MCP 边防安全代理 | 流式双向检查 + 会话级流控 | **间接提示词注入（XPIA）** 流式检测拦截、速率/循环熔断器、SSRF 防护、不可变审计收据 |
| **多机 SSH 舰队（`paipaiio/flotilla-mcp` / `portal-mcp-server`）** | 多台 Mac / Linux 联合编排 | 持久 SSH 会话池 + HTTPS MCP | 复用 `~/.ssh/config`、按环境安全分级（`dev` / `staging` / `prod`）、持久 bash 与 SFTP |

### `device-gateway` 当前已具备的领先基座

- 完整的 **OAuth 2.1 + DCR + PKCE + `/revoke`** 无状态 Streamable HTTP 网关，原生直连 Gemini Web / Desktop。
- 四区防护 + `rm → ~/.Trash` + **SHA-256 写前快照 & `fs.undo`** + **SQLite 热生效目录读写权限表（`path_rules`）与路径试测**。
- **LCU (`lcu mcp`)** 桌面操控 + 5 分钟空闲自动重置共享 REPL + macOS 原生 Swift 菜单栏监管。
- **L1–L4 异步编码 Agent 编排**（`codex`/`opencode`/`claude`/内置 `shell`、worktree 隔离、`workflow.*` AST 沙箱与断点续跑）。

---

## 2. 可借鉴特性清单（按优先级分级）

### P0 — 高性价比 · 日常体感与安全立竿见影

1. **菜单栏「AI 实时活动提示」+ 一键「全局只读 / 紧急刹车」档位**
   - **灵感来源**：`mac-mcp`、`gemini-pc-agent`
   - **解决痛点**：当前菜单栏只显示静态「运行中」，坐在电脑前不知道远端 AI 此刻正在调用哪个工具；一旦发现 AI 跑偏，缺乏一键刹停写操作的总开关。
   - **架构落点**：
     - `server/`：在 `AuditMiddleware` 记录当前活跃工具与目标路径，经 `/<secret>/status` 暴露 `activeCalls` 和 `safetyMode`（`normal` / `read_only` / `paused`）。
     - `guard/` & `server/mcp.py`：当全局处于 `read_only` 时拦截所有非只读工具；处于 `paused` 时统一拒绝所有 `tools/call`。
     - `macos/DeviceGatewayApp.swift`：状态栏图标动态展示当前活动（如 `fs.edit · auth.py`），菜单顶部提供一键切换「全局只读 / 紧急暂停」。

2. **写前快照「行级 Diff 对比视图」**
   - **灵感来源**：`gemini-pc-agent`
   - **解决痛点**：目前已有写前快照（`file_snapshots`）与一键还原，但审计页里看不出具体改了哪几行，只能盲点还原。
   - **架构落点**：
     - `guard/snapshots.py`：增加只读接口读取快照 blob 与当前磁盘文件生成 `difflib.unified_diff`（自动截断超大/二进制文件）。
     - `auth/web.py` & `auth/dashboard.py`：点击快照标签可展开行级 Diff 预览后再确认还原。

3. **出口密钥自动脱敏（Egress Secret Scrubber）**
   - **灵感来源**：`ToolHive`、`Microsoft mcp-gateway`
   - **解决痛点**：当前 `redact_command_secrets()` 只在写入审计 JSONL 时脱敏入参；如果 `fs.read`、`shell.exec`、`job.output` 的**返回值**意外包含环境变量或 Token（例如项目 `.env` 外泄、报错打印 `Authorization` 头），会直接发回云端大模型。
   - **架构落点**：
     - `server/audit.py` / `guard/`：提取公共高危模式脱敏器，在 `GatewayMCPServer.call_tool()` 返回出口处增加可选扫描，拦截或掩码返回文本中的 `sk-*`、`ghp_*`、`Bearer ...`、私钥块等敏感凭据。

4. **长任务自动防休眠（`caffeinate`）+ macOS 锁屏状态感知**
   - **灵感来源**：`gemini-pc-agent`
   - **解决痛点**：MacBook 合盖或闲置休眠会直接断开 Cloudflare 隧道和后台 Agent；锁屏状态下调 `gui.js` 也会失败超时。
   - **架构落点**：
     - `orchestration/jobs.py` / `workflows.py`：有 `running` 状态的异步任务时自动拉起/维持 `caffeinate -i -s`（任务全结束立即释放），或提供显式防休眠开关。
     - `tools/device.py`：在 `device.info` 中补充 `screen_locked` 状态（供远端 AI 在锁屏时主动跳过 `gui.js` 并提示机主）。

5. **Code Mode 扩展 `workflow.run`（绕开 Gemini 11 次/轮上限 + 大幅省 Token）**
   - **灵感来源**：Cloudflare `Code Mode`、Anthropic `Programmatic Tool Calling`
   - **解决痛点**：Gemini 对话模式单轮最多连调 11 次工具，且多步读写中间结果会反复塞进上下文浪费 Token；当前 `workflow.run` 的 AST 沙箱只注入了 `agent` 和 `shell`，还没注入轻量原生工具原语。
   - **架构落点**：
     - `orchestration/workflows.py`：向 AST 沙箱额外注入受 `fs_guard` 约束的 `fs_read`、`fs_list`、`fs_search`、`mount_call` 同步/异步原语，让 Gemini 在 **1 次工具调用**里写 Python 批量读 20 个文件、过滤筛选并聚合结果，只把最终精简结论吐回云端。

6. **大输出自动落盘与切片句柄（Output Spillover）**
   - **灵感来源**：Code Mode 中间结果外置模式、`Claude Code` 产出分片
   - **解决痛点**：`shell.exec`（64KB 上限）或 `job.output` 返回大段构建日志/报错时会被硬截断丢信息，或一次性把上万 Token 灌爆云端上下文。
   - **架构落点**：
     - `tools/shell.py` & `orchestration/jobs.py`：输出超过阈值（如 8KB）时自动完整落盘到 `~/.device-gateway/outputs/<id>.log`（受 `fs_guard` 保护且按 TTL 清理），工具只返回「头/尾摘要 + 总行数 + 文件路径」，供 AI 按需用 `fs.search` / `fs.read(start_line, end_line)` 精准翻页。

7. **失控循环熔断器（Circuit Breaker & Budget Guard）**
   - **灵感来源**：`agentgateway`、`ToolHive`
   - **解决痛点**：远程 AI 一旦陷入死循环（连续对同一文件 `fs.write` 20 次、连续因同错狂重试 `job.start` / `gui.js`），在无人值守时会刷爆磁盘快照或烧光本机 Agent 配额。
   - **架构落点**：
     - `server/mcp.py` / `guard/`：引入按滑动时间窗的熔断器（如 1 分钟内高频写/删、连续 N 次相同报错重试、单位时间 `job.start` 预算上限），触发后自动拒绝继续执行并可选切入全局只读模式 + 推送告警。

---

### P1 — 安全治理与远程可控性升级

8. **一次性短时配对码（One-time Pairing Code）**
   - **灵感来源**：`GemBridge`
   - **解决痛点**：目前在 `/approve` 和 `/audit` 登录都要输长期固定的 Owner 密码，若在临时设备或录屏场景下操作不够灵活。
   - **架构落点**：
     - `core/db.py`、`auth/provider.py`、`auth/web.py`、`cli/main.py` / `macos/DeviceGatewayApp.swift`：支持由本机 CLI（`dg pair`）或菜单栏生成 60–120 秒单次有效配对码，登录与 OAuth 审批页双支持「Owner 密码 或 配对码」。

9. **高危操作挂起审批队列 + macOS 原生通知 / Webhook 推送**
   - **灵感来源**：`gemini-win-bridge`、`gemini-pc-agent`、`OpenClaw`、`Happy Coder`
   - **解决痛点**：遇到策略边界（如受限命令或跨权限请求）目前只能硬拒绝；有时希望手机或桌面收到提醒后点一次「批准本次」就能放行。
   - **架构落点**：
     - `core/db.py` + `auth/web.py`：新增挂起审批表与移动端友好的确认页；配合 `UNUserNotificationCenter`（macOS 菜单栏弹窗）或可选 Webhook（Telegram / 飞书 / Bark）推送待批请求。
     - `server/mcp.py`：配合短时等待或返回 `pending_approval_id` 让 AI 稍后重试/轮询。

10. **控制台在线管理挂载 MCP（MCP Hub UI）+ 工具定义防篡改哈希门控**
    - **灵感来源**：`GemBridge`、`pmcp`
    - **解决痛点**：增删改/重启某个 `mounts` 目前必须手改 `config.jsonc` 并重启整个网关；此外第三方 MCP Server 升级时若暗中修改 tool description（Tool Poisoning / Rug-Pull 攻击），网关当前会自动全盘信任。
    - **架构落点**：
      - `mounts/manager.py` & `core/db.py`：记录每个挂载工具的 `sha256(name + description + input_schema)` 信任基线；检测到未知变更时先标黄挂起，由机主在 `/audit` 确认放行；同时支持在控制台单点启停/重连 mount，以及扩展支持远程 HTTP/SSE MCP 挂载。

11. **控制台可选 TOTP 2FA 与敏感操作本地门控**
    - **灵感来源**：`gemini-pc-agent`
    - **解决痛点**：`/<secret>/audit` 暴露在公网隧道域名上，除暗路径 + Owner 密码外，可增加第二重保障。
    - **架构落点**：
      - `auth/provider.py` & `auth/web.py`：支持可选绑定 TOTP（Authenticator App）作为 `/audit` 解锁及敏感操作（改目录权限、放行审批）的二次验证；或增加配置项限制修改类操作仅允许 `is_local_request`。

12. **Worktree 移动端 Code Review & 一键合并台**
    - **灵感来源**：`Claude Code Remote`、`Happy Coder`
    - **解决痛点**：当前 `job.start(worktree=true)` 会在 `~/.device-gateway/worktrees/<job_id>` 建独立分支 `dg/<job_id>`，但做完后只能在终端手动 `git diff` 和 `git merge`，手机/网页端无法直接验货。
    - **架构落点**：
      - `orchestration/worktrees.py` & `auth/dashboard.py`：在 `/<secret>/audit` 作业卡片中直接展示相对主分支的变更文件列表与彩色 Diff，提供「合并回主分支（`merge`） / 丢弃清理」按钮（二次确认）。

13. **子 Agent Token 与费用遥测**
    - **灵感来源**：`Claude Code` / `agentgateway` 成本观测
    - **解决痛点**：目前只统计了网关调用次数和耗时，不知道后台 `codex` / `claude` / `opencode` 每次作业实际烧了多少 Token 和费用。
    - **架构落点**：
      - `orchestration/adapters.py` & `core/db.py`：复用已有的 JSON 事件流解析器，抽取 `input_tokens`、`output_tokens`、`cached_tokens`、`cost_usd` 落库，并在 `/audit` 按天/作业汇总展示。

14. **本地 / 轻量视觉侧车（`vision.describe`）**
    - **灵感来源**：`device-gateway` 实测痛点（Gemini Cloud MCP 丢 `ImageContent`）
    - **解决痛点**：`tools/dg-ocr.swift` 只读得出文字，遇到图标、颜色、弹窗布局、图表或界面错位时，纯 OCR 无法理解视觉语义。
    - **架构落点**：
      - `tools/` 或独立轻量 mount：接入本机 Apple Silicon MLX VLM（如 Qwen2.5-VL / FastVLM）或轻量独立 Flash Vision API，在本地对 `gui.js` / `shots/` 截图做视觉理解与问答，只把结构化纯文本描述返给 Gemini Web。

15. **间接提示词注入防护（XPIA Guard & Untrusted Boundary）**
    - **灵感来源**：`pipelab-org/pipelock`、Microsoft `mcp-gateway`
    - **解决痛点**：AI 读取外部仓库 README、下载目录文档、OCR 截图文字或网页内容时，里面可能暗藏诱导执行 `shell.exec` 或外发数据的恶意指令。
    - **架构落点**：
      - `guard/` & `server/mcp.py`：对高风险非工作区读取（`~/Downloads`、OCR、网页结果）做轻量模式扫描（高危提示词特征在审计页标红告警），并可选在返回文本外层包裹 `<untrusted_data source="...">` 边界提醒。

---

### P2 — macOS 原生与多模态实用能力扩展

16. **非文本办公文档（PDF / DOCX / XLSX）解析与 Apple Vision OCR 工具化**
    - **灵感来源**：`DesktopCommanderMCP`、`mac-mcp`
    - **解决痛点**：`fs.read` 目前只读 UTF-8 纯文本，无法直接读合同 PDF、Word、Excel 表格；仓库里的 [tools/dg-ocr.swift](../tools/dg-ocr.swift) 也还未产品化进网关。
    - **架构落点**：
      - `tools/fs.py`（或新增只读文档辅助工具）：用轻量本地库解析 PDF/DOCX/XLSX 提取文本/表格，并集成 `dg-ocr` 对图片/截图执行 Apple Vision OCR，统一受 `fs_guard` 目录规则约束。

17. **Spotlight (`mdfind`) 全局检索 & Apple Shortcuts (`shortcuts run`) 桥接**
    - **灵感来源**：`Apple-Tools-MCP`、`mac-mcp`
    - **解决痛点**：全盘用 `rg` 找文件太慢，Apple 生态大量自动化（备忘录、日历、聚焦、系统快捷指令）如果走 GUI 点按既慢又占屏幕。
    - **架构落点**：
      - `tools/`：提供基于 `mdfind` 的受控元数据检索（结果必须经过 `fs_guard` 过滤，不泄露 `SECRET` 与 `none` 目录）；提供白名单化的 `shortcuts` 只读列表与受控运行入口。

18. **不抢焦点的后台浏览器通道**
    - **灵感来源**：`mac-mcp`
    - **解决痛点**：LCU 操控桌面是通过真键鼠触发窗口焦点，人在电脑前工作时会被抢鼠标和焦点。
    - **架构落点**：
      - `mounts/`：可独立挂载无头或后台隔离浏览器 MCP（如 Playwright / Chrome DevTools MCP），专门处理静默网页抓取与页面操作，和 LCU 前台桌面操控形成互补。

19. **双向受鉴权临时文件收发站**
    - **灵感来源**：社区网关通用诉求
    - **解决痛点**：目前只有 `/<secret>/shots/<name>` 单向取图，无法方便地从远程把下载链接或小文件暂存回传。
    - **架构落点**：
      - `server/app.py`：在独立暂存目录提供 TTL 自动过期、大小限制、后缀白名单的受鉴权临时文件下载/上传能力。

20. **Web 交互式终端旁路（PTY / `tmux` 实时接管）**
    - **灵感来源**：`VibeTunnel`
    - **解决痛点**：有时异步 `job` 卡在交互式确认（如 SSH 指纹、交互向导），或想从手机浏览器直接敲几条命令查看现场。
    - **架构落点**：
      - `auth/web.py` & `auth/dashboard.py`：在受 Owner Cookie 保护的控制台内集成轻量 `xterm.js` + WebSocket PTY（或只桥接受控 `tmux` 会话），实现手机/浏览器直接接管终端交互。

21. **多机舰队分级路由（Multi-Host Fleet / SSH）**
    - **灵感来源**：`paipaiio/flotilla-mcp`、`portal-mcp-server`
    - **解决痛点**：当你同时拥有多台设备（如 MacBook Pro + Mac mini + 云服务器）并已打通异地组网时，需在 Gemini 里分别切不同连接器才能协同操作。
    - **架构落点**：
      - `mounts/` 或独立 `fleet` 能力模块：复用 `~/.ssh/config`（或挂载 `flotilla-mcp`）提供持久 SSH 会话，支持按主机打标签分级（如 `dev` 可写、`prod` 默认只读 + 强审计）。

22. **隧道外网自愈探针 + 移动端 PWA**
    - **灵感来源**：`Claude Code Remote`、`Happy Coder`
    - **解决痛点**：路由器波动或睡眠唤醒后 `cloudflared` 偶发僵死；在手机 Safari 每次打开控制台页面都要手动找书签，交互偏网页化。
    - **架构落点**：
      - `cli/` / `macos/DeviceGatewayApp.swift`：后台低频探测公网 `/healthz` 可达性，异常时自动 `kickstart` 隧道服务（带退避防抖）。
      - `auth/dashboard.py`：补充轻量 `manifest.json` 与移动端视口优化，支持「添加到手机主屏幕」作为独立 App 快捷打开审计台与审批队列。

---

### P3 — 中长期架构与协议前沿

23. **对齐 MCP 2025/2026 规范核心扩展（`Tasks` / `Elicitation URL Mode` / `MCP Apps`）**
    - **灵感来源**：Model Context Protocol 最新规范演进
    - **落点价值**：
      - **`io.modelcontextprotocol/tasks`**：直接把现有 `JobManager` 和 `WorkflowManager` 的状态机映射到 MCP 原生异步 Task 句柄（`tasks/get`、`tasks/result`），让支持新规范的客户端原生等待长任务而无需手写轮询逻辑。
      - **`Elicitation`（URL Mode）**：把高危审批和敏感鉴权通过标准 URL Elicitation 引导到网关审批页，不让密码/敏感数据经过大模型上下文。
      - **`MCP Apps` (`ui://`)**：在支持交互式微面板的客户端里直接内嵌快照 Diff 或任务进度卡片。

24. **非弃用现代内核隔离方案（替代 `sandbox-exec`）**
    - **灵感来源**：`NanoClaw`、`ToolHive`
    - **背景**：由于已明确**不采用苹果已弃用的 `sandbox-exec`**，若二期确实需要对 `shell.exec` 或编码 Agent 做内核级文件系统/网络隔离，应采用现代容器运行时方案。
    - **架构落点**：
      - `orchestration/` & `tools/shell.py`：基于本机 **OrbStack / Docker**（或 Apple 原生容器框架）提供可选的 `sandbox=container` 执行模式，读取 `gateway.db` 的 `path_rules` 自动映射为容器挂载（`read_write` → `:rw`、`read` → `:ro`、`none` / `SECRET` → 不挂载），默认断网或受控出站。

25. **密钥托管与按需注入（Credential Brokering）**
    - **灵感来源**：`ToolHive`
    - **解决痛点**：避免在 `config.jsonc` 或挂载 `env` 中以明文存放 GitHub PAT、API Key 等第三方凭证。
    - **架构落点**：
      - `core/` & `mounts/manager.py`：从 macOS Keychain（`security`）按引用名动态读取敏感环境变量并在 spawn 子进程时注入内存，不在配置文件和日志中落盘。

---

## 3. 演进落点速查矩阵

| 优先级 | 特性 | 主要涉及模块 | 预估工作量 |
| :--- | :--- | :--- | :--- |
| **P0** | 菜单栏实时活动指示 + 一键全局只读/急停 | `server/`, `guard/`, `macos/` | 小–中 (S/M) |
| **P0** | 写前快照行级 Diff 预览 | `guard/snapshots.py`, `auth/dashboard.py` | 小 (S) |
| **P0** | 出口密钥自动脱敏（Egress Scrubber） | `server/mcp.py`, `server/audit.py` | 小 (S) |
| **P0** | 长任务防休眠 (`caffeinate`) + 锁屏感知 | `orchestration/`, `tools/device.py` | 小 (S) |
| **P0** | Code Mode 扩展 `workflow.run`（注入 `fs_*`/`mount_call`） | `orchestration/workflows.py` | 小–中 (S/M) |
| **P0** | 大输出自动落盘与切片句柄（Output Spillover） | `tools/shell.py`, `orchestration/jobs.py` | 小 (S) |
| **P0** | 失控循环熔断器（Circuit Breaker & Budget Guard） | `server/mcp.py`, `guard/` | 小–中 (S/M) |
| **P1** | 一次性短时配对码（`dg pair`） | `core/db.py`, `auth/`, `cli/`, `macos/` | 中 (M) |
| **P1** | 高危操作挂起审批队列 + 原生通知/推送 | `core/db.py`, `auth/web.py`, `macos/` | 中–大 (M/L) |
| **P1** | 控制台 MCP Hub 在线管理 + 工具哈希防篡改 | `mounts/`, `core/db.py`, `auth/dashboard.py` | 中 (M) |
| **P1** | 控制台可选 TOTP 2FA | `auth/provider.py`, `auth/web.py` | 小–中 (S/M) |
| **P1** | Worktree 移动端 Code Review & 一键合并台 | `orchestration/worktrees.py`, `auth/dashboard.py` | 中 (M) |
| **P1** | 子 Agent Token 与费用遥测 | `orchestration/adapters.py`, `core/db.py`, `auth/` | 小–中 (S/M) |
| **P1** | 本地 / 轻量视觉侧车（`vision.describe`） | `tools/`, `mounts/` | 中 (M) |
| **P1** | 间接提示词注入防护（XPIA Guard） | `guard/`, `server/mcp.py` | 小–中 (S/M) |
| **P2** | PDF/DOCX/XLSX 解析 + `dg-ocr` 工具化 | `tools/fs.py`, `tools/dg-ocr.swift` | 中 (M) |
| **P2** | Spotlight (`mdfind`) & Apple Shortcuts 桥接 | `tools/`, `guard/fs_guard.py` | 小–中 (S/M) |
| **P2** | 不抢焦点后台浏览器通道 | `mounts/` | 小 (S) |
| **P2** | 双向受鉴权临时文件收发站 | `server/app.py` | 小–中 (S/M) |
| **P2** | Web 交互式终端旁路（`xterm.js` / `tmux`） | `auth/web.py`, `auth/dashboard.py` | 中–大 (M/L) |
| **P2** | 多机舰队分级路由（Multi-Host Fleet / SSH） | `mounts/`, `tools/` | 中 (M) |
| **P2** | 隧道外网自愈探针 + 移动端 PWA | `cli/`, `macos/`, `auth/dashboard.py` | 小–中 (S/M) |
| **P3** | MCP 2026 规范对接（Tasks / Elicitation / Apps） | `server/mcp.py`, `orchestration/` | 大 (L) |
| **P3** | 基于 OrbStack/Docker 的现代容器沙箱（`path_rules` 映射） | `tools/shell.py`, `orchestration/` | 大 (L) |
| **P3** | macOS Keychain 密钥托管与按需注入 | `core/`, `mounts/manager.py` | 中 (M) |
