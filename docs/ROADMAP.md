# DeviceGateway 生态调研与演进路线图

> 架构约束：所有演进特性均须遵守 `cli` · `server` · `console` → `tools` · `mounts` · `orchestration` → `guard` · `auth` → `core` 单向依赖边界，且不使用任何 macOS 已弃用系统接口（如 `sandbox-exec`）。

## 1. 已落地核心演进项

以下高优先级架构与安全特性已在当前统一 CLI + Web 控制台版本中完成闭环落地：

- **统一 `dg` CLI 与无头 TCC 归属架构**：退役冗余的 Swift 菜单栏 App 与 DMG 打包链路，保留极简 C `posix_spawn` 归属桩 `DeviceGateway.app`，由 `dg up`、`dg down`、`dg restart`、`dg doctor`、`dg logs`、`dg open` 统一接管网关与 `cloudflared` 隧道双 `launchd` 服务及 TCC 权限诊断。
- **全局实时安全档位（`normal`、`read_only`、`paused`）**：支持通过 `dg mode` 或 Web 控制台顶栏一键切入全局只读或紧急暂停，并在 `GatewayMCPServer.call_tool` 入口统一拦截。
- **写前快照行级 Unified Diff 预览**：`SnapshotStore.diff()`、`dg undo --diff` 与 Web 控制台内联 Diff 展开视图联动，可在还原前逐行审查变更内容。
- **出口密钥自动脱敏（Egress Secret Scrubber）**：在工具调用返回出口与后台 Agent 结果提取阶段自动掩码常见 API Key、`Bearer` 令牌、Basic Auth、JWT 与 PEM 私钥块。
- **Shell 路径风控联动与大输出自动落盘**：`guard/shell.py` 静态拦截对 `Zone.SECRET`、`AccessLevel.NONE` 及只读分区的命令读取与重定向写入；`shell.exec` 超出单次返回上限时自动将完整输出写入 `DG_HOME/jobs/logs/` 并附带 `full_output_path`。
- **长任务自动防休眠与锁屏状态感知**：`JobManager` 在存在活跃作业时自动维持 `caffeinate` 防空闲休眠；`device.info` 实时暴露 `screenLocked`、`safetyMode` 与 `tunnelRunning`。
- **Code Mode 原语扩展与按需 Apple Vision OCR**：`workflow.run` AST 沙箱内置受目录策略保护的 `fs_read`、`fs_list`、`fs_search`、`fs_write`、`fs_edit`、`mount_call`；`fs.read(..., ocr=True)` 自动按需编译缓存原生 Vision 识字工具提取图片文本。
- **一次性短时配对码与本机免密直连**：`dg pair` 签发短时单次有效配对码同时支持 `/approve` 与 `/audit`；`dg open` 在本机回环下通过单次解锁票据直达控制台；控制台轮询前先经 `/api/state` 轻量比对状态签名，静态资源通过独立 ETag 路由缓存。

---

## 2. 下一里程碑主线（v0.3）：单域名 Hub 与多机零信任反向接入（`dg join`）

面向多台 Mac 与 Linux 服务器横向扩展场景，消除「一机一子域、每机装隧道、客户端挂多个连接器」的运维负担，同时严守最小权限爆炸半径：

1. **单域名总入口与 `dg join` 出站反向注册**
   - 全网仅暴露唯一域名与单个 Hub 网关（可部署于常驻云主机或常驻 Mac），统一承接 OAuth 2.1 根路由（`/.well-known/*`、`/register`、`/authorize`、`/token`、`/revoke`）。
   - 新增工作节点无需公网 IP、无需安装 `cloudflared`、无需配置额外 DNS 子域：在 Hub 签发单次接入码后，工作节点执行 `dg join https://<hub-domain> --name <node>` 建立认证加密出站 WebSocket 长连接完成注册；同一套 `dg` 二进制同时兼容单机独立运行与 Hub 多节点拓扑。

2. **三道权限硬隔离（默认零跨机授权）**
   - **接入端路径与令牌级隔离**：既提供单机物理隔离端点 `/<pathSecret>/nodes/<node>/mcp`（仅暴露并路由至指定单机，其余节点完全不可见），也在 OAuth 授权页 `/<pathSecret>/approve` 实行默认全禁策略，由机主按令牌显式勾选允许访问的节点列表及读写档位（`normal` 或 `read_only`），未勾选节点对该令牌彻底隐身。
   - **被控节点本地主权（Node Sovereignty）**：工作节点在本地独立锁定权限上限（如 `dg join --max-mode read_only`、本机 `dg mode paused` 与本机 `path_rules` 目录白名单）；任何来自 Hub 或云端的调用均须在目标节点本地再次通过 `guard` 校验，Hub 无权突破节点本地天花板。
   - **高敏节点限时租约（Time-Bounded Lease）**：核心或生产节点默认处于锁定或只读态，支持按需开启短时读写窗口（如 `dg unlock <node> --ttl 15m` 或控制台限时放行），到期自动收回权限。

3. **跨平台节点运行时（macOS 与 Linux 双平台）**
   - 将守护管理与系统原语抽象为平台适配层：macOS 节点保持完整 `launchd`、无头 TCC 归属桩、`lcu` 桌面操控、`/usr/bin/trash`、`caffeinate` 与 Apple Vision OCR；Linux 服务器节点原生适配 `systemd --user` 守护、XDG 废纸篓或快照回收仓，使云主机与本地工作站采用完全一致的 `dg` 接入体验。

---

## 3. 演进特性储备（按优先级分级）

### P0 — 运行态风控深化与高密度工具发现

1. **失控循环熔断器（Circuit Breaker & Budget Guard）**
   - **解决痛点**：远端模型陷入死循环（短时间内对同一路径反复写入或因同一错误高频拉起子 Agent）时消耗快照空间与配额。
   - **落点模块**：`server.py`、`guard/` — 引入滑动时间窗频率与重复报错熔断，触发后自动降级为 `read_only` 并写入高优审计告警。

2. **挂载工具渐进式按需发现（Dynamic Tool Discovery）**
   - **解决痛点**：挂载多个大型第三方 MCP 服务后，一次性暴露过多 Schema 会推高上下文开销并降低选工具准确率。
   - **落点模块**：`mounts.py`、`server.py` — 核心原生工具保持直出，长尾挂载工具支持按关键词检索与动态激活 Schema。

3. **Bash AST 语法树级命令解析**
   - **解决痛点**：进一步提升复杂嵌套子 Shell、管道与变量展开场景下的命令静态分析精度。
   - **落点模块**：`guard/shell.py` — 引入确定性 Bash AST 解析器递归校验每层子命令与重定向路径。

4. **写后即时语法与轻量诊断（Edit-Time Diagnostics）**
   - **解决痛点**：模型修改代码后往往需额外调用终端跑语法检查才能发现拼写或括号错误。
   - **落点模块**：`tools/fs.py` — 在 `fs.write` 与 `fs.edit` 落盘后可选执行短超时语法校验（如 `ast.parse` 或 `ruff`），将精确行号报错直接附于返回结果。

5. **会议与投屏免打扰感知（Presence & Sensor Guard）**
   - **解决痛点**：机主正在共享屏幕或开会时，前台 `gui.js` 操作可能造成窗口抢焦点或隐私外露。
   - **落点模块**：`tools/system.py`、`guard/` — 检测音视频占用、屏幕共享与低电量热降频工况，在投屏期间自动拦截抢焦点 GUI 调用。

---

### P1 — 远程治理、审批闭环与移动协同

6. **高危操作挂起审批队列与 Webhook 推送**
   - **落点模块**：`core/db.py`、`console/routes.py`、`server.py` — 支持将越界或敏感请求转入待批队列，经本地通知或 Webhook（Bark、Telegram、飞书）推送给机主单次放行。

7. **挂载工具定义防篡改哈希门控（防 Tool Poisoning 与 Rug-Pull）**
   - **落点模块**：`mounts.py`、`core/db.py` — 记录下游挂载工具 `sha256(name + description + input_schema)` 基线并静态扫描诱导指令，变更需机主在控制台确认后生效。

8. **按连接器分级的 OAuth 细粒度 Scope（受限连接器）**
   - **落点模块**：`core/db.py`、`auth.py`、`server.py` — 在 `/<pathSecret>/approve` 授权页支持按客户端勾选能力域（如仅开放只读文件检索而不授予终端与 GUI 权限）。

9. **Worktree 在线 Code Review 与一键合并清理**
   - **落点模块**：`orchestration/adapters.py`、`console/` — 在控制台作业详情中直接渲染 `worktree` 分支相对主分支的变更文件与彩色 Diff，支持一键合并或安全归档。

10. **APFS Copy-on-Write 毫秒级整目录快照**
    - **落点模块**：`guard/snapshots.py` — 利用 macOS 原生 `clonefile(2)`（`cp -cR`）在非 Git 目录批量作业前创建零拷贝目录级回滚点。

11. **WebAuthn 与 Passkey 生物识别登录审批（Touch ID 与 Face ID）**
    - **落点模块**：`auth.py`、`console/routes.py`、`core/db.py` — 支持绑定标准 Passkey，在手机或 Mac 浏览器通过生物识别秒级解锁控制台并签名放行高危操作。

12. **子 Agent Token 与成本遥测、防篡改哈希链审计与批量 `dry_run` 预演**
    - **落点模块**：`orchestration/adapters.py`、`server.py`、`tools/fs.py` — 从编码 Agent 事件流抽取 Token 消耗落库统计；为审计 JSONL 增加 `prev_hash` 防篡改链；为批量修改提供不落盘的虚拟 Diff 预演。

---

### P2 — macOS 原生生态与端侧多模态扩展

13. **办公文档（PDF、DOCX、XLSX）结构化读取**
    - **落点模块**：`tools/fs.py` — 在受 `guard/paths.py` 约束下原生提取常见办公文档的正文与表格文本。

14. **端侧轻量视觉问答（Apple Silicon MLX VLM）与离线音视频转写（MLX Whisper）**
    - **落点模块**：`tools/` 或独立声明式 `mounts` — 对界面截图提供布局级视觉描述（弥补云端丢弃图片内容的限制），对本地录音与录屏离线生成时间戳逐字稿。

15. **Spotlight（`mdfind`）受控检索、EventKit 原生桥接与只读开发探针**
    - **落点模块**：`tools/` — 提供经目录规则过滤的 `mdfind` 文件定位、不抢焦点的日历提醒读写，以及监听端口、容器与只读 SQLite 诊断探针。

16. **端侧混合语义知识库（SQLite FTS5 + `sqlite-vec`）与跨客户端交接包（Handoff Bundle）**
    - **落点模块**：`core/db.py`、`tools/` — 面向白名单笔记目录构建纯本地混合语义索引，并提供显式句柄化的跨端工作上下文接力工具。

---

### P3 — 协议演进与现代沙箱隔离

17. **对齐 MCP 原生异步 `Tasks`、`Elicitation URL Mode`、`Prompts`、`Resources` 与 `MCP Apps`**
    - **落点模块**：`server.py` — 将 `JobManager` 与 `WorkflowManager` 映射为协议原生 Task 句柄，暴露高频 SOP `Prompts` 与实时状态 `Resources`。

18. **现代容器与 Apple Silicon 原生虚拟机沙箱（替代已弃用的 `sandbox-exec`）**
    - **落点模块**：`orchestration/`、`tools/system.py` — 基于 OrbStack 或 Docker（Linux 容器）以及 Apple 原生 `Virtualization.framework`（`Tart` 或 `Lume` macOS 虚拟机）提供内核级隔离与出站域名白名单代理。

19. **macOS Keychain 凭据按需注入与 `age` 加密灾备（`dg backup` 与 `dg restore`）**
    - **落点模块**：`core/`、`mounts.py`、`cli/` — 从系统钥匙串按引用名注入下游环境变量而不在配置落盘，并支持将 `DG_HOME` 核心配置与规则库加密备份。
