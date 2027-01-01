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

OneBot 心跳明确报告账号离线或不可用时，该实例暂停推送。最后一个可用实例离线后，即使 WebSocket 保持连接，恢复时也会重新区分积压和新消息。机器草或某个 QQ 通道恢复后，B 站普通动态和新视频投稿的历史消息只进入待发送队列。持续在线时可以单独配置发送时限。离线置顶变更只保留最新有效提醒，放行前重新核实。复核时查到的更早发布时间也适用于还在翻页的同号普通动态或投稿。轮询确认取消或更换置顶后，等待写入数据库期间也会停止旧提醒的新投递。即使保存轮次时写入回滚，当前推送平台实例也会阻止旧批准用于同号重置顶。首次订阅只建立基准，主动查询仍直接回复发起人。升级请同时保留数据库、`data/pending_media/` 和 `data/push_media/`。

- **B 站动态与直播推送**：新动态、置顶变化、新投稿和开播 / 下播通知，可推送到群聊或私聊；支持多账号扫码登录，查询请求轮换使用。轮询会翻页补齐自上次游标以来的动态。每页解析完成后，先记住所有新帖的首次正文和订阅身份。即使同页旧帖核对或置顶轮换中断，当前推送平台也会按原快照重试。同一动态或投稿补到更早的可信发布时间时，尚未提交的消息会排除发布后才订阅的目标。自动任务也会按通道重新判断离线区间和在线时限，超出范围的消息留待人工放行。动态网页截图出现明显的重复平铺时，机器人会自动重截一次，仍异常则改发文案和可用原图。直播弹幕连接自动补齐缺失的 buvid3，兼容扫码登录 Cookie 并保留账号身份。见 [动态监控](docs/docs/plugins/dynamic-monitor.md)、[直播监控](docs/docs/plugins/live-monitor.md)、[账号配置](docs/docs/configuration/web-admin-setup.md#4-配置-b-站账号)。
- **X 推文监控**：首次订阅只建立基准，后续按原始发布时间及各通道恢复时间判断。后台归档会为新帖和人工放行预留媒体下载名额。补全旧记录时核对作者数字 ID。离线推文进入「推送管理 → 待发送」，可展开已保存的全文。即使原帖被删除，仍可放行保存的内容。缺失媒体会提示，新增或重新加入的目标不收旧帖。OneBot 视频使用共享目录，留空时为 `data/tmp/`，请确保协议端能读取同一路径。未配置 X API Bearer Token 时，监控提示一次并暂停轮询，在「X → 账号与代理」中配置后自动恢复。可选用「系统 → 网络代理」中的代理。若监控会话未生效，点击「X → 账号与代理」中的「重新应用」，按服务器最新保存的设置重试。见 [X 推文监控](docs/docs/plugins/x-monitor.md)。
- **链接解析**：[B 站](docs/docs/plugins/link-parser.md)（支持 QQ 小程序、`b23.tv` / `bili2233.cn` 短链，视频可直接发送，多 P 视频回复数字选择分 P）、[抖音](docs/docs/plugins/douyin-link-parser.md)（视频、图集，每部作品最多回传 3 段 Live 图）、[X](docs/docs/plugins/x-link-parser.md) 推文，按会话设置策略。B 站视频发送结束后只清理本次下载的文件，保留共享目录和其他文件。
- **AI 图片检测**：引用一张图片发送触发词（默认 `ai吗？`，可自定义），本地校验 C2PA 凭证、按开关检查 OpenAI 支持的 C2PA 与 SynthID 信号，还可接入多个 OpenAI / Anthropic 兼容视觉模型共同判断；同一图片再次询问时复用保存的结果，可在 Web Admin 查看、修改或删除。见 [AI 图片检测](docs/docs/plugins/ai-image-detector.md)。
- **命令与会话管理**：最新动态与[最新视频](docs/docs/plugins/video-monitor.md)查询、动态图片提取、[状态查询](docs/docs/plugins/status-check.md)、[群聊](docs/docs/plugins/group-guard.md) / [私聊](docs/docs/plugins/private-guard.md)白名单，以及自定义触发词和消息模板。
- **Rust 服务器与群管理**：[RCON 远控](docs/docs/plugins/rust-rcon.md)、[签到积分与积分商城](docs/docs/plugins/rust-player.md)、[群专属头衔](docs/docs/plugins/group-special-title.md)。商城按机器人、群和原消息编号记录兑换，重复收到同一条消息不会再次扣款或发货。发货结果不明确时，请按[兑换记录核对步骤](docs/docs/plugins/rust-player.md#核对兑换记录)处理。
- **Web Admin**：在浏览器中管理订阅、账号、权限、模板、运行日志和连接状态；业务配置存入数据库，保存后热更新。见 [Web Admin](docs/docs/web-admin/overview.md)。管理员可从仪表盘的积压提醒进入[推送管理](docs/docs/web-admin/pages.md#推送管理)，在「待发送」选择放行、保留或忽略，在「发送记录」核对回执，在「推送设置」调整间隔与时限。仅处理已接入统一队列的来源。放行或忽略超时后，同一管理员可在原标签页按消息编号核实原命令。另见[推送管理接口](docs/docs/development/push-admin.md)。

直播订阅的房间号只接受由 0–9 组成的正整数。已有前导零的房间号沿用原始写法，同号配置合并轮询。B 站确认短号与真实房间号属于同一场直播时，同一群或好友只接收一次开播和一次下播提醒。升级会自动整理同号订阅与历史开播回执，兼容旧版按群或好友保存的开播成功名单。旧开播提醒中，个别目标的回执不明不会影响其他符合条件的目标进入待发送列表。请先备份数据库和媒体。

更换或移除 B 站首账号后，直播监控会断开旧弹幕连接。新连接建立失败时继续使用 API 轮询，不再用旧账号重连。动态链接的网页截图也会跟随当前首账号，没有账号时使用匿名身份。

升级前请备份数据库和媒体目录。启动迁移会为推送计划增加终止拒绝标记，以便目标退订后仍能正确统计已交接请求的拒收结果。旧记录缺少的结果不追溯推断。若曾手工修改推送计划表，升级前请在副本确认不存在阻止重复写入拒绝标记的唯一索引或限制其取值的检查约束。

直播开播和下播也由「推送管理」处理。首次订阅只记录当前状态。恢复后仍在播的未发提醒等管理员放行，已经错过的整场直播不重放。下播只通知已收到同场开播且仍连续订阅的目标。放行前重新核实场次和开播回执。发现更新场次时，旧场开播和下播提醒一起失效，重启后也不会重放。首次查房失败后，已有订阅仍会按实际开播时间和通道恢复时间判断。可用 `/直播状态 房间号` 查询未订阅房间。

动态和直播在采集前固定接收范围，采集期间热重载只会剔除退订者。动态和直播重启时也会核对订阅变更。旧名单中带前导零的数字地址按同一号码恢复，群和私聊分别处理。直播在生成卡片前就保存本次名单和采集时间，准备中断后仍可核对原订阅。保存直播轮询状态时，保留同一场次已有的送达记录。新场次独立判断。恢复旧快照时，加载时间和来源不明的创建时间不能证明新订阅有资格接收历史消息。旧记录不会因改变入队原因获得新的接收资格。同一地址存在冲突的分段记录时需先核实。推送任务、每段消息的尝试及历史决定写入数据库，恢复时不会把上次运行的任务直接发出。正文不同的历史快照不能互换接收人。清理详细历史时，保留防止再次投递所需的目标决定和首次观测时间。恢复媒体文件前请核对原始内容。

官方 QQ 明确限流时，统一平台同一段的自动重试绑定原账号。该账号离线时停止本次尝试，也不会继续用它刷新登录状态。旧监控仅在本次发送调用中保留绑定。通过统一入口发送的命令回复只等待协议保护间隔，推送任务交接异常时会按回执自动回收至待处理状态。本次升级兼容已经保存的旧计划。结算按批准时的成员及当批回执计数，旧消息的补录不会变成新批次的发送记录。升级和回退均需同时核对数据库、媒体和应用版本。慢写入时，已确认的回执有独立的保存和核对时间。存储长期不可用时仍需人工核对。

统一推送平台在协议交接前重查来源、原接收资格和连接，按目标共享自动与人工发送间隔。普通动态和投稿按补正后的可信时间筛选和排序。队列中缺少发布时间的消息按发现时间参与筛选、排序和补发。OneBot 人工补发遇普通临时失败时保留待发送，等待管理员再次放行。确认取消置顶或来源失效后，同一轮各通道都停止新投递。已经交接的请求仍会保存实际回执。中止命令或同轮失效正在提交时，相关任务会等到操作提交或回滚后再确定最终结果。官方 QQ 在鉴权、上传和正文提交阶段遇到明确频控时，同一分段不会改用其他账号。B 站普通动态、新投稿和置顶变更已接入统一队列。各类提醒的恢复条件见对应插件说明。官方 QQ 已提交但送达不明时，旧路径停止自动重发，需人工核对。统一平台单独记录待核实状态。管理员可在概览查看积压提醒，并在「推送管理」中决定哪些历史消息需要补发、何时补发或是否忽略。详见[推送恢复规则](shared/push/ARCHITECTURE.md)。

启动时如果数据库暂时被占用，推送保持离线并自动重试。投递前读取计划或恢复发送间隔遇到 SQLite 短暂锁定时，会有限次重试读取，不会因此重复发送消息。配置、通道状态和旧批次全部恢复后才会开放投递。恢复期间发现的积压依旧由管理员决定是否放行。动态和直播逐个保存目标结果。重启时，未能确定投递结果的目标需先核实，其他目标仍可继续处理。同一场直播按房间、开播或下播和接收人核对记录。即使旧房间号带前导零、原配置已删除，已止发的地址也不会再次收到该提醒。主动推送只按实际协议回执判断送达，钩子模拟的返回值不会替代回执。旧快照的末段进度和 X 的停止重试标记都不能单独证明送达。官方 QQ 拒绝链接后，主动推送只有在去掉链接仍有正文时才会重试。若正文送达情况不明，即使群提醒前缀已发送，仍须先核实正文是否收到。

在 Web Admin 提交表单时，若必填项为空、长度不符或数值越界，页面会在对应字段下方显示提示并聚焦第一处错误。修正后可直接重新提交。

Web Admin 的手动保存区会标出「有未保存修改」。可在长表单底部保存或放弃当前修改，保存失败时保留输入和错误提示。离开页面前仍会确认。即时开关单独显示保存结果。返回列表时会恢复本次登录中使用的筛选、页码和位置。详见[未保存的修改](docs/docs/web-admin/pages.md#未保存的修改)。

权限和订阅参数按改动字段保存。切换设置页后，前一页的读取结果不会覆盖新草稿。推送列表的筛选条件尚未应用时，先点击「筛选」或「恢复原条件」再操作消息。降低检测缓存上限可能清理记录时，需先处理尚未保存的回复。详见[保存与重试](docs/docs/web-admin/pages.md#保存与重试)。

在 Web Admin 的 B 站动态、直播或 X 推文订阅列表和详情中都可点击「删除」。在弹框中核对 UP 主 UID、直播间房间号或 X 用户名及推送范围后，点击「确认删除」。

清除检测密钥、恢复默认、批量关闭，以及调低检测缓存上限会清理记录时，Web Admin 会先显示站内确认框。普通单项开关沿用原有操作方式。详见[操作确认](docs/docs/web-admin/pages.md#操作确认)。

群消息和好友消息在搜索时只批量调整匹配的会话。清除搜索后才能操作全部。Rust 远控权限批量保存部分失败时，可单独重试失败项。订阅保存成功后若刷新失败，重试只重新读取数据。详见[保存与重试](docs/docs/web-admin/pages.md#保存与重试)。

升级后请刷新订阅管理页。使用管理 API 的客户端编辑、删除订阅或刷新 X 用户资料时，须将读取到的 `created_at` 和 `updated_at` 原样作为查询参数传回。版本缺失或过期时会收到 HTTP 409，请重新读取并核对目标。

打开 X 推文订阅列表时，后台仅为读取后未变更的订阅补齐缺失资料。若查询期间编辑或重建了订阅，旧查询结果会被丢弃。

## 协议支持

OneBot V11 与官方 QQ Bot 可以同时在线：数字 QQ 号 / 群号走 OneBot，官方群聊和私聊（openid）走官方 Bot。

切换或清除官方 QQ 凭证后，旧账号尚未完成的首次 Webhook 回调不会使其重新上线。使用 Webhook 时，新账号收到首个有效事件后才可参与推送。详见[接入配置](docs/docs/configuration/web-admin-setup.md)。

| | OneBot V11 | 官方 QQ Bot |
|---|---|---|
| 接入方式 | 协议端（如 NapCat）反向 WebSocket | Webhook（公网 HTTPS） |
| 命令与链接解析 | ✅ | ✅ |
| 动态 / 直播 / X 推送 | ✅ | ✅（以平台权限和实际回执为准） |
| Rust、群专属头衔、AI 图片检测 | ✅ | — |

启用 OneBot 群远控后，可以保留默认的 `status` 命令。发送 `@机器人 rcon1 status` 只查询对应的 Rust 服务器，单独发送 `status` 仍按机器人的状态查询权限处理。详见 [RCON 远控](docs/docs/plugins/rust-rcon.md)。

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
3. 在「B 站 → 账号」扫码登录并添加订阅。在「会话 → 群组 / 好友」中启用需要响应命令和链接解析的会话。列表完整时，逐项开启当前列表中所有会话会切换到「全部启用」，之后新增的会话也会自动启用。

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
| `WEB_HOST`、`WEB_PORT` | Web Admin 监听地址和端口（默认 `0.0.0.0`、`8081`）。成功监听后才记录面板已启动。端口被占用时面板启动失败，机器人继续运行 |
| `WEB_ADMIN_ENABLED` | 设为 `false` 可禁用 Web Admin 及其日志广播和历史缓冲 |
| `WEB_SECRET_KEY` | 登录签名与敏感配置加密密钥；使用 Web Admin 时必填，至少 32 个字符 |
| `WEB_PUBLIC_ORIGIN` | 反向代理改写 Host 时，填写浏览器访问的源，如 `https://bot.example.com` |
| `SQLALCHEMY_DATABASE_URL` | 数据库连接串（`env.example`：SQLite `data/cyxcbot.db`）；使用 PostgreSQL 需另装匹配的驱动 |
| `LOG_LEVEL` | 终端默认级别为 `INFO`。启动时优先读取已保存的终端和文件级别，Docker 构建信息也遵循输出门槛。Matcher 调度记录为 `DEBUG`，常规入站事件省略正文。详见[日志配置](docs/docs/configuration/logging.md) |

完整列表见 [`env.example`](env.example) 和 [环境变量](docs/docs/configuration/env-vars.md)。升级前备份数据库和 `.env`，并保留原有 `WEB_SECRET_KEY`。从 1.x 升级见 [2.0 迁移说明](docs/docs/configuration/migration-2.0.md)。

本分支启动时自动升级 B 站动态游标和置顶编号的存储。PostgreSQL 将两列扩展到 64 位，SQLite 沿用原表。首次升级还会为推送历史建立索引，加快队列清理。历史记录较多时请为建索引预留时间和磁盘空间。已预建同名索引时请先核对[索引定义和可用状态](shared/db/README.md#推送历史清理索引)。升级和回退前请阅读[数据库迁移说明](shared/db/README.md#调度库和草稿库升级)。

从 v3.3.4 升级到 v3.3.5 时无需新增数据库迁移。此版修复 B 站动态截图重复平铺问题，抖音图集最多尝试下载前 3 段实况视频并逐段发送。源码部署请按下方步骤更新依赖并安装 Chromium 160。bcrypt 5.1.0 已停止支持 Intel Mac。

从 v3.3.3 升级到 v3.3.4 时无需新增数据库迁移。此版修复了 `bili2233.cn` 短链及包含该短链的 QQ 小程序卡片解析。

从 v3.3.2 升级到 v3.3.3 时无需新增数据库迁移。此版包含 Web 管理后台、官方 QQ 适配器、HTTP 客户端及本地 C2PA 校验的依赖更新。

从 v3.3.1 升级到 v3.3.2 时，启动会自动建立 AI 图片检测缓存索引，保留已有检测结果与预览。

从 v3.3.0 升级到 v3.3.1 时，启动会自动迁移原 X 代理并新增 AI 图片检测缓存表。检测缓存默认开启，会保存缩小的预览图与结果；可在 **AI 图片检测 → 检测缓存** 中关闭或调整，原有 OpenAI 密钥继续生效。详见 [AI 图片检测](docs/docs/plugins/ai-image-detector.md)。

## 本地开发

技术栈：NoneBot2（OneBot V11 / 官方 QQ 适配器）、FastAPI、SQLAlchemy + Alembic、React + TypeScript + Tailwind CSS + Vite、Playwright（Chromium）。

需要 **Python 3.15** 和 **Node.js 26 LTS**（26.13.0+，使用 nvm 时在仓库根目录运行 `nvm use`）。依赖请通过仓库的包装脚本安装，它们使用过滤后的 CA 信任库。

动态截图和抖音扫码使用 Playwright 1.66.1 配套的 Chromium 161。已有源码环境升级时，即使已安装 Chromium 160，也请依次运行下方的依赖和浏览器安装命令，然后重启机器人。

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
- 在开发测试机的隔离副本中运行 `bash scripts/test-dev.sh` 可依次执行 pytest 和 Vitest。CI 执行[日志规范检查](docs/docs/development/testing.md#代码检查)、Ruff、CodeQL 和构建。按文件验证、[日志测试隔离](docs/docs/development/testing.md#日志测试隔离)及环境准备见 [测试](docs/docs/development/testing.md)。
- 目录说明见 [项目结构](docs/docs/development/project-structure.md)，文档站本地预览见 [docs/README.md](docs/README.md)。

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
