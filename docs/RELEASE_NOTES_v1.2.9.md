# Token BI v1.2.9

## Antigravity 额度接入

- 新增本机 Antigravity CLI（`agy`）零配置自动探测与官方额度采集（支持 `agy >= 1.5.22`，Finder / LaunchServices 无 PATH 启动环境自动查找 `~/.local/bin/agy` 等标准路径），完整展示 `Gemini · 5h`、`Gemini · 7d`、`Claude/GPT · 5h`、`Claude/GPT · 7d` 四窗口剩余额度与倒计时。
- 与既有 Codex 接入完全隔离：支持单源或双源并行展示，退出 Codex 账号不影响 Antigravity 展示；未安装或关闭 Antigravity 时主面板自动隐藏该卡片，不产生空白占位。
- 设置页新增 Antigravity 独立开关、刷新频率切换（`每 5 分钟` / `每 10 分钟` / `每 15 分钟` / `仅手动`）、一键重新检测 CLI 与登录引导；支持 SWR 刷新、30 秒手刷冷却、退避重试与断网保缓存。
- 托盘动态内环继续追踪 Codex 剩余额度，悬停 Tooltip 同步展示 Codex 与 Antigravity（Gemini）当前状态，支持未登录 Codex 时单独显示 Antigravity 状态。

## 看板与菜单栏视觉升级

- 菜单栏桌面面板与局域网副屏 Web 看板统一升级为紧凑型多源卡片布局（Clam 风格），支持浅色 / 深色主题、分段配色阈值（正常 / 低额度提示 / 极低告警圆点）与官方 Antigravity 图标资源。
- 副屏 Web 看板延续旧版 Safari / iPhone 5s 横竖屏及桌面多视口自适应策略，单源自动居中、双源并排或堆叠显示，并保持每 15 秒仅读取 Mac 本地缓存、不放大上游请求。
- 公开看板接口严格过滤并脱敏敏感字段，仅透出允许的展示标签与账号脱敏标识；子进程环境最小化并在超时或退出时清理进程组。

## 升级说明

- macOS 11 及以上、Apple Silicon；仍为 ad hoc 签名、未公证，不随包附带 `agy` 二进制，无新增生产依赖。
- 提供 DMG、签名更新归档与版本清单，沿用原 Updater 密钥；在设置中检查并确认更新后，安装并重启生效。
- 保留用户数据与 Token BI 接入状态，不删除或退出 Codex、CLI、Antigravity 及网页账号。
