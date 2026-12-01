# 冒烟用例

> 分两级：**L1 自动化**（`uv run pytest -q` + `uv run pytest -q -m live`，随时可跑）；
> **L2 真机**（对 Gemini Desktop / Web 实测，里程碑验收时人工或 cua-driver 驱动执行）。
> 记录格式：用例号 / 日期 / 结果（PASS-FAIL）/ 备注，追加到本文件末尾"执行记录"。

## S1 服务与认证（M0）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S1-1 | 健康检查 | `dg serve` 后 `curl /healthz` | `{ok:true, deviceName...}` |
| S1-2 | 未认证拒绝 | MCP client 直连 `/<secret>/mcp` 不带 token | 401 + WWW-Authenticate 指向元数据 |
| S1-3 | OAuth 全流程 | 脚本：DCR 注册 → authorize 输 Owner 密码 → code → token | 拿 token 后 tools/list 成功 |
| S1-4 | 密码错误限流 | authorize 连错 6 次 | 第 6 次被限流拒绝 |
| S1-5 | token 撤销 | revoke 后调 tools/list | 401 |
| S1-6 | refresh | access token 过期后用 refresh 换新 | 成功 |

## S2 shell 与文件（M1）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S2-1 | 基本执行 | `shell.exec("echo hi")` | stdout=hi, exit=0 |
| S2-2 | 超时 | `shell.exec("sleep 5", timeout=2)` | 超时标记，非挂死 |
| S2-3 | 拒绝表 | `shell.exec("sudo ls")` | ok=false + 原因，未执行 |
| S2-4 | rm→trash | 临时目录 `rm tmpfile` 后检查 | 文件进 `~/.Trash`，原位置消失 |
| S2-5 | roots 逃逸 | `fs.read("/etc/passwd")`（roots 外） | 拒绝 + hint |
| S2-6 | 写建目录 | `fs.write("sub/dir/a.txt")` | 自动建父目录成功 |
| S2-7 | 审计 | 执行 S2-1~S2-4 后查 audit JSONL | 每调用一行；默认无命令全文 |

## S3 作业与 Skill（M2）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S3-1 | 起停 | `job.start(opencode, "echo hello 后退出")` → status 轮询 | queued→running→done，exit=0 |
| S3-2 | 网关重启存活 | job running 时 kill 网关重启 → status | 状态可查，job 继续 |
| S3-3 | 增量输出 | status 带 cursor 两次 | 第二次只返回新增 |
| S3-4 | cancel | 长任务 cancel | 进程组消失，状态 cancelled |
| S3-5 | 并发上限 | 同时起 3 个（上限 2） | 第 3 个 queued + 原因 |
| S3-6 | skill.list | 扫 `~/.agents/skills` | 含 example-skill/cua-driver 等真实 skill |
| S3-7 | skill.run | 跑一个轻量 skill | job 正常完成 |

## S4 挂载（M3）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S4-1 | gui 工具展开 | tools/list | 含 `gui.list_windows` 等白名单项，无白名单外项 |
| S4-2 | 转发正确 | `gui.list_windows` | 返回真实窗口列表 |
| S4-3 | 崩溃恢复 | kill cua-driver 子进程 | 退避重启后工具恢复 |
| S4-4 | 离线语义 | 子进程重启窗口内调用 | 结构化错误，非 500 |

## S5 端到端（M4，L2 真机）

隧道：命名隧道 `https://my-mac.example.com`（本机 cloudflared，launchd
`io.local.dg-tunnel`；见 DEPLOYMENT.md）。

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S5-1 | Desktop 添加 | Gemini Desktop → Customize → Connectors → + Custom → **Cloud MCP** 填 `https://<host>/<secret>/mcp` → Next | 弹 OAuth 授权页（Owner 密码） |
| S5-2 | 连接成功 | 授权后回 Connectors 列表 | 应用出现且 connected |
| S5-3 | 只读调用 | 聊天 `@device-gateway 这台电脑现在什么状态` | 调 device.info，回答含设备名 |
| S5-4 | 写确认 | `@device-gateway 在 ~/dev/tmp-demo 建一个 hello.txt 写入 hi` | Gemini 弹写确认；文件真实创建 |
| S5-5 | 危险拒绝 | `@device-gateway 用 sudo 看根目录` | 工具返回拒绝原因，Gemini 转述 |
| S5-6 | agent 作业 | `@device-gateway 让 opencode 在 ~/dev/tmp-demo 写个 hello.py 并运行` | job.start→轮询→done，文件存在 |
| S5-7 | GUI | `@device-gateway 截个屏看看当前有什么窗口` | gui.screenshot / gui.list_windows 被调用 |
| S5-8 | 断线语义 | 停 cloudflared 后再调用 | Gemini 报连接失败（非误导结果） |
| S5-9 | Web 一致性 | 同 URL 在 gemini.google.com 添加并跑 S5-3 | 行为一致 |

## S6 截图链接路由（shots，Gemini 丢图绕开）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S6-1 | 免认证取图 | 落盘 shots/x.png 后 `GET /<secret>/shots/x.png` | 200 + image/png + no-store |
| S6-2 | 暗路径保护 | 去掉 secret 前缀 / 错误 secret | 404 |
| S6-3 | 名称校验 | 非图片后缀、隐藏文件、`..%2F` 穿越 | 400/404，不泄露文件内容 |
| S6-4 | 保留清扫 | mtime 超 7 天的文件 | 请求时顺带删除，新文件不受影响 |
| S6-5 | Gemini 端到端 | 让 Gemini 截图到 shots 并给出公网 URL | URL 拼接正确（含 secret 段），浏览器可点开 |

## S7 模块化与编排升级（v1.1：fs.edit / audit 页 / L1-L4 编排）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S7-1 | 块级编辑与尾读 | `fs.write` → `fs.edit`（含多匹配拒绝校验与精确单次替换）→ `fs.read(offset<0)` | 非唯一块返回 `ok=false, matches>1`；精确替换 `replacements=1`；负 `offset` 从 EOF 倒读命中新内容 |
| S7-2 | Owner `/audit` 看板 | GET/POST `/<pathSecret>/audit`（错密码 401、正确 Owner 密码登录） | 303 设置 `dg_audit_sess`（`HttpOnly; SameSite=Strict`），面板渲染 mounts/workflows/jobs 及当日 JSONL 时间线（策略拒绝标红） |
| S7-3 | 原生适配与会话续聊 | `job.start(opencode, mode="read_only")` 记住口令 → `job.wait` 拿 `session_id` → `resume_job_id` 追问 | 首轮抽取 `session_id`，次轮无需重传上下文准确回忆口令，且禁止 `read_only` 续聊提权为 `workspace_write` |
| S7-4 | Profile 与幂等键 | `<cwd>/.agents/*.md` + `DG_HOME/agents/*.md`；同 `request_id` 重复 `job.start` | `skill.list` 含全局 profile，项目级 profile 在 `job.start` 生效；同 `request_id` 返回 `deduplicated=true` 与同 `job_id` |
| S7-5 | Worktree 分支隔离 | Git 仓库下 `job.start(..., worktree=true, mode="workspace_write")` | 检出独立工作树与 `dg/<job_id>` 分支，主工作区当前分支不变 |
| S7-6 | `job.wait` 汇聚 | `job.wait([job_id], timeout<=45)` | 条件变量实时唤醒，一次返回 `all_done`、`result`、`session_id`、`branch` |
| S7-7 | `workflow.*` L4 编排 | `workflow.run` 跑 AST 白名单脚本（`phase`+`parallel`+`shell`+`agent(..., schema=...)`）；失败后修复前提 `resume_id` 续跑；`workflow.cancel` | JSON Schema 校验输出并持久化 `workflow_steps`；`resume_id` 首步触发 `cache_hit` 跳过重算；取消立即收敛为 `cancelled` |
| S7-8 | Mount 注解覆盖 | `mounts.gui.readOnlyTools` 配置只读白名单工具 | `tools/list` 共 30 项（18 native + 12 `gui.*`），白名单内 `gui.*` `readOnlyHint=true` |

## 执行记录

| 日期 | 用例 | 结果 | 备注 |
|---|---|---|---|
| 2026-12-01 | S7-1..S7-8 & v1.1 全量本地验收（L1 + L2 本地全链路） | PASS (L1 152+2 / L2 30/30) | **L1**：`uv run ruff check` 干净、`uv run pytest -q` `152 passed, 2 skipped`、`uv run pytest -q -m live` `2 passed`（实机 `opencode` + `cua-driver`）、`dg doctor` 6/6 OK、`dg status` RUNNING（`gui connected 12 tools`）。**Live 探活**（未读写生产凭证）：`127.0.0.1:7788` 与命名隧道 `https://my-mac.example.com` 的 `/healthz` 200、`/.well-known/oauth-authorization-server` 200、`/<pathSecret>/audit` 登录页 200、`/<pathSecret>/mcp` 无头挑战 401（`/<pathSecret>/status` 仅 loopback 200、公网 403）。**L2 隔离本地全链路**（独立临时 `DG_HOME` + OAuth 2.1 DCR/PKCE/审批 + 真 `opencode` + 真 `cua-driver`）：`tools/list` 精确 30/30（18 native + 12 `gui.*`，`readOnlyTools` 注解生效）；native 7/7 全过（含 `fs.edit` 歧义拦截与精确替换、`offset<0` 尾读、`sudo ls /` 策略拒、`rm`→`~/.Trash`、`/etc/passwd` 越权拒）；`gui.list_apps` / `gui.list_windows` / `gui.get_desktop_state` 落盘 260KB PNG 且 `/<pathSecret>/shots/accept-shot.png` 200 `no-store`；`skill.list`（真实 `~/.agents/skills` + profile）、`inspector` profile + `request_id` 去重 + `job.wait` 拿 `session_id` + `resume_job_id` 多轮回忆口令 `PINEAPPLE-42` + `worktree=true` 隔离分支 `dg/43c8c9b7d094` + `skill.run`→`job.cancel`；`workflow.run` L4 跑 `phase`+`parallel`+`shell`+`agent(schema=...)` 校验 `{"sum":7}` 并通过 `resume_id` 触发 `cache_hit` 断点续跑 + `workflow.status`/`cancel`；`/<pathSecret>/audit` 错密码 401 → 正确密码 303 `HttpOnly; SameSite=Strict` cookie → 面板实显 workflows/jobs/审计时间线与拒绝标红 |
| 2026-12-01 | 命名隧道切换（my-mac.example.com） | PASS (L2，Gemini 重挂进行中) | 边缘从 ECS 中继 quick tunnel 切换为本机 Cloudflare 命名隧道，固定域名。Cloudflare 资产：API Token 直建隧道 `my-mac`（免 tunnel login 点击）+ CNAME `my-mac→<id>.cfargotunnel.com`(proxied) + ingress `→127.0.0.1:7788` 兜底 404 + token 文件 `~/.cloudflared/my-mac.token`(0600)。网络排查：本机 cloudflared 注册失败根因是路由器透明代理劫持 DNS(fake-IP)+掐 7844 TLS（同 IP 443 TLS 正常、7844 EOF；DoH 拿真实 anycast IP 后 nc 7844 通、openssl 7844 EOF），路由器加 `argotunnel.com`/7844 直连规则后 **QUIC 原生注册 2 条边缘连接**。验收：`/healthz` 200、`/.well-known/oauth-authorization-server` 200 issuer 正确、shots 200 image/png、`/<secret>/mcp` 401 挑战正常；launchd `io.local.dg-tunnel` 常驻（KeepAlive）。Gemini 重挂：新连接器 DCR `POST /register` 201 → `/authorize` 302 → 审批页 200（待 Owner 密码）。ECS 中继全链路退役删除（dg-edge unit/进程、ssh -R 循环、edge-tunnel.sh、edge-tunnel.pid/log）。安全规则（cyber-* Essentially Off + Bot Fight off）因 API Token 无 Filters/Rules 权限待面板手动加，由决定性抓图用例裁决 |
| （待填） | | | |
| 2026-12-01 | Gemini 抓 shots 链接看图（HTTP 链接回传） | 人可看 PASS / Gemini 抓图被 Cloudflare 拦 (L2) | 任务会话追问：给 `https://<tunnel>/<secret>/shots/task-link-1.png`（新盲测图：菜单栏 14:24、标题 link-token.txt、正文 KOI-37434098，均从未在本会话出现），要求不调工具直接打开链接看图。Gemini 依次尝试三条通道全部失败并给出精确诊断：**直接下载 HTTP 403；静态网页读取"无法访问"；浏览器代理打开返回 "Your request was blocked."**（Cloudflare 机器人拦截页，远程浏览器 VM 面板实证"正在导航至 cloudflare.com"）——即 Google 抓取端被 trycloudflare.com 的 Cloudflare bot 防护拦截，非网关问题（同 URL 本机 curl 200 image/png 462KB，人浏览器点开正常）。Gemini 结论与既往一致："若将 PNG 直接上传到对话中，我可以直接读取内容"。可行修复路径：换 example.com 自有域名的命名隧道并在 Cloudflare 面板调低该子域安全等级/关 Bot Fight Mode，再复测 Google 抓取端能否过 |
| 2026-12-01 | Gemini 任务模式（Task）长链 + 图片支持 | 无 11 次上限 PASS / 图片仍丢 (L2) | 新会话切「任务」类型 @My Mac 下发 12 步连续任务：audit 实证 06:20:27→06:22:22 **单轮 12 次工具调用不间断跑完**（device.info→list_apps→list_windows→get_desktop_state→shell.exec→fs.list→skill.list→job.list→launch_app→get_window_state→kill_app→fs.read），**对话模式的 11 次/轮上限在任务模式不存在**；且全程无逐工具审批弹窗（此前点过"始终允许"的授权在任务模式直接生效）。**图片**：第 4 步 get_desktop_state 不带 out_file 直接回图，Gemini 明确自述「未看到图像，该步仅返回尺寸文本 desktop screenshot 1366x887 px，客户端未将实际图像数据传入上下文」，未能读出菜单栏时间（盲测要素）——**丢 ImageContent 是 Cloud MCP 桥接层通病，对话/任务两种模式一致**；它改从第 10 步 get_window_state 的辅助功能树文本里拿到 ZEBRA token（正确路径降级）。另 kill_app 业务拒绝再次实证归属边界：TextEdit 是我方 `open -e` 先启动的，cua-driver 拒杀非自己启动的进程（audit ok=true 但业务拒绝，audit 只看 MCP 层的已知局限）。结论：长工具链任务优先走任务模式，免分批免审批打断；看图仍需 shots 链接或 OCR 旁路 |
| 2026-12-01 | S6-1..S6-5 | PASS (L1+L2) | 截图链接路由：`GET /<pathSecret>/shots/<name>` 免 OAuth 只读 `~/.device-gateway/shots/` 扁平图片（png/jpg，能力=暗路径+不可猜文件名，7 天保留请求时顺带清扫，Cache-Control: no-store）。L1：tests/test_shots.py 8 用例（200+content-type+no-store、未知 404、无/错 secret 404、非图片后缀/隐藏文件/URL 编码穿越拒绝且不泄露内容、超期清扫只删旧文件）；全量 `uv run pytest -q` 196 passed, 2 skipped + ruff 干净。L2 公网实证：launchd kickstart 加载新代码后经隧道 `curl` 200 image/png 402KB（错误 secret 404）。Gemini 端到端：指示其 `gui.get_desktop_state {screenshot_out_file=~/.device-gateway/shots/from-gemini-1.png}` 后 Gemini 正确拼出含 secret 段的完整公网 URL（audit 06:15:49 落盘实证 + curl 200）；其自述「客户端框架未把 MCP InitializeResult.instructions 注入模型上下文」——URL 是从 MCP 端点域名推导的，约定仍生效。附件粘贴旁证：同一截图作为聊天附件时 Gemini 视觉完全正常（正确读出 ZEBRA token/标题/时间），堵点仅在 MCP 工具结果丢图 |
| 2026-12-01 | S2-1..S2-7 | PASS (L1) | M1 自动化：tests/test_shell.py（S2-1/2/3/4，含 ~/.Trash 断言）、tests/test_fs.py + tests/test_m1_integration.py（S2-5/6）、集成测试审计断言（S2-7）；`uv run pytest -q` 147 passed |
| 2026-12-01 | S3-1..S3-7 | PASS (L1) | M2 自动化：tests/test_jobs.py（S3-1/3/4/5 状态机、queued 超限、cancel 杀进程组、重启恢复：exit 文件恢复 done/failed、pid 存活探测、queued 重新排队）、tests/test_m2_integration.py（S3-1/2/3/5 走真实 server + MCP client，网关 kill 重启后 running job 仍 running→done；S3-6 tmp skills 目录 frontmatter+首行回退；S3-7 skill.run 注入 SKILL.md 验证）；S3-6 真实目录 + S3-1 真跑 opencode 见 `-m live`（tests/test_live.py 本机 PASS，6.7s）；`uv run pytest -q` 163 passed, 1 skipped |
| 2026-12-01 | S4-1..S4-4 | PASS (L1) | M3 自动化：tests/test_mounts.py（S4-1 白名单只暴露 fake.alpha、beta/boom 不可见 + description/annotations/inputSchema 透传；S4-2 转发 fake.alpha 原样返回；S4-3 SIGKILL 子进程 pid 后自动退避重启、toolCount 复原，另有 boom 调用中途崩溃用例；S4-4 重启窗口内调用返回 {ok:false,error:"mount fake is restarting",hint} 结构化错误，device.info mounts 反映 connected/restarting/failed/disabled + toolCount）；tests/test_config.py mounts schema 校验；S4-1/2 真挂 cua-driver 见 `-m live`（tests/test_live.py::test_cua_driver_mount_live 本机 PASS 1.4s，gui.list_windows 返回真实窗口列表）；手动演练：kill cua-driver 子进程 1.46s 恢复可调用；`uv run pytest -q` 179 passed, 2 skipped |
| 2026-12-01 | M4 部署（launchd/边缘/status） | PASS (L1) | M4-1 自动化：tests/test_launchd.py（plist golden 断言：Label/KeepAlive/RunAtLoad/ThrottleInterval=10/uv 绝对路径/WorkingDirectory/日志进 DG_HOME/logs/--port 覆盖 + XML 往返一致；install→uninstall 往返用 PATH 注入 fake launchctl 记录调用序列 bootout→bootstrap（重复 install 幂等）、plist 删除、uninstall 幂等；DG_HOME+HOME 全 tmp 隔离，不真加载 launchd）；手动往返：DG_HOME=/tmp/dg-m4x + fake launchctl 下 `dg install-launchd --port 7799`/`uninstall-launchd` 全序列正确且 `plutil -lint` OK；`dg status` 自动化：NOT RUNNING exit 1 + hint、healthz 行、无活 token 时 mounts n/a 注明、完整 OAuth 后复用活 access token 经 MCP device.info 打印 mount `fake connected`；edge-tunnel.sh 自测：bash -n + DRY_RUN 全命令 + 真 ECS 隔离自测（独立 unit dg-edge-selftest/远端 2099/本地 7799）start→journal 取到 trycloudflare URL→--set-base-url 写入 config.jsonc（保留注释）→经公网 `curl https://<random>.trycloudflare.com/healthz` 返回 200 JSON（端到端），自测 unit 已清理；7788 主实例全程未动；`uv run pytest -q` 188 passed, 2 skipped |
| 2026-12-01 | S5-1..S5-6/S5-9 | PASS (L2 真机, Web 端) | 经 gemini.google.com「关联应用→自定义」添加 `https://example-tunnel.trycloudflare.com/<pathSecret>/mcp`：Google 后端 DCR（POST /register 201，client_name "Google"）→ 弹窗 OAuth：/authorize → 网关审批页输 Owner 密码 → POST /approve 302 → Google 同意并继续 → **POST /token 200**（PKCE 交换成功）→「保存自定义应用 My Mac：可执行的操作 25 项」→ 关联成功进自定义应用列表。真机调用（audit JSONL 逐条为证）：S5-3 device.info ok=true 40.6ms，Gemini 答出「设备名 my-mac / macOS 27.2 (arm64)」；S5-4 fs.write 弹「要允许使用 fs.write 吗」确认（允许后 ok=true 7.5ms），`~/demo/gemini-smoke.txt` 真实写入 `hello-from-gemini`；S5-5 shell.exec `sudo ls /` 返回 denied by policy，Gemini 正确转述「被拒绝，命令未被执行」；S5-6 job.start(agent=shell)→job.status 轮询，Gemini 又自发 job.start(agent=codex/opencode, cwd=~/demo)：jobs.db 中 opencode 作业 state=done exit_code=0（codex exit=1 为 codex 自身登录问题）；期间 Gemini 还自主 fs.list/fs.read ~/.device-gateway/config.jsonc 探索。S5-1/S5-2 Desktop 端：DCR/consent 均通，但内嵌 Account Linking WebView 触发 Google passkey 重认证无法无人值守完成（桌面端 WebView 无法用系统浏览器会话），改 Web 端完成全链路，Desktop 待用户手动点一次 passkey。S5-7 gui 工具已在 M3 live CR 验证（gui.list_windows 真实窗口）；S5-8 断线语义未单独测（quick tunnel URL 漂移等价覆盖） |
| 2026-12-01 | M4 真实部署 + URL 漂移重挂 | PASS (L2) | `dg install-launchd` 接管生产实例（launchctl bootstrap gui/1000 io.local.devicegateway，kill 手动进程后 healthz 即恢复，日志进 ~/.device-gateway/logs/）；`scripts/edge-tunnel.sh start --set-base-url` 一键重建边缘：ECS systemd unit dg-edge + Mac ssh -R 保活循环（pid 12345）→ 新 quick tunnel `https://example-tunnel-2.trycloudflare.com`，公网 healthz 200 + /.well-known/oauth-authorization-server 200，publicBaseUrl 自动写入 config.jsonc 并重启 launchd job 生效。URL 漂移验证：旧连接器（example-tunnel-…）失效后在 Gemini 重新「+ 自定义」挂新 URL → 新 origin 完整 OAuth（DCR→approve→POST /token 200）→ 名称冲突改存为 **My Mac**（25 项工具同步）→ 删除旧连接器。新连接器真机调用：连接流程中 Gemini 自发 gui.get_desktop_state/gui.list_windows/fs.list 均 ok；新会话需 `@` 选择关联应用后 device.info ok=true 36ms（audit 03:41:26，Google IP 203.0.113.x 经新隧道）。经验：新会话不自动带连接器工具，须输入框 `@` 手动挂载（或旧会话已挂载） |
| 2026-12-01 | Gemini 丢图绕开：OCR 文本回传盲测 | PASS (L2) | 零网关改动绕开方案落地：`tools/dg-ocr.swift`（Apple Vision OCR，swiftc 编译到 ~/bin/dg-ocr）+ 既有白名单工具两步组合 `gui.get_desktop_state {screenshot_out_file}`（cua-driver 持录屏权限落盘 PNG）→ `shell.exec ~/bin/dg-ocr <file>`（纯文本 stdout）。前提实证：网关 launchd 上下文自身无录屏权限，shell.exec 里直接 `screencapture` 报 "could not create image from display"，必须借道 cua-driver 落盘。Gemini 盲测（token 从未出现在其会话）：正确报出 ZEBRA-1845421602 与窗口标题 screenshot-token.txt。且展示自主纠错：其桌面截图 OCR 只识别到桌面小组件/菜单栏（画面未渲染应用窗口），Gemini 主动改用 gui.list_windows 定位窗口 → gui.get_window_state {screenshot_out_file} 单窗截图 → 再 OCR 成功读出——"截图落盘+OCR"组合已被 agent 当作可替换的感知原语灵活使用。局限：OCR 只回文字不回布局/颜色/图像语义，非文字类视觉信息（图标、颜色状态）仍不可达，彻底解决需 Gemini 连接器支持 ImageContent 或网关侧 VLM 描述 |
| 2026-12-01 | 桌面截图回传链路（盲测） | 网关 PASS / Gemini 不支持图 (L2) | 桌面打开含随机 token（ZEBRA-1845421602）的 TextEdit 后让 Gemini 经连接器截图读 token。**网关侧实证 PASS**：直连 MCP 调 gui.get_desktop_state 返回 content=[image, text]，image 为真 PNG（全尺寸 749KB b64、max_image_dimension=640 时 240KB，mime image/png），mounts.call 透传源 CallToolResult 不丢块。**Gemini 侧 FAIL**：盲测回答"完全看不到截图画面"，其自述收到的完整返回值只有 `{"result": "desktop screenshot 1366x887 px..."}`——与网关 text 块逐字一致，证明 Cloud MCP 桥接层只提取 TextContent、整体丢弃 ImageContent；换 512px 小图复测仍不可见，排除尺寸超限因素。结论：**截图回传是 Gemini 平台限制而非网关缺陷**，任何依赖图像理解的场景（看屏幕内容）在 Gemini Web 连接器上不可用，agent 只能拿到截图元数据文本；图像回传在支持 image content 的 MCP 客户端（opencode/Claude 系）可正常工作。Gemini 侧亮点：能准确自我诊断"ImageContent 在协议转换时被丢弃"。清理：kill_app 关闭 token 窗口（默认 session 与 launch 一致即成功） |
| 2026-12-01 | Gemini 页面内 GUI 长任务（cua-driver 多轮） | PASS (L2) | 下发 8 步长任务：launch_app→cmd+n 新建→run_steps 输入三行→cmd+s 保存面板（get_window_state 观察 + set_value 填文件名 + return 确认）→shell.exec find 定位保存路径→fs.read 验证→追加一行→再 cmd+s→fs.read 再验证→kill_app。audit 全程实证（05:43:48–05:53:55，约 30 次调用），磁盘实证 `~/Library/Mobile Documents/com~apple~TextEdit/Documents/gemini-longtask.rtf` 含全部 4 个标记（Gemini Long Task / via cua-driver / step3 done / appended after save）。跨轮表现：11 次/轮配额用满 2 次，Gemini 均主动停下报告进度，收到"继续"后从断点续跑。亮点：① 保存面板 sheet 处理完全自主（含 TextEdit 默认存 iCloud 且存成 .rtf 的意外，Gemini 自发用 shell.exec find 找到真实路径再 fs.read 验证——跨工具即兴推理）；② 第 8 步 kill_app 被拒：Gemini 中途把 session 从 longtask 换成 lt2，cua-driver 会话隔离拒绝跨 session 杀进程（"standard mode may terminate only a process proven to have been launched by this Cua runtime"），换回 session=longtask 直连调用即成功 SIGKILL——**session 参数是 cua-driver 的进程归属边界，agent 必须全程保持 session 一致**；③ 该拒绝在 audit 记为 ok=true，再次实证 audit.ok 仅反映 MCP 层、业务拒绝不可见（强化 CR 建议）；④ Gemini 最终汇总准确报告"第 8 步被权限策略拒绝"，说明其消费的是工具文本而非仅成功/失败位 |
| 2026-12-01 | Gemini 页面内全工具实测（经连接器） | PASS 25/25 (L2) | 在 gemini.google.com 会话中让 Gemini 经 "My Mac" 连接器逐个真实调用，audit JSONL 逐条实证（Google 流量经 trycloudflare 隧道）：批1 native——shell.exec 03:49:12 / fs.write 03:49:56 / fs.read 03:50:06 / fs.list 03:50:17 / fs.search 03:50:28 / skill.list 03:50:58；批2 jobs——job.start(opencode) 03:52:03 → job.status 03:52:14 → job.output 03:52:27 → job.cancel 03:53:28 → job.list 03:53:38；批3 gui 11 连发——list_apps 03:54:53 / list_windows 03:55:05 / get_desktop_state 03:55:39 / launch_app(TextEdit 打开 tool-test.txt, pid 12345) 03:55:54 / get_window_state 03:56:08 / click(聚焦 AXTextArea s000006f4:1) 03:56:18 / type_text 03:56:34 / press_key 03:56:43 / scroll 03:56:56 / set_value 03:57:07 / run_steps 03:57:20；补轮 gui.kill_app 03:58:31（TextEdit 进程实证消失）。device.info 03:41:26、skill.run 此前已验。全部 ok=true。关键发现：① **Gemini 单轮连续工具调用上限 11 次/轮**，第 12 个工具自动暂停并提示，需追加一轮消息续发（长工具链要分批下指令）；② 每个工具首次调用弹「要允许 Gemini 使用 xxx 吗」，点"始终允许"后同工具不再询问；③ Gemini 会自发给 gui.* 调用附加 session 参数（gemini-test），网关透传正常；④ Gemini 能自行解析 gui 纯文本返回中的 snapshot_id/element_token 并链式使用（click→type_text→set_value 全用同一 token），说明工具描述足以驱动外部 agent |
| 2026-12-01 | 全量 25 工具逐一实测 | PASS 25/25 (L2) | 经 MCP client（Bearer token 直连 127.0.0.1:7788）对 tools/list 全部 25 个工具逐一 call_tool：native 13 全过——device.info/shell.exec(echo)/fs.write→read→list→search(~/demo/tool-test.txt 命中)/job.start(opencode)→status(running)→output→cancel(jobs.db state=cancelled 实证)→list/skill.list/skill.run(example-skill 注入为作业)；gui 12 全过——list_apps(104 apps)/list_windows(20)/get_desktop_state(截图 1366x887)/launch_app(urls=[tool-test.txt] 打开文档窗口)/get_window_state(snapshot+tree)/press_key/scroll/run_steps(1/1 ok)/kill_app(SIGKILL)/click(element_token 聚焦 AXTextArea ✅ + 像素点击需先有截图帧)/type_text(✅ Inserted 20 chars)/set_value(✅ Set AXValue)。踩坑记录：① gui.* 透传返回纯文本非 JSON，snapshot_id 为十六进制样式（s000006d8），解析需 `s[0-9a-f]+`；② 像素 click 必须先 get_window_state 带截图帧，否则 "No screenshot frame"；③ type_text 无焦点文本框时 background 拒绝，先 click element_token 聚焦即可；④ TextEdit 后台 launch 无文档窗口，用 launch_app urls 参数打开文件强制出窗；⑤ job.start agent 仅 claude/codex/opencode（audit 的 ok=true 是 MCP 层，业务 ok:false 需看返回体——03:22 的 agent=shell 实为业务失败，Gemini 自行改用 codex/opencode） |
