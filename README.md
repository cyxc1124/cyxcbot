<p align="center">
  <img src="web/public/brand-avatar.png" alt="机器草" width="120" />
</p>

<h1 align="center">机器草 cyxcbot</h1>

<p align="center">
  基于 <a href="https://nonebot.dev/">NoneBot2</a> 的 QQ 机器人：B 站动态与直播推送、X 推文监控、多平台链接解析，自带 Web 管理面板。
</p>

<p align="center">
  <a href="https://github.com/cyxc1124/cyxcbot/releases"><img src="https://img.shields.io/github/v/release/cyxc1124/cyxcbot" alt="GitHub release" /></a>
  <a href="https://github.com/cyxc1124/cyxcbot/actions/workflows/build-and-push.yml"><img src="https://github.com/cyxc1124/cyxcbot/actions/workflows/build-and-push.yml/badge.svg?branch=main" alt="Build" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.15-3776AB?logo=python&amp;logoColor=white" alt="Python" /></a>
  <a href="#协议支持"><img src="https://img.shields.io/badge/QQ-OneBot%20V11%20%7C%20%E5%AE%98%E6%96%B9%20Bot-12B7F5" alt="QQ" /></a>
  <a href="https://cyxc1124.github.io/cyxcbot/"><img src="https://img.shields.io/badge/docs-online-2ea44f" alt="Docs" /></a>
</p>

<p align="center">
  <a href="https://cyxc1124.github.io/cyxcbot/">文档</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="https://github.com/cyxc1124/cyxcbot/releases/latest">下载</a> ·
  <a href="https://github.com/cyxc1124/cyxcbot/releases">更新日志</a>
</p>

## 功能

- **B 站动态与直播推送**：新动态、置顶变化、新投稿和开播 / 下播通知，可推送到群聊或私聊；支持多账号扫码登录，查询请求轮换使用。轮询会翻页补齐自上次游标以来的动态。动态网页截图出现明显的重复平铺时，机器人会自动重截一次，仍异常则改发文案和可用原图。直播弹幕连接自动补齐缺失的 buvid3，兼容扫码登录 Cookie 并保留账号身份。见 [动态监控](docs/docs/plugins/dynamic-monitor.md)、[直播监控](docs/docs/plugins/live-monitor.md)、[账号配置](docs/docs/configuration/web-admin-setup.md#4-配置-b-站账号)。
- **X 推文监控**：订阅博主，推送正文和媒体；需要 X API Bearer Token，可选用「系统 → 网络代理」中的代理。见 [X 推文监控](docs/docs/plugins/x-monitor.md)。
- **推送管理**：管理员可在仪表盘查看积压提醒，从「推送管理」查看待发送消息、按条或批量放行、保留或忽略，查看分段回执并中止人工批次。接收范围只读。动态、投稿、置顶、X 推文和开播提醒按首次采集的原订阅范围补发。忽略或退订不影响其他仍待决的原目标。放行默认跳过送达待核实的目标，核实后可明确确认重发。整轮置顶失效后，旧正文不再进入待发送。放行和忽略可以按原命令重试，重放结果标明首次决定，切换待发送和发送记录页面时，中止进度会随当前批次保留。两个协议共用 16 个消息发送名额，单个协议最多占用 15 个。提交后超时或回执不完整时保留待核实状态，不自动换账号重发。多个批次争用发送名额时按批次轮流复核。通过复核后按已就绪顺序等待名额。若再次排队，取得发送名额后还会复核来源。已提交的请求仍可登记回执，停机时为明确回执单独留出写入时间。推送设置可核对数据库保存值与实际生效值。保存结果不明时，同一标签页刷新会恢复上次提交的输入，可重试原请求或先撤销未执行的请求。重载成功前，人工放行保留期间最长的间隔。并发保存后若核实结果与输入相同，无需再确认覆盖。提交后可以返回列表核实或中止批次，超时不会自动重发。重试时可检查原消息清单。其他标签页切换管理员后，旧页面会暂停操作，需核实原账号。勾选后消息状态发生变化时，请重新核对并勾选。只有已接入平台的来源才能进入队列，来源处理器未就绪时不能放行。见[管理页面](docs/docs/web-admin/pages.md)和[接口说明](shared/push/README.md)。
- **链接解析**：[B 站](docs/docs/plugins/link-parser.md)（支持 QQ 小程序、`b23.tv` / `bili2233.cn` 短链，视频可直接发送，多 P 视频回复数字选择分 P）、[抖音](docs/docs/plugins/douyin-link-parser.md)（视频、图集，每部作品最多回传 3 段 Live 图）、[X](docs/docs/plugins/x-link-parser.md) 推文，按会话设置策略。
- **AI 图片检测**：引用一张图片发送触发词（默认 `ai吗？`，可自定义），本地校验 C2PA 凭证、按开关检查 OpenAI 支持的 C2PA 与 SynthID 信号，还可接入多个 OpenAI / Anthropic 兼容视觉模型共同判断；同一图片再次询问时复用保存的结果，可在 Web Admin 查看、修改或删除。见 [AI 图片检测](docs/docs/plugins/ai-image-detector.md)。
- **命令与会话管理**：最新动态与[最新视频](docs/docs/plugins/video-monitor.md)查询、动态图片提取、[状态查询](docs/docs/plugins/status-check.md)、[群聊](docs/docs/plugins/group-guard.md) / [私聊](docs/docs/plugins/private-guard.md)白名单，以及自定义触发词和消息模板。
- **Rust 服务器与群管理**：[RCON 远控](docs/docs/plugins/rust-rcon.md)、[签到积分与积分商城](docs/docs/plugins/rust-player.md)、[群专属头衔](docs/docs/plugins/group-special-title.md)。
- **Web Admin**：在浏览器中管理订阅、账号、权限、模板、运行日志和连接状态；业务配置存入数据库，保存后热更新。见 [Web Admin](docs/docs/web-admin/overview.md)。

直播订阅的房间号只接受由 0–9 组成的正整数。已有前导零的房间号沿用原始写法，同号配置合并轮询。升级会自动整理同号订阅与历史开播回执，请先备份数据库和媒体。

升级前请备份数据库和媒体目录。启动时自动迁移，为推送任务增加自动截止时间，并为每次批准的接收目标增加失败标记。旧计划的这两项可为空。若 SQLite 在加列后中断，重启时会核对列定义并继续迁移。放宽或关闭在线时限不会延长已经批准的截止时间。详见[数据库迁移说明](shared/db/README.md)。推送任务、每段消息的尝试及历史决定写入数据库，恢复时不会把上次运行的任务直接发出。正文不同的历史快照不能互换接收人。清理详细历史时，保留防止再次投递所需的目标决定和首次观测时间。恢复媒体文件前请核对原始内容。官方 QQ 通过统一入口发送的命令回复只等待协议保护间隔，推送任务交接异常时会按回执自动回收至待处理状态。详见[推送恢复规则](shared/push/ARCHITECTURE.md)。

自动投递只使用采集时持续在线的通道。若在入队等待期间断线后重连，旧消息在该通道转入待发送，其他仍在线的通道独立处理。无法确认事件时间时也留待管理员决定。

启动时如果数据库暂时被占用，推送保持离线并自动重试。配置、通道状态和旧批次全部恢复后才会开放投递。恢复期间发现的积压依旧由管理员决定是否放行。若正文送达情况不明，即使群提醒前缀已发送，仍须先核实正文是否收到。

升级后请刷新订阅管理页。使用管理 API 的客户端编辑、删除订阅或刷新 X 用户资料时，须将读取到的 `created_at` 和 `updated_at` 原样作为查询参数传回。版本缺失或过期时会收到 HTTP 409，请重新读取并核对目标。

## 协议支持

OneBot V11 与官方 QQ Bot 可以同时在线：数字 QQ 号 / 群号走 OneBot，官方群聊和私聊（openid）走官方 Bot。

| | OneBot V11 | 官方 QQ Bot |
|---|---|---|
| 接入方式 | 协议端（如 NapCat）反向 WebSocket | Webhook（公网 HTTPS） |
| 命令与链接解析 | ✅ | ✅ |
| 动态 / 直播 / X 推送 | ✅ | ✅（以平台权限和实际回执为准） |
| Rust、群专属头衔、AI 图片检测 | ✅ | — |

## 快速开始

以 Docker Compose 为例，使用 GHCR 预构建镜像：

```bash
git clone https://github.com/cyxc1124/cyxcbot.git
cd cyxcbot/deploy/compose

# 仅首次部署时生成密钥。之后升级保留原值，更换会导致已加密的凭证无法解密
echo "WEB_SECRET_KEY=$(openssl rand -hex 32)" > .env

docker compose up -d
```

启动后：

1. 打开 `http://<主机>:8081`，在 `/setup` 创建管理员。未初始化时任何人都能抢先创建，请尽快完成。
2. 接入 QQ，二选一或同时使用：
   - **OneBot**：在协议端配置反向 WebSocket `ws://<主机>:8080/onebot/v11/ws`。
   - **官方 QQ Bot**：在「系统 → 机器人接入」保存凭证，将公网 HTTPS 的 `/qq/webhook` 转发到 **8080** 端口（不是 8081）。
3. 在「B 站 → 账号」扫码登录并添加订阅；在「会话 → 群组 / 好友」中启用需要响应命令和链接解析的会话。

详细步骤见 [快速开始](docs/docs/getting-started/quick-start.md) 和 [Web Admin 初始化与机器人接入](docs/docs/configuration/web-admin-setup.md)。

### 其他部署方式

| 方式 | 适用场景 | 文档 |
|------|----------|------|
| Docker Compose | 单机 / NAS，使用预构建镜像 | [Docker Compose](docs/docs/getting-started/docker-compose.md) |
| Docker | 从源码构建镜像 | [Docker 部署](docs/docs/getting-started/docker.md) |
| Helm | Kubernetes | [Helm 部署](docs/docs/getting-started/helm.md) |
| Windows 可执行包 | Windows 桌面，无需安装 Python | [Windows 部署](docs/docs/getting-started/windows.md) |
| 源码运行 | 开发与调试 | [本地开发](#本地开发) |

Windows 包在 [Releases](https://github.com/cyxc1124/cyxcbot/releases) 下载 `cyxcbot-windows-<版本>.zip`：解压后将 `env.example` 复制为 `.env` 并填写 `WEB_SECRET_KEY`，运行 `cyxcbot.exe`，再打开 `http://localhost:8081`。

## 配置

订阅、账号、权限、模板等业务配置都在 Web Admin 中管理；环境变量只保留启动级配置：

| 变量 | 说明 |
|------|------|
| `HOST`、`PORT` | 机器人监听地址和端口，供 OneBot 与官方 Webhook 使用（`env.example`：`0.0.0.0`、`8080`） |
| `COMMAND_START`、`COMMAND_SEP` | 命令前缀与分隔符（`env.example`：`["/"]`、`["."]`） |
| `WEB_HOST`、`WEB_PORT` | Web Admin 监听地址和端口（默认 `0.0.0.0`、`8081`） |
| `WEB_ADMIN_ENABLED` | 设为 `false` 可禁用 Web Admin |
| `WEB_SECRET_KEY` | 登录签名与敏感配置加密密钥；使用 Web Admin 时必填，至少 32 个字符 |
| `WEB_PUBLIC_ORIGIN` | 反向代理改写 Host 时，填写浏览器访问的源，如 `https://bot.example.com` |
| `SQLALCHEMY_DATABASE_URL` | 数据库连接串（`env.example`：SQLite `data/cyxcbot.db`）；使用 PostgreSQL 需另装匹配的驱动 |
| `LOG_LEVEL` | 日志级别（默认 `INFO`） |

完整列表见 [`env.example`](env.example) 和 [环境变量](docs/docs/configuration/env-vars.md)。升级前备份数据库和 `.env`，并保留原有 `WEB_SECRET_KEY`。从 1.x 升级见 [2.0 迁移说明](docs/docs/configuration/migration-2.0.md)。

从 v3.3.4 升级到 v3.3.5 时无需新增数据库迁移。此版修复 B 站动态截图重复平铺问题，抖音图集最多尝试下载前 3 段实况视频并逐段发送。源码部署请按下方步骤更新依赖并安装 Chromium 160。bcrypt 5.1.0 已停止支持 Intel Mac。

从 v3.3.3 升级到 v3.3.4 时无需新增数据库迁移。此版修复了 `bili2233.cn` 短链及包含该短链的 QQ 小程序卡片解析。

从 v3.3.2 升级到 v3.3.3 时无需新增数据库迁移。此版包含 Web 管理后台、官方 QQ 适配器、HTTP 客户端及本地 C2PA 校验的依赖更新。

从 v3.3.1 升级到 v3.3.2 时，启动会自动建立 AI 图片检测缓存索引，保留已有检测结果与预览。

从 v3.3.0 升级到 v3.3.1 时，启动会自动迁移原 X 代理并新增 AI 图片检测缓存表。检测缓存默认开启，会保存缩小的预览图与结果；可在 **AI 图片检测 → 检测缓存** 中关闭或调整，原有 OpenAI 密钥继续生效。详见 [AI 图片检测](docs/docs/plugins/ai-image-detector.md)。

## 本地开发

技术栈：NoneBot2（OneBot V11 / 官方 QQ 适配器）、FastAPI、SQLAlchemy + Alembic、React + TypeScript + Tailwind CSS + Vite、Playwright（Chromium）。

需要 **Python 3.15** 和 **Node.js 26 LTS**（26.13.0+，使用 nvm 时在仓库根目录运行 `nvm use`）。依赖请通过仓库的包装脚本安装，它们使用过滤后的 CA 信任库。源码升级到 Playwright 1.66.0 后，请重新运行下面的浏览器安装命令，为动态截图和抖音扫码安装配套的 Chromium 160。

```bash
python3.15 -m venv .venv
./.venv/bin/python scripts/secure_pip.py install -r requirements.txt
./.venv/bin/python scripts/playwright_install.py install --no-shell chromium

cp env.example .env   # 填写 WEB_SECRET_KEY，可用下一行命令生成
./.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"
./.venv/bin/python bot.py

# 另开终端启动前端开发服务器（http://localhost:5173，API 代理到 8081）
cd web && node ../scripts/secure_npm.cjs ci && node ../scripts/secure_npm.cjs run dev
```

- Windows 下创建虚拟环境：`py -3.15 -m venv .venv`。
- 要在 8081 直接使用管理页面，需要先构建 `web/dist`；开发时也可以只用 Vite 开发服务器。
- `bot.py` 启动时会连接数据库并执行迁移，请使用单独的开发数据库。
- 检查与测试见 [测试](docs/docs/development/testing.md)，目录说明见 [项目结构](docs/docs/development/project-structure.md)，文档站本地预览见 [docs/README.md](docs/README.md)。

## 参与贡献

欢迎提交 Issue 和 Pull Request。功能分支通过 PR 合入 `develop`，提交信息使用 `<type>: <中文说明>` 格式，如 `fix(auth): 修复会话过期判断`。维护者发版流程见 [deploy/README.md](deploy/README.md#维护者发布流程)。

## 项目由来

机器草最初只是给我自己看的主播 **嘉穗Miho** 做的 QQ 群推送工具，把 B 站开播和动态更新及时推到群里，方便粉丝第一时间知道。后来 **Dreadload** 说他用的机器人不好用了，我就给他安利了机器草。为了让更多人用起来，从 2.0.0 起做了一次大改版：增加 Windows 可执行包和 Web 管理面板，业务配置从环境变量迁到数据库。完整经过见 [项目介绍](docs/docs/intro.md)。

## 致谢

- **[嘉穗Miho](https://space.bilibili.com/3493119318297082)** — 机器草最初为她和粉丝群而生
- **Dreadload** — 2.0 改版的直接契机；感谢他的反馈与试用
- **[NoneBot2](https://github.com/nonebot/nonebot2)** — 机器人开发框架

### 参考项目

- **[HarukaBot](https://github.com/SK-415/HarukaBot)** — 动态截图功能的灵感来源
- **[biliup](https://github.com/biliup/biliup)** — B 站扫码登录流程参考
- **[blrec](https://github.com/acgnhiki/blrec)** — 直播监控、弹幕 WebSocket、WBI 签名参考
- **[RSSHub](https://github.com/DIYgod/RSSHub)** — 动态 API 请求参数与 dm 校验、WBI 实现参考
- **[douyin-downloader](https://github.com/jiji262/douyin-downloader)** — 抖音链接解析与单视频下载链路移植来源
- **[f2](https://github.com/Johnserf-Seed/f2)** — 抖音 ABogus / msToken 相关实现
- **[Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)** — 抖音 XBogus 签名实现
- **[douyin_parse](https://github.com/DLWangSan/douyin_parse)** — 抖音扫码登录（Playwright）流程参考
- **[webrcon](https://github.com/Facepunch/webrcon)** — Rust RCON WebSocket 协议参考

---

<p align="center">
<sub>Made with ❤️ by <a href="https://github.com/cyxc1124">cyxc1124</a></sub>
</p>
