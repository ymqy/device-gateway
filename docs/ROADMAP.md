# DeviceGateway 生态调研与演进路线图

> 架构约束：所有演进特性均须遵守 `cli` · `server` · `console` → `nodes` · `tools` · `mounts` · `orchestration` → `guard` · `auth` → `core` 单向依赖边界，且不使用任何已弃用系统接口（如 `sandbox-exec`）。

## 1. 已落地核心演进项

以下架构收敛、纵深防御与多机编排特性已在当前版本完成闭环落地：

- **统一单域名 Hub 与 `dg join` 零信任多机网格**：全网仅需在常驻 Hub 节点维护唯一域名与单条隧道，其余 macOS 与 Linux 机器通过单次接入码（`dg node token`）与 `dg join` 建立纯出站 WebSocket 长连接反向汇入（工作节点零入站端口、免装 `cloudflared`），并透明转发节点本地挂载工具（如随身 Mac 上的 `gui.js`）与截图路由。
- **三层多机权限硬隔离**：同时提供单机物理隔离端点 `/<pathSecret>/nodes/<node>/mcp`、总入口 OAuth `/approve` 默认全禁按设备授权矩阵（含 Refresh Token 范围钳制）、工作节点本地主权上限（`--max-mode` 与本地 `dg mode` 独立否决权）以及 Hub 侧节点限时解锁租约（`dg node unlock <node> --ttl 15m`）。
- **跨平台守护与安装配置运行三步解耦**：软件包支持纳入 `mise` 统一声明管理；`dg init` 与 `dg join` 仅写 `0600` 配置；`dg up`、`dg down`、`dg restart` 原生适配 macOS `launchd`（含 `<DG_HOME>/libexec/DeviceGateway.app` 无头 TCC 归属桩）与 Linux `systemd --user`（含快照回收仓回退）。
- **全局实时安全档位、快照 Unified Diff 与出口密钥脱敏**：支持 `normal`、`read_only`、`paused` 即时切换；`SnapshotStore.diff()`、`dg undo --diff` 与控制台内联 Diff 联动；出口自动对 JSON 叶节点与文本执行高危凭据掩码。
- **Shell 路径风控联动、大输出自动落盘、防休眠与按需 Vision OCR**：`guard/shell.py` 拦截对敏感分区与只读规则的命令访问及重定向；`shell.exec` 超限输出自动落盘至 `jobs/logs/`；活跃作业自动维持 `caffeinate`；`fs.read(..., ocr=True)` 按需编译无头 ImageIO + Vision 工具提取图片文本。

---

## 2. 后续演进特性储备（按优先级分级）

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
   - **落点模块**：`mounts.py`、`core/db.py` — 记录下游挂载工具定义哈希基线并静态扫描诱导指令，变更需机主在控制台确认后生效。

8. **按能力域分级的 OAuth 细粒度 Scope**
   - **落点模块**：`core/db.py`、`auth.py`、`server.py` — 在按设备授权基础上，进一步支持按客户端勾选能力域（如仅开放只读文件检索而不授予终端与 GUI 权限）。

9. **Worktree 在线 Code Review 与一键合并清理**
   - **落点模块**：`orchestration/adapters.py`、`console/` — 在控制台作业详情中直接渲染 `worktree` 分支相对主分支的变更文件与彩色 Diff，支持一键合并或安全归档。

10. **APFS Copy-on-Write 毫秒级整目录快照**
    - **落点模块**：`guard/snapshots.py` — 利用 macOS 原生 `clonefile(2)`（`cp -cR`）在非 Git 目录批量作业前创建零拷贝目录级回滚点。

11. **WebAuthn 与 Passkey 生物识别登录审批（Touch ID 与 Face ID）**
    - **落点模块**：`auth.py`、`console/routes.py`、`core/db.py` — 支持绑定标准 Passkey，在手机或 Mac 浏览器通过生物识别秒级解锁控制台并签名放行高危操作。

12. **子 Agent Token 与成本遥测、防篡改哈希链审计与批量 `dry_run` 预演**
    - **落点模块**：`orchestration/adapters.py`、`server.py`、`tools/fs.py` — 从编码 Agent 事件流抽取消耗指标落库统计；为审计 JSONL 增加 `prev_hash` 防篡改链；为批量修改提供不落盘的虚拟 Diff 预演。

---

### P2 — 原生生态与端侧多模态扩展

13. **办公文档（PDF、DOCX、XLSX）结构化读取**
    - **落点模块**：`tools/fs.py` — 在受 `guard/paths.py` 约束下原生提取常见办公文档的正文与表格文本。

14. **端侧轻量视觉问答（Apple Silicon MLX VLM）与离线音视频转写（MLX Whisper）**
    - **落点模块**：`tools/` 或独立声明式 `mounts` — 对界面截图提供布局级视觉描述，对本地录音与录屏离线生成时间戳逐字稿。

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

19. **系统钥匙串凭据按需注入与 `age` 加密灾备（`dg backup` 与 `dg restore`）**
    - **落点模块**：`core/`、`mounts.py`、`cli/` — 从系统钥匙串按引用名注入下游环境变量而不在配置落盘，并支持将 `DG_HOME` 核心配置与规则库加密备份。
