# dg-ocr — 屏幕文字回传旁路（Gemini 丢图 workaround，备用）

> 状态：二进制 `~/bin/dg-ocr` 已按需移除（2026-12-01）；源码保留备用——命名
> 隧道 + Cloudflare bot 防护调低后 Gemini 可直接抓 shots 链接看图（SMOKE
> 决定性用例验证中），OCR 旁路作为不依赖平台修复的兜底。

Gemini 的 Cloud MCP 连接器会丢弃工具结果里的 `ImageContent` 块（只保留
`TextContent`，见 docs/SMOKE.md 2026-12-01 截图回传盲测）。对"看屏幕内容"类
需求，可用 Apple Vision OCR 把截图转成文本经 `shell.exec` 回传，全程纯文本：

```sh
# 构建（无第三方依赖，仅需 Xcode CLT）
swiftc -O tools/dg-ocr.swift -o ~/bin/dg-ocr
```

agent 侧两步（工具均已白名单，无需网关改动）：

1. `gui.get_desktop_state {"screenshot_out_file": "/tmp/shot.png"}`
   —— cua-driver 持有录屏权限，负责真正抓帧落盘；
   （注意：网关自身 launchd 上下文没有录屏权限，`shell.exec` 里直接
   `screencapture` 会报 `could not create image from display`）
2. `shell.exec {"cmd": "~/bin/dg-ocr /tmp/shot.png"}`
   —— 输出屏幕可见文字，每行一条。

实测：盲测 token（TextEdit 窗口内随机串）经此链路可被 Gemini 正确读出。
