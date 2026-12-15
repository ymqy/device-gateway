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
| S3-6 | skill.list | 扫 `~/.agents/skills` | 含 example-skill / cua-driver 等 skill |
| S3-7 | skill.run | 跑一个轻量 skill | job 正常完成 |

## S4 挂载（M3）

| ID | 用例 | 步骤 | 预期 |
|---|---|---|---|
| S4-1 | gui 工具展开 | tools/list | 含 `gui.js` 与 `gui.js_reset` |
| S4-2 | 转发正确 | `gui.js` 执行 `nodeRepl.write(...)` 或 `await cua.getState()` | 返回预期文本/状态 |
| S4-3 | 崩溃恢复 | kill `lcu mcp` 子进程 | 退避重启后工具恢复 |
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
| S5-7 | GUI | `@device-gateway 看看当前有哪些窗口` | `gui.js` 被调用并列出窗口 |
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
| YYYY-MM-DD | （示例）S1-1..S7-8 | PASS / FAIL | 可填写 `uv run pytest -q` / 真机联调记录 |
