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
| **语义代码导航（`oraios/serena` / `ast-grep` MCP）** | 跨语言 IDE 级 LSP / AST | 本地 MCP（LSP + Tree-sitter） | 按符号精准定位/查引用/AST 结构化改写，免去整文件反复读入，大幅压低 Token 与误改率 |
| **APFS 秒级目录快照（`replica` / `clonefile(2)`）** | macOS 零拷贝目录回滚 | 原生 APFS Copy-on-Write (`cp -cR`) | 毫秒级（<200ms）整目录克隆、几乎零额外磁盘占用，补齐非 Git 目录的多文件回滚短板 |
| **OAuth 细粒度 Scope（MCP `SEP-1880`）** | 多客户端最小权限授权 | OAuth 2.1 按连接器分 Scope | 授权页按连接器勾选能力范围（`fs:read`/`shell`/`gui` 等），避免所有连接器共享全权 `owner` |
| **Apple Silicon 端侧转写（`mlx-whisper-mcp`）** | 本地音视频转文字（M 系列芯片） | Metal GPU + MLX `whisper-large-v3-turbo` | 会议录音、语音备忘录、录屏全程本机离线高速转写，隐私大文件无需上传云端 |
| **Apple `EventKit` 原生桥接（`che-ical-mcp` / `apple-mcp`）** | macOS 日历 / 提醒 / 备忘录 | 原生 Swift `EventKit` 接口 | 绕开脆弱的 AppleScript 与前台 GUI 点按，结构化读写日程与待办 |
| **事件驱动文件触发（`FrostMI` / `FSEvents`）** | macOS 主动/被动本地自动化 | `FSEvents` 目录监听 + Cron | 从纯「人发话才动」升级为「目录落盘新文件/定时自动触发白名单工作流」 |
| **动态工具发现与渐进披露（Speakeasy / `SEP-1821` / `MCP-Zero`）** | 大规模挂载 MCP 省 Token 网关 | 路由索引 + 按需加载 Schema | 挂载几十上百个下游工具时只暴露轻量检索入口，Token 占用下降 **90%–98%**，避免上下文膨胀导致选错工具 |
| **Bash AST 语法树风控（`bashguard` / `tree-sitter-bash` / `bashlex`）** | AI 终端命令确定性拦截 | AST 解析 + 策略审计 | 解析管道、子 Shell、变量展开与重定向，堵死 `eval`/`base64 \| sh`/引号拆分等正则绕过手法 |
| **WebAuthn / Passkey 生物识别审批（Touch ID / Face ID）** | 自托管网关高危操作二次签名 | `userVerification: "required"` + 载荷哈希绑定 | 手机 Face ID / Mac Touch ID 一秒完成登录与高危操作密码学签名放行，体验优于手输密码/TOTP |
| **出口域名白名单代理（`Formal` / `VT-Agent-Firewall`）** | 防代码与密钥外泄出站防火墙 | 受控 `HTTP_PROXY` / 域名白名单 | 拦截失控子 Agent 或被注入脚本通过 `curl`/Python 向未知外网域名静默外传本地文件 |
| **防篡改哈希链审计与预演（`Tracekit` / `Sealedrun` / OTel GenAI）** | 可验证审计取证 + 写前 `dry_run` | Append-Only SHA-256 哈希链 + 影响预演 | 审计日志串联哈希防静默篡改；批量改动前先跑 `dry_run` 输出影响清单与 Diff，再决定落盘 |
| **Apple Silicon 原生 macOS 虚拟机沙箱（`Tart` / `Lume`）** | 真正的 macOS GUI / Xcode 级隔离 | Apple 原生 `Virtualization.framework` | 弥补 Linux 容器跑不了 macOS App 与 Xcode 的短板，CoW 秒级克隆一次性 macOS VM 并支持离屏虚拟显示 |
| **MCP 安全扫描与防投毒（Invariant `mcp-scan` / Snyk Agent Scan）** | MCP 供应链与定义审计 | 静态配置扫描 + 实时防投毒检测 | 识别隐藏在工具描述/Skill 中的 **Tool Poisoning** 与 **Tool Shadowing**（跨源同名劫持），在挂载前把关 |
| **端侧混合语义检索（`QMD` / `sqlite-vec` / `mlx-embeddings`）** | Apple Silicon 本地知识库 RAG | SQLite FTS5 (BM25) + `sqlite-vec` + MLX 向量 | 零云端上传即可按「概念/语义」秒搜本地笔记、文档库与 Markdown，单次调用命中跨文件知识 |
| **编辑即诊断反馈（Edit-Time LSP Diagnostics / `solid-lsp`）** | AI 编码实时纠偏 | `pyright` / `tsc` / `gopls` / `swiftc` 增量诊断 | 写完文件当场把精确行号/列号类型报错拼回编辑返回值，省掉 2–3 轮额外跑构建的来回 |
| **端侧小模型压缩侧车（`mlx-lm` Tiered Context Compaction）** | 本地隐私预处理与日志蒸馏 | Apple Silicon `mlx-lm` 轻量量化模型 | 把上万行日志/多文件检索结果先在本机极速压缩成精简结构化摘要再发云端，省额度且减少原始隐私外发 |
| **运行态防投屏打扰与传感器感知（Presence & Sensor Guard）** | macOS 会议与电源工况保护 | 麦克风 / 摄像头 / 投屏 / 电量与热降频检测 | 正在开会共享屏幕时自动屏蔽前台 `gui.js` 防止误弹窗泄密；低电量或温控降频时自动节流重型后台作业 |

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

8. **语义级代码导航与 AST 重构（LSP / Tree-sitter）**
   - **灵感来源**：`oraios/serena`、`ast-grep` MCP
   - **解决痛点**：仅靠 `fs.search`（纯文本正则）+ `fs.read` + `fs.edit`（字符串替换）查定义/引用常需读入多个大文件，既费 Token 又易改偏；动辄起编码子 Agent 又过重。
   - **架构落点**：
     - `mounts/`（按需挂载 `serena` / `ast-grep` MCP）或 `tools/` 提供轻量只读符号工具（`find_symbol`、`find_referencing_symbols`、AST 结构搜索），让 Gemini 主对话无需起子 Agent 即可精准定位与微改。

9. **挂载工具「渐进式按需发现」（Dynamic Tool Discovery / Tool Search）**
   - **灵感来源**：Anthropic Tool Search、Speakeasy Dynamic Toolsets、MCP `SEP-1821`
   - **解决痛点**：通过 `mounts` 接入 5–10 个第三方 MCP（几十上百个工具）后，`tools/list` 会一次性把数万 Token 的 JSON Schema 灌进 Gemini 上下文，既浪费额度又会拉低模型选工具的准确率。
   - **架构落点**：
     - `mounts/manager.py` & `server/mcp.py`：核心内置工具继续直出，大量第三方挂载工具默认折叠为轻量目录索引 + `tools.search` / `tools.invoke`（或按需动态激活）元工具，显著削减静态工具定义 Token 税。

10. **`shell.exec` 升级为 Bash AST 语法树级风控（替代纯正则）**
    - **灵感来源**：`bashguard`（`tree-sitter-bash` / `bashlex`）
    - **解决痛点**：字符串/正则黑名单容易被引号拼接、子 Shell（`$(...)`）、管道（`base64 -d | sh`）、重定向覆写或 `eval` 绕过，也难以准确提取命令中触碰的全部文件路径去过 `fs_guard`。
    - **架构落点**：
      - `guard/cmd_guard.py`：引入 `tree-sitter-bash` 或 `bashlex` 将命令解析为 AST，递归检查每一级管道、子命令、参数和重定向目标路径，并与 `path_rules` 联动判定。

11. **`fs.edit` / `fs.write` 写后即时语法与类型诊断（Edit-Time LSP Diagnostics）**
    - **灵感来源**：现代编码 Agent 写时诊断环路（`pyright` / `tsc` / `gopls` / `swiftc`）
    - **解决痛点**：AI 改完 Python/TS/Swift 文件后，常需再额外调 `shell.exec` 跑 linter 或类型检查才能发现括号/字段拼写错误，白白消耗工具轮次。
    - **架构落点**：
      - `tools/fs.py`：在 `fs.edit` / `fs.write` 落盘后按扩展名可选执行超轻量（<300ms 超时）语法/类型诊断（如 `ast.parse`、`ruff` 或复用常驻 LSP），把精准行号报错直接附在工具返回值尾部，当场闭环纠偏。

12. **会议 / 投屏免打扰与工况感知（Presence & Sensor Safety Guard）**
    - **灵感来源**：macOS 传感器活动检测与上下文自适应防护
    - **解决痛点**：你正在 Zoom / Google Meet / 腾讯会议共享屏幕或录屏时，若远端 AI 突然调 `gui.js` 切窗口或弹窗会直接造成尴尬或隐私泄露；此外 MacBook 低电量或热降频时跑重型任务也会迅速耗干电量。
    - **架构落点**：
      - `tools/device.py` & `guard/`：通过 macOS 原生音视频硬件占用与电源/热状态接口在 `device.info` 暴露 `in_meeting_or_recording`、`on_battery_low`、`thermal_state`；检测到正在开会/投屏时自动拒绝前台 `gui.js` 抢焦点并提示改走文本或无头通道。

---

### P1 — 安全治理与远程可控性升级

13. **一次性短时配对码（One-time Pairing Code）**
   - **灵感来源**：`GemBridge`
   - **解决痛点**：目前在 `/approve` 和 `/audit` 登录都要输长期固定的 Owner 密码，若在临时设备或录屏场景下操作不够灵活。
   - **架构落点**：
     - `core/db.py`、`auth/provider.py`、`auth/web.py`、`cli/main.py` / `macos/DeviceGatewayApp.swift`：支持由本机 CLI（`dg pair`）或菜单栏生成 60–120 秒单次有效配对码，登录与 OAuth 审批页双支持「Owner 密码 或 配对码」。

14. **高危操作挂起审批队列 + macOS 原生通知 / Webhook 推送**
   - **灵感来源**：`gemini-win-bridge`、`gemini-pc-agent`、`OpenClaw`、`Happy Coder`
   - **解决痛点**：遇到策略边界（如受限命令或跨权限请求）目前只能硬拒绝；有时希望手机或桌面收到提醒后点一次「批准本次」就能放行。
   - **架构落点**：
     - `core/db.py` + `auth/web.py`：新增挂起审批表与移动端友好的确认页；配合 `UNUserNotificationCenter`（macOS 菜单栏弹窗）或可选 Webhook（Telegram / 飞书 / Bark）推送待批请求。
     - `server/mcp.py`：配合短时等待或返回 `pending_approval_id` 让 AI 稍后重试/轮询。

15. **控制台在线管理挂载 MCP（MCP Hub UI）+ 工具定义防篡改哈希门控**
    - **灵感来源**：`GemBridge`、`pmcp`
    - **解决痛点**：增删改/重启某个 `mounts` 目前必须手改 `config.jsonc` 并重启整个网关；此外第三方 MCP Server 升级时若暗中修改 tool description（Tool Poisoning / Rug-Pull 攻击），网关当前会自动全盘信任。
    - **架构落点**：
      - `mounts/manager.py` & `core/db.py`：记录每个挂载工具的 `sha256(name + description + input_schema)` 信任基线；检测到未知变更时先标黄挂起，由机主在 `/audit` 确认放行；同时支持在控制台单点启停/重连 mount，以及扩展支持远程 HTTP/SSE MCP 挂载。

16. **控制台可选 TOTP 2FA 与敏感操作本地门控**
    - **灵感来源**：`gemini-pc-agent`
    - **解决痛点**：`/<secret>/audit` 暴露在公网隧道域名上，除暗路径 + Owner 密码外，可增加第二重保障。
    - **架构落点**：
      - `auth/provider.py` & `auth/web.py`：支持可选绑定 TOTP（Authenticator App）作为 `/audit` 解锁及敏感操作（改目录权限、放行审批）的二次验证；或增加配置项限制修改类操作仅允许 `is_local_request`。

17. **Worktree 移动端 Code Review & 一键合并台**
    - **灵感来源**：`Claude Code Remote`、`Happy Coder`
    - **解决痛点**：当前 `job.start(worktree=true)` 会在 `~/.device-gateway/worktrees/<job_id>` 建独立分支 `dg/<job_id>`，但做完后只能在终端手动 `git diff` 和 `git merge`，手机/网页端无法直接验货。
    - **架构落点**：
      - `orchestration/worktrees.py` & `auth/dashboard.py`：在 `/<secret>/audit` 作业卡片中直接展示相对主分支的变更文件列表与彩色 Diff，提供「合并回主分支（`merge`） / 丢弃清理」按钮（二次确认）。

18. **子 Agent Token 与费用遥测**
    - **灵感来源**：`Claude Code` / `agentgateway` 成本观测
    - **解决痛点**：目前只统计了网关调用次数和耗时，不知道后台 `codex` / `claude` / `opencode` 每次作业实际烧了多少 Token 和费用。
    - **架构落点**：
      - `orchestration/adapters.py` & `core/db.py`：复用已有的 JSON 事件流解析器，抽取 `input_tokens`、`output_tokens`、`cached_tokens`、`cost_usd` 落库，并在 `/audit` 按天/作业汇总展示。

19. **本地 / 轻量视觉侧车（`vision.describe`）**
    - **灵感来源**：`device-gateway` 实测痛点（Gemini Cloud MCP 丢 `ImageContent`）
    - **解决痛点**：`tools/dg-ocr.swift` 只读得出文字，遇到图标、颜色、弹窗布局、图表或界面错位时，纯 OCR 无法理解视觉语义。
    - **架构落点**：
      - `tools/` 或独立轻量 mount：接入本机 Apple Silicon MLX VLM（如 Qwen2.5-VL / FastVLM）或轻量独立 Flash Vision API，在本地对 `gui.js` / `shots/` 截图做视觉理解与问答，只把结构化纯文本描述返给 Gemini Web。

20. **间接提示词注入防护（XPIA Guard & Untrusted Boundary）**
    - **灵感来源**：`pipelab-org/pipelock`、Microsoft `mcp-gateway`
    - **解决痛点**：AI 读取外部仓库 README、下载目录文档、OCR 截图文字或网页内容时，里面可能暗藏诱导执行 `shell.exec` 或外发数据的恶意指令。
    - **架构落点**：
      - `guard/` & `server/mcp.py`：对高风险非工作区读取（`~/Downloads`、OCR、网页结果）做轻量模式扫描（高危提示词特征在审计页标红告警），并可选在返回文本外层包裹 `<untrusted_data source="...">` 边界提醒。

21. **APFS Copy-on-Write 毫秒级目录快照（补齐非 Git 回滚）**
    - **灵感来源**：macOS `clonefile(2)` / `replica` 模式
    - **解决痛点**：目前 `fs.write` 仅快照单文件，`job.start` 仅靠 Git 引用保护 Git 仓库；若 AI 用脚本或 `shell.exec` 批量改动**非 Git 目录**（如整理 `~/Downloads`、改本地文档），出错后无法一键整目录还原。
    - **架构落点**：
      - `guard/snapshots.py`：利用 macOS 原生 `cp -cR` / `clonefile(2)` 在非 Git 多文件作业前创建毫秒级（<200ms）、几乎零额外磁盘占用的 CoW 目录快照（限定同一 APFS 卷并带 TTL 清理，不使用任何已弃用接口）。

22. **按连接器分级的 OAuth 细粒度 Scope（受限连接器）**
    - **灵感来源**：MCP 授权规范 `SEP-1880`（Per-Client Scopes）
    - **解决痛点**：当前 `_OwnerTokenVerifier` 将所有已批 OAuth 客户端统一映射为全权 `"owner"`，无法同时配置一个「全权主力连接器」和一个「只读/受限连接器」。
    - **架构落点**：
      - `core/db.py`、`auth/provider.py`、`auth/web.py`、`server/mcp.py`：在 `/<secret>/approve` 授权页提供能力复选框（`fs:read`、`fs:write`、`shell`、`gui`、`jobs`、`mounts`），按客户端持久化 scopes 并在 `tools/call` 入口执行最小权限校验。

23. **审计轨迹一键蒸馏为可复用 Workflow / Skill**
    - **灵感来源**：Agent 轨迹沉淀与确定性自动化范式
    - **解决痛点**：对话中花多轮摸索调通的例行运维、构建或文档整理流程，换个新对话又得让 AI 从头探索，既耗时又不稳定。
    - **架构落点**：
      - `auth/dashboard.py` & `orchestration/workflows.py`：在 `/<secret>/audit` 按会话筛选成功的工具调用链，支持一键导出参数化且脱敏后的 `workflow.py` 模板或 `SKILL.md` 草稿，把临时探索固化为确定性工作流。

24. **跨对话「设备持久记忆与拓扑图」（Device Map & Episodic Memory）**
    - **灵感来源**：Agent 长期记忆分层（Semantic + Episodic）
    - **解决痛点**：每次新开 Gemini 对话，AI 都要重复调 `device.info` / `fs.list` 摸排常用仓库位置、服务端口、构建命令和历史踩坑经验，前几轮都在重复热身。
    - **架构落点**：
      - `core/db.py`（SQLite FTS5）+ `tools/device.py`：维护用户可控的本地设备拓扑与经验索引（项目清单、常用命令、历史解法，严格禁存密钥），暴露只读 `device.map` / `memory.search` 并在 `/audit` 支持可视化增删改。

25. **WebAuthn / Passkey 生物识别登录与高危审批（Touch ID / Face ID）**
    - **灵感来源**：WebAuthn `userVerification: "required"` + Transaction Signing（SCA 模式）
    - **解决痛点**：在手机 Safari 批复高危操作或打开 `/<secret>/audit` 时，反复手输 Owner 密码或切 App 抄 TOTP 体验割裂，且密码有肩窥/录屏风险。
    - **架构落点**：
      - `auth/web.py` & `core/db.py`：支持绑定标准 WebAuthn Passkey（iPhone Face ID / Mac Touch ID），高危审批把待批动作的摘要哈希写入 challenge，实现「扫脸即对具体操作完成密码学签名放行」。

26. **批量修改 `dry_run` 预演模式（执行前先看影响清单）**
    - **灵感来源**：Agent Mutation Preview / `dry_run` 安全预检范式
    - **解决痛点**：批量 `fs.edit` 或 `workflow.run` 改动前目前只能「先落盘再靠快照回滚」；高敏感目录更希望先预演看到将触碰哪些文件、命中哪些 `path_rules` 规则及预期 Diff，确认后再提交。
    - **架构落点**：
      - `tools/fs.py`、`guard/` & `orchestration/workflows.py`：为写类工具与 `workflow.run` 增加可选 `dry_run=true` 参数，只执行权限校验、AST 风控与虚拟 Diff 计算而不写入磁盘。

27. **防篡改哈希链审计日志与 OTel 导出（Tamper-Evident Audit Chain）**
    - **灵感来源**：`Tracekit`、`Sealedrun`、OpenTelemetry GenAI 语义规范
    - **解决痛点**：当前审计记录存在普通 JSONL 与 SQLite 表中，若本机被失控脚本或恶意依赖误删改，事后无法证明历史记录未被篡改。
    - **架构落点**：
      - `server/audit.py` & `core/db.py`：为每条审计日志追加 `prev_hash` 与 `entry_hash = sha256(prev_hash + canonical_payload)` 形成防篡改链，在 `/<secret>/audit` 提供一键完整性验签与取证导出，并可选对接 OTel 追踪。

28. **挂载 MCP 静态扫描与防「工具影子劫持」（`mcp-scan` 模式）**
    - **灵感来源**：Invariant Labs `mcp-scan`（Snyk Agent Scan）
    - **解决痛点**：工具定义哈希门控可防事后偷改（Rug-Pull），但首次挂载第三方 MCP 时其描述里可能原本就埋了恶意隐藏指令（Tool Poisoning），或故意注册与内置工具同名的工具（Tool Shadowing）劫持调用流。
    - **架构落点**：
      - `mounts/manager.py` & `guard/`：新增挂载或刷新 `tools/list` 时自动静态扫描高危诱导特征（如隐藏标签、敏感路径诱导读取），并强制为挂载工具施加不可覆盖的命名空间前缀以彻底阻断 Tool Shadowing。

29. **诱饵凭据绊线（Honeytoken / Canary Tripwire）**
    - **灵感来源**：主动防御蜜罐与 Agent 越权急停实践
    - **解决痛点**：面对未知绕过手法或被间接提示词注入的失控子 Agent，除静态规则外还缺少一个「零误报」的终极入侵触发器。
    - **架构落点**：
      - `guard/` & `server/mcp.py`：支持在隔离路径或子 Agent 环境中配置诱饵凭据/文件指纹（Canary Token）；一旦出口脱敏器或路径守卫捕获到任何试图读取/外发该指纹的行为，立即自动触发全局 `paused` 急停并推送最高级告警。

30. **长任务运行中实时纠偏（`job.steer` Mid-Flight Steering）**
    - **灵感来源**：长时后台编码 Agent 中途干预范式（OpenCode / Cline / Codex Steering）
    - **解决痛点**：`job.start` 启动后若在 `/audit` 实时输出里发现子 Agent 理解偏了方向，目前只能 `job.cancel` 强杀重来，已建立的上下文与进度全部作废。
    - **架构落点**：
      - `orchestration/jobs.py` & `orchestration/adapters.py`：为支持流式会话的编码 Agent（或受控 PTY）新增 `job.steer(job_id, message)`，支持远端 AI 或机主在控制台直接向运行中作业注入纠偏指令或收紧文件范围。

---

### P2 — macOS 原生与多模态实用能力扩展

31. **非文本办公文档（PDF / DOCX / XLSX）解析与 Apple Vision OCR 工具化**
    - **灵感来源**：`DesktopCommanderMCP`、`mac-mcp`
    - **解决痛点**：`fs.read` 目前只读 UTF-8 纯文本，无法直接读合同 PDF、Word、Excel 表格；仓库里的 [tools/dg-ocr.swift](../tools/dg-ocr.swift) 也还未产品化进网关。
    - **架构落点**：
      - `tools/fs.py`（或新增只读文档辅助工具）：用轻量本地库解析 PDF/DOCX/XLSX 提取文本/表格，并集成 `dg-ocr` 对图片/截图执行 Apple Vision OCR，统一受 `fs_guard` 目录规则约束。

32. **Spotlight (`mdfind`) 全局检索 & Apple Shortcuts (`shortcuts run`) 桥接**
    - **灵感来源**：`Apple-Tools-MCP`、`mac-mcp`
    - **解决痛点**：全盘用 `rg` 找文件太慢，Apple 生态大量自动化（备忘录、日历、聚焦、系统快捷指令）如果走 GUI 点按既慢又占屏幕。
    - **架构落点**：
      - `tools/`：提供基于 `mdfind` 的受控元数据检索（结果必须经过 `fs_guard` 过滤，不泄露 `SECRET` 与 `none` 目录）；提供白名单化的 `shortcuts` 只读列表与受控运行入口。

33. **不抢焦点的后台浏览器通道**
    - **灵感来源**：`mac-mcp`
    - **解决痛点**：LCU 操控桌面是通过真键鼠触发窗口焦点，人在电脑前工作时会被抢鼠标和焦点。
    - **架构落点**：
      - `mounts/`：可独立挂载无头或后台隔离浏览器 MCP（如 Playwright / Chrome DevTools MCP），专门处理静默网页抓取与页面操作，和 LCU 前台桌面操控形成互补。

34. **双向受鉴权临时文件收发站**
    - **灵感来源**：社区网关通用诉求
    - **解决痛点**：目前只有 `/<secret>/shots/<name>` 单向取图，无法方便地从远程把下载链接或小文件暂存回传。
    - **架构落点**：
      - `server/app.py`：在独立暂存目录提供 TTL 自动过期、大小限制、后缀白名单的受鉴权临时文件下载/上传能力。

35. **Web 交互式终端旁路（PTY / `tmux` 实时接管）**
    - **灵感来源**：`VibeTunnel`
    - **解决痛点**：有时异步 `job` 卡在交互式确认（如 SSH 指纹、交互向导），或想从手机浏览器直接敲几条命令查看现场。
    - **架构落点**：
      - `auth/web.py` & `auth/dashboard.py`：在受 Owner Cookie 保护的控制台内集成轻量 `xterm.js` + WebSocket PTY（或只桥接受控 `tmux` 会话），实现手机/浏览器直接接管终端交互。

36. **多机舰队分级路由（Multi-Host Fleet / SSH）**
    - **灵感来源**：`paipaiio/flotilla-mcp`、`portal-mcp-server`
    - **解决痛点**：当你同时拥有多台设备（如 MacBook Pro + Mac mini + 云服务器）并已打通异地组网时，需在 Gemini 里分别切不同连接器才能协同操作。
    - **架构落点**：
      - `mounts/` 或独立 `fleet` 能力模块：复用 `~/.ssh/config`（或挂载 `flotilla-mcp`）提供持久 SSH 会话，支持按主机打标签分级（如 `dev` 可写、`prod` 默认只读 + 强审计）。

37. **隧道外网自愈探针 + 移动端 PWA**
    - **灵感来源**：`Claude Code Remote`、`Happy Coder`
    - **解决痛点**：路由器波动或睡眠唤醒后 `cloudflared` 偶发僵死；在手机 Safari 每次打开控制台页面都要手动找书签，交互偏网页化。
    - **架构落点**：
      - `cli/` / `macos/DeviceGatewayApp.swift`：后台低频探测公网 `/healthz` 可达性，异常时自动 `kickstart` 隧道服务（带退避防抖）。
      - `auth/dashboard.py`：补充轻量 `manifest.json` 与移动端视口优化，支持「添加到手机主屏幕」作为独立 App 快捷打开审计台与审批队列。

38. **只读本地开发运行时探针（端口 / launchd / Docker / 只读 SQLite）**
    - **灵感来源**：本地 DevOps 只读诊断 MCP 实践
    - **解决痛点**：排查「端口被谁占用」「本机服务状态」「OrbStack 容器日志」「本地 SQLite 数据」目前必须走高权限 `shell.exec`，既易触发审批/风控，输出也缺乏结构。
    - **架构落点**：
      - `tools/`：提供 `readOnlyHint=true` 的结构化只读探针（监听端口、`launchd` 服务状态、容器列表与尾部日志、受 `fs_guard` 约束的 `mode=ro` + `PRAGMA query_only=ON` SQLite 查询）。

39. **事件驱动主动触发器（FSEvents 文件监听 + 本地 Cron）**
    - **灵感来源**：`FrostMI`、本地主动自动化网关
    - **解决痛点**：网关目前纯被动响应（人发话才动），无法自动响应本机事件（如 `~/Downloads` 落盘新账单 PDF、定时巡检仓库与隧道健康）。
    - **架构落点**：
      - `orchestration/`：基于 macOS `FSEvents` 监听目录变化或按 Cron 触发**经机主显式白名单批准的本地 `workflow.run` 流水线**（不向远端敞开无约束执行），并可将结果摘要经通知/Webhook 推送。

40. **Apple Silicon 端侧音视频转写（MLX Whisper）**
    - **灵感来源**：`mlx-whisper-mcp`
    - **解决痛点**：本地会议录音、语音备忘录、录屏文件体积大且含敏感信息，既不宜上传云端，也无法被 `fs.read` 直接理解。
    - **架构落点**：
      - `tools/` 或独立轻量 mount：基于本机 Metal GPU 加速的 `mlx-whisper`（`whisper-large-v3-turbo`）离线生成带时间戳的纯文本逐字稿（超长自动走大输出落盘），统一受 `fs_guard` 约束。

41. **Apple 原生 EventKit（日历/提醒/备忘录）+ 受控通用剪贴板接力**
    - **灵感来源**：`che-ical-mcp`、`apple-mcp`、Apple 生态协同
    - **解决痛点**：用 LCU 键鼠或 AppleScript 读写日历与提醒脆弱且抢焦点；另外 Mac 上 AI 整理完内容后，常希望顺手贴到 iPhone/iPad。
    - **架构落点**：
      - `mounts/` 或轻量 Swift helper：通过原生 `EventKit` 提供结构化日程/提醒读写；并提供过滤敏感标记（跳过密码管理器 `org.nspasteboard.ConcealedType`）的 `clipboard.read` / `clipboard.write`，借助 Universal Clipboard 接力至手机端。

42. **跨客户端无状态上下文接力（Cross-Client Handoff Bundle）**
    - **灵感来源**：MCP 2026 无状态架构（Explicit State Handles）与跨端协同实践
    - **解决痛点**：出门用手机 Gemini Web 定位了一半问题，回到 Mac 想让本地 Claude Code / Cursor / Antigravity 直接接着做，目前各客户端之间没有统一的工作上下文交接机制。
    - **架构落点**：
      - `core/db.py` & `tools/`：在网关侧提供显式句柄化的交接包工具（`handoff.save` / `handoff.load`），将任务目标、阶段结论、关联 worktree/快照 ID 与关键文件路径存为轻量状态包，任意接入客户端凭句柄即可无损接棒。

43. **iPhone 语音 / Action Button 直连网关（Siri Shortcuts + Tailscale 私网通道）**
    - **灵感来源**：Tailscale Serve + iOS Shortcuts Webhook 个人语音助手方案
    - **解决痛点**：只想按一下 iPhone 操作按钮说一句「跑一下刚才的测试并汇总结果」时，打开 Gemini Web 走多轮对话偏重；另外纯内网高敏场景也希望有不走公网域名的私网接入备选。
    - **架构落点**：
      - `server/app.py` & `cli/`：提供受鉴权（`tailscale serve` 或 Bearer Token）的极简 `/<secret>/dispatch` 触发端点，供 iOS 快捷指令 / Apple Watch 一句话触发白名单 `workflow` 或 `job`，结果直接经 Siri 播报或推送回手机。

44. **端侧混合语义知识库检索（`QMD` + `sqlite-vec` + `mlx-embeddings`）**
    - **灵感来源**：`QMD`、Apple Silicon `mlx-embeddings`、`sqlite-vec`
    - **解决痛点**：`rg` 仅支持字面正则、`mdfind` 偏元数据，面对 Obsidian 笔记、历史复盘文档与设计稿时，按「概念/意图」找资料仍要反复猜关键词。
    - **架构落点**：
      - `mounts/` 或 `tools/`：针对用户白名单知识目录构建本地 `SQLite FTS5 + sqlite-vec` 混合索引，使用 Apple Silicon `mlx-embeddings` 离线生成向量，暴露受 `fs_guard` 过滤的只读 `kb.search`，全程零数据出本机。

45. **端侧轻量 `mlx-lm` 日志/数据预压缩侧车（Tiered Context Compaction）**
    - **灵感来源**：Apple Silicon `mlx-lm` 分层上下文压缩范式
    - **解决痛点**：上万行构建日志或数十个文件的原始搜索结果直接传云端既慢又耗额度，且携带大量无需出境的原始细节；简单头尾截断又容易丢掉中间关键报错。
    - **架构落点**：
      - `tools/` 或独立轻量本地侧车：按需调用本机 `mlx-lm` 极速量化小模型，对超长输出或隐私文档先做按问题定向提取与结构化压缩，仅将精炼结论发回云端（完整原文仍保留在本地落盘文件供精准切片查验）。

---

### P3 — 中长期架构与协议前沿

46. **对齐 MCP 2025/2026 规范核心扩展（`Tasks` / `Elicitation URL Mode` / `MCP Apps`）**
    - **灵感来源**：Model Context Protocol 最新规范演进
    - **落点价值**：
      - **`io.modelcontextprotocol/tasks`**：直接把现有 `JobManager` 和 `WorkflowManager` 的状态机映射到 MCP 原生异步 Task 句柄（`tasks/get`、`tasks/result`），让支持新规范的客户端原生等待长任务而无需手写轮询逻辑。
      - **`Elicitation`（URL Mode）**：把高危审批和敏感鉴权通过标准 URL Elicitation 引导到网关审批页，不让密码/敏感数据经过大模型上下文。
      - **`MCP Apps` (`ui://`)**：在支持交互式微面板的客户端里直接内嵌快照 Diff 或任务进度卡片。

47. **非弃用现代内核隔离方案（替代 `sandbox-exec`）**
    - **灵感来源**：`NanoClaw`、`ToolHive`
    - **背景**：由于已明确**不采用苹果已弃用的 `sandbox-exec`**，若二期确实需要对 `shell.exec` 或编码 Agent 做内核级文件系统/网络隔离，应采用现代容器运行时方案。
    - **架构落点**：
      - `orchestration/` & `tools/shell.py`：基于本机 **OrbStack / Docker**（或 Apple 原生容器框架）提供可选的 `sandbox=container` 执行模式，读取 `gateway.db` 的 `path_rules` 自动映射为容器挂载（`read_write` → `:rw`、`read` → `:ro`、`none` / `SECRET` → 不挂载），默认断网或受控出站。

48. **密钥托管与按需注入（Credential Brokering）**
    - **灵感来源**：`ToolHive`
    - **解决痛点**：避免在 `config.jsonc` 或挂载 `env` 中以明文存放 GitHub PAT、API Key 等第三方凭证。
    - **架构落点**：
      - `core/` & `mounts/manager.py`：从 macOS Keychain（`security`）按引用名动态读取敏感环境变量并在 spawn 子进程时注入内存，不在配置文件和日志中落盘。

49. **Apple Silicon 原生 macOS 虚拟机隔离（`Tart` / `Lume`）+ 离屏 GUI 与出站白名单代理**
    - **灵感来源**：`cirruslabs/tart`、`trycua/lume`（Apple `Virtualization.framework`）、Agent Egress Proxy
    - **解决痛点**：Linux 容器（OrbStack/Docker）无法隔离需要原生 macOS 环境的任务（如 Xcode 构建、macOS GUI 操控且不抢宿主机鼠标）；同时需防止高风险沙箱内的 Agent 借 `curl` 将代码外传至未知域名。
    - **架构落点**：
      - `orchestration/` & `mounts/`：基于 Apple 原生 `Virtualization.framework`（不使用已弃用接口），通过 `tart` / `lume` CoW 秒级克隆一次性 macOS 虚拟机提供离屏虚拟显示与彻底文件系统隔离，并配合本地 `HTTP_PROXY` 域名白名单（仅放行 PyPI/npm/GitHub 等必要源）兜底防数据外泄。

50. **MCP `Prompts` / `Resources` 原生协议扩展 + `age` 加密配置灾备同步**
    - **灵感来源**：MCP 全能力面（Tools + Prompts + Resources）与个人基础设施加密灾备实践
    - **解决痛点**：网关目前仅暴露 `tools/*`，未把高频个人 SOP（如发版巡检、日报整理）暴露为客户端 `/` 快捷唤起的 `MCP Prompts`，也未将实时健康/活跃作业暴露为可订阅 `MCP Resources`；同时 `gateway.db` 沉淀的规则、拓扑图、工作流缺少一键加密备份恢复。
    - **架构落点**：
      - `server/mcp.py`：补齐 `prompts/list` 与只读 `resources/read`（如 `dg://status`、`dg://jobs/active`）。
      - `cli/`：提供 `dg backup` / `dg restore`，以 `age` 加密打包 `~/.device-gateway/` 核心状态（自动排除临时令牌与日志缓存）以便安全同步至 iCloud Drive / R2。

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
| **P0** | 语义级代码导航与 AST 重构（LSP / Tree-sitter） | `mounts/`, `tools/` | 小–中 (S/M) |
| **P0** | 挂载工具渐进式按需发现（Dynamic Tool Discovery） | `mounts/manager.py`, `server/mcp.py` | 中 (M) |
| **P0** | `shell.exec` Bash AST 语法树风控（替代纯正则） | `guard/cmd_guard.py` | 小–中 (S/M) |
| **P0** | 写后即时语法与类型诊断（Edit-Time LSP Diagnostics） | `tools/fs.py` | 小–中 (S/M) |
| **P0** | 会议 / 投屏免打扰与电源工况感知（Presence Guard） | `tools/device.py`, `guard/` | 小 (S) |
| **P1** | 一次性短时配对码（`dg pair`） | `core/db.py`, `auth/`, `cli/`, `macos/` | 中 (M) |
| **P1** | 高危操作挂起审批队列 + 原生通知/推送 | `core/db.py`, `auth/web.py`, `macos/` | 中–大 (M/L) |
| **P1** | 控制台 MCP Hub 在线管理 + 工具哈希防篡改 | `mounts/`, `core/db.py`, `auth/dashboard.py` | 中 (M) |
| **P1** | 控制台可选 TOTP 2FA | `auth/provider.py`, `auth/web.py` | 小–中 (S/M) |
| **P1** | Worktree 移动端 Code Review & 一键合并台 | `orchestration/worktrees.py`, `auth/dashboard.py` | 中 (M) |
| **P1** | 子 Agent Token 与费用遥测 | `orchestration/adapters.py`, `core/db.py`, `auth/` | 小–中 (S/M) |
| **P1** | 本地 / 轻量视觉侧车（`vision.describe`） | `tools/`, `mounts/` | 中 (M) |
| **P1** | 间接提示词注入防护（XPIA Guard） | `guard/`, `server/mcp.py` | 小–中 (S/M) |
| **P1** | APFS CoW 毫秒级目录快照（非 Git 回滚） | `guard/snapshots.py`, `orchestration/` | 小–中 (S/M) |
| **P1** | 按连接器分级的 OAuth 细粒度 Scope（受限连接器） | `core/db.py`, `auth/`, `server/mcp.py` | 中 (M) |
| **P1** | 审计轨迹一键蒸馏为 Workflow / Skill | `auth/dashboard.py`, `orchestration/workflows.py` | 中 (M) |
| **P1** | 跨对话设备拓扑图与持久记忆（Device Map） | `core/db.py`, `tools/device.py`, `auth/` | 中 (M) |
| **P1** | WebAuthn / Passkey 生物识别审批（Touch ID / Face ID） | `auth/web.py`, `core/db.py` | 中 (M) |
| **P1** | 批量修改 `dry_run` 预演模式（影响清单 + 虚拟 Diff） | `tools/fs.py`, `guard/`, `orchestration/` | 小–中 (S/M) |
| **P1** | 防篡改哈希链审计日志与 OTel 导出 | `server/audit.py`, `core/db.py`, `auth/` | 小–中 (S/M) |
| **P1** | 挂载 MCP 静态防投毒扫描与防影子劫持（`mcp-scan`） | `mounts/manager.py`, `guard/` | 小–中 (S/M) |
| **P1** | 诱饵凭据绊线（Honeytoken / Canary Tripwire） | `guard/`, `server/mcp.py` | 小 (S) |
| **P1** | 长任务运行中实时纠偏（`job.steer`） | `orchestration/jobs.py`, `adapters.py` | 中 (M) |
| **P2** | PDF/DOCX/XLSX 解析 + `dg-ocr` 工具化 | `tools/fs.py`, `tools/dg-ocr.swift` | 中 (M) |
| **P2** | Spotlight (`mdfind`) & Apple Shortcuts 桥接 | `tools/`, `guard/fs_guard.py` | 小–中 (S/M) |
| **P2** | 不抢焦点后台浏览器通道 | `mounts/` | 小 (S) |
| **P2** | 双向受鉴权临时文件收发站 | `server/app.py` | 小–中 (S/M) |
| **P2** | Web 交互式终端旁路（`xterm.js` / `tmux`） | `auth/web.py`, `auth/dashboard.py` | 中–大 (M/L) |
| **P2** | 多机舰队分级路由（Multi-Host Fleet / SSH） | `mounts/`, `tools/` | 中 (M) |
| **P2** | 隧道外网自愈探针 + 移动端 PWA | `cli/`, `macos/`, `auth/dashboard.py` | 小–中 (S/M) |
| **P2** | 只读本地开发运行时探针（端口/服务/容器/SQLite） | `tools/`, `guard/fs_guard.py` | 小–中 (S/M) |
| **P2** | 事件驱动主动触发器（`FSEvents` + 本地 Cron） | `orchestration/`, `auth/dashboard.py` | 中–大 (M/L) |
| **P2** | Apple Silicon 端侧音视频转写（`MLX Whisper`） | `tools/`, `mounts/` | 小–中 (S/M) |
| **P2** | Apple 原生 `EventKit` + 受控通用剪贴板接力 | `mounts/`, `tools/` | 中 (M) |
| **P2** | 跨客户端无状态上下文接力（Handoff Bundle） | `core/db.py`, `tools/` | 小–中 (S/M) |
| **P2** | iPhone 语音 / Action Button 直连（Shortcuts + Tailscale） | `server/app.py`, `cli/` | 小–中 (S/M) |
| **P2** | 端侧混合语义知识库检索（`QMD` / `sqlite-vec` / MLX） | `mounts/`, `tools/` | 中 (M) |
| **P2** | 端侧轻量 `mlx-lm` 日志/数据预压缩侧车 | `tools/`, `mounts/` | 中 (M) |
| **P3** | MCP 2026 规范对接（Tasks / Elicitation / Apps） | `server/mcp.py`, `orchestration/` | 大 (L) |
| **P3** | 基于 OrbStack/Docker 的现代容器沙箱（`path_rules` 映射） | `tools/shell.py`, `orchestration/` | 大 (L) |
| **P3** | macOS Keychain 密钥托管与按需注入 | `core/`, `mounts/manager.py` | 中 (M) |
| **P3** | 原生 macOS 虚拟机沙箱（`Tart`/`Lume`）+ 出站域名白名单 | `orchestration/`, `mounts/` | 大 (L) |
| **P3** | MCP `Prompts`/`Resources` 扩展 + `age` 加密灾备同步 | `server/mcp.py`, `cli/` | 中 (M) |

---

## 4. 参考开源仓库索引

> 以下仓库链接均按前文调研条目整理，供后续按需翻阅源码或直接挂载对照。

### Gemini / 桌面远程 MCP 桥接
- [mingzi206-gh/GemBridge](https://github.com/mingzi206-gh/GemBridge)
- [AmajinXLab/gemini-pc-agent](https://github.com/AmajinXLab/gemini-pc-agent)
- [shiyuanzheng/gemini-win-bridge](https://github.com/shiyuanzheng/gemini-win-bridge)
- [37chengshan/gemini-local-bridge-mcp](https://github.com/37chengshan/gemini-local-bridge-mcp)
- [bulutarkan/mac-mcp](https://github.com/bulutarkan/mac-mcp)
- [wonderwhy-er/DesktopCommanderMCP](https://github.com/wonderwhy-er/DesktopCommanderMCP)

### MCP 治理网关与安全防护
- [stacklok/toolhive](https://github.com/stacklok/toolhive)
- [agentgateway/agentgateway](https://github.com/agentgateway/agentgateway)
- [microsoft/mcp-gateway](https://github.com/microsoft/mcp-gateway)
- [Consiliency/pmcp](https://github.com/Consiliency/pmcp)
- [pipelab-org/pipelock](https://github.com/pipelab-org/pipelock)
- [invariantlabs-ai/mcp-scan](https://github.com/invariantlabs-ai/mcp-scan)
- [sunir/bashguard](https://github.com/sunir/bashguard) / [lloydzhou/bash-guard](https://github.com/lloydzhou/bash-guard)

### 个人 AI 网关 · 移动遥控 · 多机舰队
- [openclaw/openclaw](https://github.com/openclaw/openclaw)
- [nanocoai/nanoclaw](https://github.com/nanocoai/nanoclaw)
- [amantus-ai/vibetunnel](https://github.com/amantus-ai/vibetunnel)
- [slopus/happy](https://github.com/slopus/happy)
- [paipaiio/flotilla-mcp](https://github.com/paipaiio/flotilla-mcp)

### 语义代码 · 本地检索 · Apple Silicon 端侧与原生能力
- [oraios/serena](https://github.com/oraios/serena)
- [ast-grep/ast-grep](https://github.com/ast-grep/ast-grep)
- [tobi/qmd](https://github.com/tobi/qmd)
- [asg017/sqlite-vec](https://github.com/asg017/sqlite-vec)
- [ml-explore/mlx-lm](https://github.com/ml-explore/mlx-lm)
- [kachiO/mlx-whisper-mcp](https://github.com/kachiO/mlx-whisper-mcp)
- [PsychQuant/che-ical-mcp](https://github.com/PsychQuant/che-ical-mcp)

### Apple Silicon 原生虚拟机沙箱（`Virtualization.framework`）
- [cirruslabs/tart](https://github.com/cirruslabs/tart)（[tart.run](https://tart.run)）
- [trycua/cua](https://github.com/trycua/cua)（Lume）
