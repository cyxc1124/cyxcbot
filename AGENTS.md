# AGENTS.md

面向 AI Agent 与协作者的仓库指南。详细用户文档见 [README.md](README.md)、[docs/](docs/)（在线：https://cyxc1124.github.io/cyxcbot/）。

## 项目概览

**机器草（cyxcbot）**：基于 NoneBot2 的 QQ 机器人，支持 OneBot V11 与官方 QQ Bot。Web Admin 使用 FastAPI（`admin/`）和 React + TypeScript + Tailwind（`web/`）；数据库使用 SQLAlchemy + Alembic（`shared/db/`），截图使用 Playwright + Chromium。

入口：`bot.py` → `nonebot.init()` → 加载 `plugins/`、`admin/startup.py` 启动 Web Admin。业务配置走 **Web Admin + 数据库**，环境变量仅保留启动级项。

数据流：Web Admin ↔ `admin/` ↔ `shared/db` ↔ 各 `plugins/` ↔ OneBot 协议端 / 官方 QQ Bot。官方凭证仅存数据库（`official_qq_*`），经 `shared/adapter/official_runtime.py` 热连接；数字 QQ 号走 OneBot，openid 走官方 Bot。`rust_player` / `rust_rcon` / `group_special_title` 仍仅 OneBot。

官方 Bot 默认使用 Webhook（`/qq/webhook`，机器人端口默认 8080）。动态、直播和 X 监控支持官方目标投递；主动能力以 QQ 平台策略及回执为准。动态/直播保存消息快照，X 保存目标和分段进度（重试仍需重新获取推文及媒体）。命令回复走 `send_event_message()`，由 QQ 适配器维护事件回复序号；官方群被动回复最多五次、C2C 四次，解析插件须预先安排媒体和文案预算。

`video_monitor` 仅负责最新视频命令查询，新投稿自动推送在 `dynamic_monitor`；`group_guard` / `private_guard` 控制入站消息，不影响监控主动推送。其余插件职责和用法按需查看对应 `plugins/*/README.md` 或 [插件文档](docs/docs/plugins/)。

## 工作范围与完成条件

- 只读取当前任务需要的代码和文档；下方入口用于按需定位。
- 涉及 Web Admin 页面、布局、组件或样式时，先读 [前端设计规范](web/DESIGN.md) 的「使用顺序」，按路由查看对应参考图。新增或调整界面时沿用同类页面的规范，变更公共视觉规则或页面结构时同步维护设计文档。示意图不定义业务行为，局部修复不扩大为全站改版。
- 完成请求所需的调用方、测试和文档调整，修复本次改动引入的问题，完成相关验证后再交付；未解决的阻塞明确报告。
- **代码变动时必须同步维护 README 和文档**：每次改动都要核对根目录 `README.md`、受影响模块的 `README.md` 及 `docs/` 对应页面，将受影响的功能说明、使用方法、配置、命令、部署步骤与限制在同一次任务中更新完整，不留待后续补写。交付前检查相关示例与链接，文档和实现保持一致才算完成。
- 保留用户已有改动，只改任务相关代码；沿用周边命名、错误处理和接口，不添加未请求的抽象。
- 注释仅解释代码本身无法表达的原因。行为变更按风险补最小回归检查，不以代码行数判断是否需要测试。
- JWT 密钥、Cookie、Token、数据库凭证等不得写入日志或硬编码。

### Admin ↔ Plugin 边界

- **`admin/` 不得直接 `import plugins.*`**（除 `admin/services/monitor_bridge.py`、`onebot_bridge.py` 等桥接模块）。
- Web Admin 查监控状态、触发热重载、读群/好友列表均走上述 bridge。

## 开发与测试

- 使用 **Python 3.15** 与仓库根目录 `.venv/`，勿用系统全局 Python 运行项目。不存在时：`python3.15 -m venv .venv && ./.venv/bin/python scripts/secure_pip.py install -r requirements.txt`；已有环境可用 `./.venv/bin/python --version` 确认版本。
- 按改动影响选择下列检查，不要求每次全跑；格式化仅覆盖本次修改文件。涉及跨模块行为或发版时按影响扩大验证范围。

| 改动 | 验证入口 |
|------|----------|
| Python | `./.venv/bin/ruff check <相关文件>`；`./.venv/bin/ruff format <修改文件>`；`./.venv/bin/pytest tests/<相关测试文件>` |
| 前端行为 | `cd web && node ../scripts/secure_npm.cjs test -- <相关测试文件>`（Vitest）；完整前端测试省略文件参数 |
| 前端构建/类型 | `cd web && node ../scripts/secure_npm.cjs run build` |
| 文档站 | `cd docs && node ../scripts/secure_npm.cjs run build`；普通 Markdown 修改检查内容和链接即可 |

- npm 安装与构建使用 `node ../scripts/secure_npm.cjs <npm 命令>`（在 `web/` 或 `docs/` 中），沿用过滤后的 CA 信任库；项目工具链统一使用 Node.js 26 LTS（26.13.0+，26.x），Playwright 保留官方随包的 Node。
- Python 测试在 `tests/`；前端测试沿用 `web/` 的 Vitest。需要完整 Python 回归时运行 `./.venv/bin/pytest`。
- 本地启动：`./.venv/bin/python bot.py`；前端 `cd web && node ../scripts/secure_npm.cjs run dev`；文档预览 `cd docs && node ../scripts/secure_npm.cjs start`。
- 本地验证使用隔离数据库和测试目标；`bot.py` 会连接配置的数据库并执行迁移，不作为无副作用的检查命令。
- `bot.py` 的 E402 是 `nonebot.init()` 后导入所需，Ruff 已忽略。

## 配置约定

**环境变量**（见 `env.example`）：`HOST`/`PORT`、`COMMAND_START`/`COMMAND_SEP`、`WEB_*`、`WEB_SECRET_KEY`、`SQLALCHEMY_DATABASE_URL`、`LOG_LEVEL` 等启动级配置。

**业务配置**（监控映射、B 站 Cookie、模板、权限等）：存数据库，经 Web Admin 管理。通过 `shared.config.service.get_config_service()` 读取，**不要**新增已弃用环境变量：

- 前缀：`LIVE_MONITOR_*`、`DYNAMIC_MONITOR_*`、`STATUS_CHECK_*`
- 精确：`BILIBILI_COOKIE`、`SUPERUSERS`、`NOTIFY_GROUPS`

**插件读配置的标准模式**：

1. `Config.from_service()` 从 `get_config_service().get_snapshot()` 取快照
2. 需热重载的插件注册 `get_config_service().register_reload_callback(...)`，沿用所改插件的现有模式
3. 超级用户由 `shared/config/nonebot_superusers.py` 从 DB 同步到 NoneBot

数据库迁移在 `shared/db/migrations/`；启动时 `nonebot.init(alembic_startup_check=True)` 经 Alembic **upgrade** 应用（勿用 sync 模式，模型变更失败时可能删表重建）。

**新增改表结构的 migration 时，须在 `shared/db/alembic_repair.py` 的 `infer_alembic_revision()` 登记可唯一识别的表/列特征。** 修改迁移或启动修复时阅读 [数据库迁移说明](shared/db/README.md)；不要改写非空的健康 `alembic_version`，也不要在未确认历史部署迁移完成前删除修复代码。

## 提交与发布

- 仅在用户明确要求时 `git commit`；推送、合并、发版和分支清理在用户已授权的范围内执行，已有授权无需重复确认。修改 Helm 文件不代表获得现网部署授权。
- 提交格式为 `<type>: <中文说明>`，可加范围，例如 `fix(auth): 修复会话过期判断`。保留 `feat`、`fix`、`docs`、`style`、`refactor`、`perf`、`test`、`build`、`ci`、`chore`、`revert` 等 type 前缀。
- **GitHub 是主仓库**。功能分支通过 **GitHub PR** 合入 `develop`，不得直接推 `develop` 或 `main`；PR 合并后再清理对应功能分支。
- **GitLab 暂时仅同步发行 tag**：不再同步 `develop`、`main` 或功能分支，不在 GitLab 创建功能修复 MR。`origin` 的默认推送仅指向 GitHub；发行 tag 通过 `gitlab` 远端显式同步，禁止用 `origin` 双 push URL 顺带推送代码分支。
- 发版在 GitHub 通过 `develop` → `main` 的 PR，合并后才在 `main` 打 annotated tag，并将同一个 tag 分别推送到 `origin` 和 `gitlab`；只改 CI 不打发行 tag。
- 涉及合并、发行 tag 同步、发版或 Helm 变更时阅读 [维护者发布流程](deploy/README.md#维护者发布流程)，保留双端 tag 发布、仓内与仓外 chart 及 Compose 默认镜像的版本同步、现网镜像约定；不得把现网拉取密钥拷回本仓。

### Release 文案

`v*` tag 推送后，`build-windows.yml` 自动创建 GitHub Release，正文是 GitHub 生成的 PR 列表。每个发行版都要补中文手写说明：手写说明放在上方，自动 PR 列表接在后面；标题保持 `vX.Y.Z`。

手写说明模板（`新增`、`变更`、`修复` 没有内容就删掉；`升级`、`制品` 必须保留）：

```markdown
<一句话概述：本版解决什么，哪些用户需要升级>

## 新增
- <用户能感知的新功能，附入口或用法>

## 变更
- <行为、配置、依赖或运行环境要求的变化>

## 修复
- <问题现象和影响范围>

## 升级
- 数据库迁移：无 / 有（启动时自动 upgrade）
- 需手动处理：无 / <破坏性变更及处理方法，如重新登录、移除参数>
- Helm chart `<chart 版本>`，appVersion `X.Y.Z`；Compose 默认镜像 `vX.Y.Z`

## 制品
- GHCR：`ghcr.io/cyxc1124/cyxcbot:vX.Y.Z`
- GitLab Registry：`registry.gitlab.cyxc.club/cyxc1124/cyxcbot:vX.Y.Z`
- Windows：本页附件 `cyxcbot-windows-vX.Y.Z.zip`
```

CI 自动选择的对比起点可能不是上一个版本（如 v2.11.6 从 v2.11.4 开始）。编辑时按版本号取上一个 tag 重新生成 PR 列表，整理后连同手写说明整体替换正文。列表可以删改：删掉发版合并、准备发版、重复或不属于本版的条目，含义不清的标题可以改写（同样遵守下方规则）；保留各条的 PR 链接和末尾的 `Full Changelog`。

```bash
prev=$(git tag -l 'v*' --sort=-v:refname | grep -A1 -Fx vX.Y.Z | sed -n 2p)
gh api repos/cyxc1124/cyxcbot/releases/generate-notes \
  -f tag_name=vX.Y.Z -f previous_tag_name="$prev" --jq .body > /tmp/auto.md
# 整理 /tmp/auto.md；/tmp/notes.md 为手写说明
{ cat /tmp/notes.md; printf '\n\n'; cat /tmp/auto.md; } > /tmp/release.md
gh release edit vX.Y.Z --notes-file /tmp/release.md
```

**可以写**：用户和部署者能感知的功能、行为和修复；升级须知，包括迁移、破坏性变更、配置项，以及 Python、Node 等运行要求；安全修复的影响范围、修复版本和处理建议；QQ 平台等外部限制；公开制品地址和公开文档链接。版本号、数值和界面路径须与该 tag 的代码一致。

**不能写**：

- 密钥、Token、Cookie、拉取凭证、数据库地址，以及非公开的主机名和 IP。
- 现网部署情况：仓外 chart 的路径或内容、副本与升级策略、现网是否已升级、内部执行记录。
- 外部读者无法访问或看不懂的内容：私有仓库、内部 issue 或聊天，以及“仓内/仓外”“本轮”“同步 GitLab 修复”等内部用语。
- 对用户无影响的测试、CI 结果、lint、格式化和重构细节（自动 PR 列表里可以保留）。
- 漏洞利用细节、对后续版本的承诺、占位符（如 `<short-sha>`、TODO）和重复章节。

## 日志规范（NoneBot / loguru）

- 业务日志使用 `from nonebot.log import logger`，不要用 `print` 或另建 stdlib logger；异常用 `logger.opt(exception=True).error(...)`，不要手写 traceback。
- 高频路径使用占位符和 `debug`；周期性监控用 `shared/monitor/check_cycle.py` 的 `CheckCycleLogger` 汇总，避免逐目标 `info`。
- Cookie、Token、密码只记录是否配置或计数；启动/诊断脱敏沿用 `mask_database_url()` 与 `bot.py` 的 `_format_env_value()`。
- 修改日志管道、第三方桥接或级别过滤时阅读 [日志文档](docs/docs/configuration/logging.md)。保留终端、Web、磁盘的独立过滤行为，勿重复挂载 Uvicorn handler。

## 常见修改入口

| 任务 | 位置 |
|------|------|
| 新增/改监控逻辑 | `plugins/<name>/` |
| 监控公共骨架（分散/批量/手动检查、generation 防过期、后台投递任务） | `shared/monitor/base.py`（动态/直播/X 共用，改一处即可） |
| 共享 DB 模型 | `shared/db/models.py` + 新 migration |
| 运行时配置读写 | `shared/config/service.py` |
| 消息模板默认值 | `shared/config/message_templates.py` |
| 链接解析策略 | `shared/config/link_parser_policy.py` |
| 群/好友/状态查询策略 | `shared/group_policy.py`、`private_policy.py`、`status_check_policy.py` |
| 通知发送 | `shared/notify/delivery.py`；双栈投递见 `shared/adapter/outbound.py` |
| 官方 QQ Bot | `shared/adapter/`（凭证热连接 `official_runtime.py`） |
| B 站扫码登录 | `shared/bilibili/qrcode_login.py` |
| Cookie 加密 | `shared/security/crypto.py` |
| Admin↔监控桥接 | `admin/services/monitor_bridge.py` |
| Admin↔OneBot 桥接 | `admin/services/onebot_bridge.py` |
| Web API | `admin/api/v1/` |
| B 站 HTTP 封装 | `utils/bilibili_api/` |
| X HTTP 封装 | `utils/x_api/` |
| 视觉模型 HTTP 封装（AI 图片检测） | `utils/vision_api/` |
| AI 图片检测结果缓存（按图片 SHA-256 复用、Web Admin 修改与删除） | `plugins/ai_image_detector/cache.py`；管理接口 `admin/api/v1/ai_image_cache.py` |
| 出站代理（多代理存储与校验、各功能按 id 选用） | `shared/config/proxies.py`；管理接口 `admin/api/v1/proxies.py` |
| 截图 | `utils/screenshot/` |
| 前端页面 | `web/src/pages/` |
| Helm（仓内） | `deploy/helm/` |
| Helm（现网，发版改版本） | `../helm-chart/cyxcbot-chart`（相对本仓根；镜像 `registry.gitlab.cyxc.club/cyxc1124/cyxcbot`，勿提交密钥） |

插件细节见各 `plugins/*/README.md`；前端见 [web/README.md](web/README.md)；部署见 [deploy/README.md](deploy/README.md)。
