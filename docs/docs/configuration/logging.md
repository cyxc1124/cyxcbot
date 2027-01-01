---
sidebar_position: 4
---

# 日志

机器草（cyxcbot）使用 NoneBot 内置的 loguru 管道。同一条日志流可同时输出到 **终端**、**Web 管理面板** 与 **磁盘文件**，三者级别与保留策略各自独立。

## 输出通道

| 通道 | 用途 | 保留 | 级别控制 |
|------|------|------|----------|
| 终端 stdout | 本地 / `docker compose logs` 实时查看 | 不保留 | Web 保存值；未保存时用 `LOG_LEVEL` |
| Web `/logs` | 浏览器实时浏览 | `INFO`+、`DEBUG` 各最多 **2000** 条 | 服务端缓冲 `DEBUG`+；页面默认筛选 **INFO**+ |
| 磁盘文件 | 排障、跨重启追溯 | 默认 **7 天**（可配置） | Web 保存值；未保存时用 `LOG_FILE_LEVEL`（默认同 `LOG_LEVEL`） |

```
插件 / 第三方库
    → nonebot.log.logger (loguru)
        ├─ 终端（独立的运行时级别）
        ├─ Web 广播 sink → /logs SSE（固定 DEBUG+，环形缓冲）
        └─ 文件 sink → data/logs/（可禁用）
```

Uvicorn（Web Admin）的服务级日志（启动、错误）经同一管道汇入；HTTP **access** 日志默认关闭，不会刷屏 Web `/logs`。

机器人收到消息时，常规事件日志只在终端或文件的 `TRACE` 级别留下接收标记，省略消息正文。排查命令匹配时，可单独把终端或文件级别调至 `DEBUG`，查看 Matcher 开始和结束的调度记录。Web 面板过滤这些调度记录。

已识别的 OneBot 和官方 QQ 事件解析错误保留错误摘要，省略原始数据包和校验输入。WebSocket 正向连接日志省略目标地址。Uvicorn 反向连接记录保留请求路径及连接状态，省略查询参数。握手头和消息帧的逐条调试输出也会过滤。其他服务诊断仍按级别输出。

官方 QQ 网关连接任务启动后仍需完成鉴权和连接。身份查询或鉴权失败时，按日志中的阶段和错误类型排查。已识别的网关与鉴权错误会省略响应原文和异常链。

## 环境变量

完整列表见 [环境变量](./env-vars#日志)。

重启时，程序借用启动检查的数据库连接，仅读取 `log_level` 和 `log_file_level`。可读取的保存值在加载插件和打印配置摘要前即生效。终端和文件各自回退，某个通道未保存或值无效时，使用该通道的环境默认值。新库、缺表或暂时无法读取配置时也按环境默认值启动。完整配置载入后再应用数据库中的最新值。

Docker 入口把构建信息和监听端口交由程序统一记录。终端在框架初始化期间仍有下述脱敏限制，Web 和文件从各自启用时开始接收，不补写此前的日志。数据库迁移工具的进度条等第三方命令行输出不属于应用日志。

`nonebot.init()` 期间，终端临时采用至少 `INFO` 的门槛，以免框架输出完整配置。更高的启动门槛仍然有效。初始化结束后，终端恢复配置级别，项目继续输出脱敏的配置摘要。数据库地址会省略查询参数和片段。若无法可靠区分参数与登录凭据，仅记录已设置。插件再次读取 `.env` 时，跳过 NoneBot 配置解析器中包含原值的 TRACE。

`LOG_LEVEL` 和 `LOG_FILE_LEVEL` 是各通道尚未在 Web 保存时的默认值。进入 Web Admin → 运行日志 → **显示选项 → 输出级别**，可分别点击终端与文件级别，点击即保存并立即生效，重启后保留；保存值优先于环境变量。两者支持 `TRACE`、`DEBUG`、`INFO`、`SUCCESS`、`WARNING`、`ERROR`、`CRITICAL`。修改终端级别不会同时修改文件级别。

Uvicorn 的服务日志从 `DEBUG` 开始采集，最终由终端、文件和 Web 各自筛选。调低某个输出级别后，无需重启即可查看后续的服务诊断。HTTP 访问日志和 ASGI 消息追踪保持关闭。

当应用通过 ASGI 报告启动或关停失败时，终端、文件和 Web 只记录失败摘要。若框架仍在处理异常，摘要包含异常类型和可用的源文件名、行号，省略原始异常文本、完整路径和堆栈。端口绑定等其他 Uvicorn 诊断仍按原级别记录。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `LOG_LEVEL` | `INFO` | **终端**的初始最低输出级别 |
| `LOG_FILE_ENABLED` | `true` | `false` 禁用磁盘日志 |
| `LOG_FILE_PATH` | `data/logs/cyxcbot.log` | 路径**模板**（见下文文件名规则） |
| `LOG_FILE_LEVEL` | 同 `LOG_LEVEL` | 写入文件的初始最低级别 |
| `LOG_FILE_ROTATION` | `10 MB` | 单次运行内 active 文件切分条件（支持 loguru 大小/时间，如 `50 MB`、`1 day`） |
| `LOG_FILE_RETENTION` | `7 days` | 过期日志保留时长，支持 `7 days`、`30d` 和 `1 month` 等 Loguru 正时长 |

示例（`.env`）：

```bash
LOG_LEVEL=INFO
LOG_FILE_ENABLED=true
LOG_FILE_PATH=data/logs/cyxcbot.log
# LOG_FILE_LEVEL=DEBUG      # 需要更详细的磁盘日志时单独打开
# LOG_FILE_ROTATION=10 MB
# LOG_FILE_RETENTION=30 days
```

官方 QQ 已知拒收由共享发送层按业务码记录一次。用户拒收或被动回复额度耗尽时，命令不再追加通用失败提示。日志、可打印的异常和队列错误信息省略平台原始文案，重试与回执判定仍依照业务码和投递进度。直播与视频查询分开记录查询错误和回复错误。对于未识别的官方回复错误，保留可用的 HTTP 状态、数字业务码和异常类型，不把错误原文回发到群里。

## 磁盘日志

默认启用。日志目录为 `data/logs/`，与 SQLite 数据库同属 `data/`，Docker Compose / Helm 挂载 `data/` 卷后**重启仍会保留**。

### 每次启动新建文件

`LOG_FILE_PATH` 是模板，进程每次启动会写入新文件：

```text
data/logs/cyxcbot.2026-06-26_14-30-52.123.log
```

格式：`{stem}.{YYYY-MM-DD_HH-MM-SS.mmm}.log`

固定目录下还可以使用含一个 Loguru 时间字段的文件名，例如 `audit-{time:YYYY-MM-DD}.log` 或无扩展名的 `audit-{time}`。切分时，程序识别 `{time}` 以及 `YYYY-MM-DD`、`YYYYMMDD`、`YYYY-MM-DD_HH-mm-ss`、`YYYY-MM-DD_HH-mm-ss_SSSSSS` 四种指定格式。日期变化时 Loguru 可能直接保留原名。只要文件名含本次启动的完整会话时间戳，同一保留时长也适用于这些旧片段。

时间字段放在目录名中、使用多个字段或采用其他格式时，无法可靠识别的文件会保留。启动清理不追溯已展开时间字段的历史会话。需要跨重启自动清理时，请使用默认路径或其他固定文件名。

若仍存在旧版 plain `cyxcbot.log`（无时间戳），首次启动时会自动改名为 `cyxcbot.archived-2026-06-26_14-30-52.123.log`。

### 单次运行内切分（10 MB）

同一次运行中，active 文件超过 `LOG_FILE_ROTATION` 时由 loguru 切分：

| 角色 | 文件名示例 |
|------|------------|
| 当前写入 | `cyxcbot.2026-06-26_14-30-52.123.log` |
| 切分归档 | `cyxcbot.2026-06-26_14-30-52.123.2026-06-26_15-00-00_182160.log` |

切分后继续写入同名 active 文件。会话内切出的旧片段也受 `LOG_FILE_RETENTION` 约束。

推送队列巡检每 3 秒重试。已到期且没有本地执行权的批次由巡检按回执租约处理，不会每轮再启动定时器重复回收和告警。单批次回收失败会继续检查其他批次。故障持续时按分钟汇总，直至整轮检查及回收全部成功才记录恢复。

### 过期清理

启动和运行中切分都使用同一个保留时长，按文件最后修改时间计算。`30d` 和 `30 days` 都保留 30 天。`1 month` 使用 Loguru 的固定时长（30 天 10 小时）。

- 启动时，成功注册文件日志后才归档旧版文件、清理本程序的过期会话和归档。清理失败会按错误类型和数量汇总一条 `WARNING`，其余文件继续处理。
- 运行中切分时，仅清理当前会话生成的过期片段。单个文件删除失败不影响当前日志写入或其他文件清理。终端和 Web 按各自级别接收清理失败的 `WARNING`，每 60 秒最多一次。
- 启动和切分都会跳过符号链接、手工备份及其他日志（如 `cyxcbot.access.log`）。无扩展名的路径模板也支持按保留时长清理。

`LOG_FILE_RETENTION`、`LOG_FILE_ROTATION` 填写无效值，或切分大小、时长不为正时，本次启动跳过文件日志，保留原有文件，并尝试记录 `WARNING`。修正配置后重启。未填写或留空时仍使用默认值。

推送恢复日志中的已中止批次和回到待发送的消息数，在对应数据库事务成功提交后才会出现。回滚或提交失败不打印这条成功记录。

### 日志写入失败

文件或 Web 日志无法入队、写入失败时，其他可用通道按各自级别接收一条 `WARNING`。持续失败时每个通道每分钟最多汇总一次，下一条普通记录写入成功后报告一次 `INFO` 恢复。诊断仅包含通道、异常类别和失败次数，不向标准错误输出原始记录。失败期间未写入的记录不会补写。

日志排队前仅保留输出所需的字段。插件提供的额外对象和局部异常类型无需支持序列化，文件仍保留格式化的调用栈，Web 仍使用安全摘要。

### 查看文件日志

文件保留异常类型、异常消息和调用栈，关闭 Loguru 的局部变量展开（`diagnose=False`）。异常消息本身仍可能包含业务数据，分享日志前请检查并脱敏。

```bash
# 本地
tail -f data/logs/cyxcbot.*.log

# Docker Compose（数据在宿主机 ./data）
tail -f deploy/compose/data/logs/cyxcbot.*.log

# 容器标准输出（与磁盘文件无关）
docker compose logs -f cyxcbot
```

被守卫忽略的事件仅在终端或文件的 `DEBUG` 级别留下框架记录。官方 QQ 用户首次联系未启用的群或好友会话时保留一条 `INFO` 指引，同一会话 10 分钟内不再重复提示。进程内最多保留 1024 条提示时间，重启后重新计时。

## Web 管理面板 `/logs`

设置 `WEB_ADMIN_ENABLED=false` 并重启后，Web 服务和日志广播均关闭，不再为 Web 维护历史缓冲。终端及磁盘输出仍按各自的配置工作。

- 实时 SSE 推送，以独立胶囊多选 `DEBUG` / `INFO` / `SUCCESS` / `WARNING` / `ERROR` / `CRITICAL`（**默认 INFO 及以上**）。可按消息、模块、级别或时间搜索；均只影响当前 Web 视图。
- 工具栏按钮在鼠标悬停或键盘聚焦时显示功能说明。点击 **显示选项**，可使用「开发」（全部可用级别、2000 行、换行）、「运维」（默认；INFO 及以上、2000 行、换行）、「精简」（WARNING 及以上、500 行、不换行）预设，也可单独调整显示行数与自动换行。
- 显示选项内的 **输出级别**以单选胶囊分别控制终端与文件日志，点击即保存，保存其中一组时另一组仍可操作；通过管理员鉴权的 `PATCH /api/v1/settings` 保存 `log_level`、`log_file_level` 到数据库并热重载；上方 **Web 显示级别**不会修改上述保存值。
- 文件级别调整复用当前日志文件，不重新切分或清理日志。`LOG_FILE_ENABLED=false` 时不会因修改级别而启用文件日志；路径、切分与保留参数仍由启动配置控制。
- 打开页面时先拉取最多 **2000** 条历史，浏览器最多展示 **2000** 条。SSE 从历史回放切换到实时推送时分批读取队列，服务端只需记住本连接最后发送的日志 ID 来去重。
- 附带异常的记录会在原消息后显示异常类型、常见原因和日志调用位置，例如 `[TimeoutError · 操作超时 · client.py:42]`。历史、实时显示和导出共用这段摘要。摘要省略异常参数、完整路径、局部变量与堆栈。
- **导出当前视图**下载当前筛选和行数限制内的全部日志，包含尚未滚动到的行，以 UTF-8 `.log` 文件保存完整时间、级别、模块及多行消息。导出不包含服务器磁盘日志或 Web 缓冲未收录的 TRACE。
- 前端通过 `fetch` 携带同源管理员会话 Cookie。断线后间隔 **3 秒**重连，回放当前级别的最近缓存并按会话和日志 ID 去重。鉴权失败停止重试，登录过期时跳转登录页。
- 暂停期间继续接收日志，按会话和日志 ID 去重后保留最新 **2000** 条，恢复时按 ID 排序。重连回放的同一条日志只显示和导出一次。收到新会话的日志后仅保留新会话。清空仅影响当前显示。
- 服务端缓冲收录 `DEBUG` 及以上（终端级别为 `INFO` 时不显示 `DEBUG`）；要在页面上看 `DEBUG`，勾选该级别或使用「开发」预设。默认视图仍按 INFO 门槛查询，避免 DEBUG 洪峰挤占 INFO 历史。
- Web 不展示框架入站事件和 Matcher 调度行。
- 需管理员登录；重启后 Web 缓冲清空。查历史请用磁盘文件或 `docker compose logs`。

SSE 接口为 `GET /api/v1/logs/stream`，与 OneBot 的 HTTP / WebSocket 接入独立。FastAPI 在空闲时每 **15 秒**发送心跳，并设置 `Cache-Control: no-cache`、`X-Accel-Buffering: no`。反向代理需允许流式响应，避免对该接口缓冲，读取超时应大于心跳间隔。断线时间过长或日志量超过缓存容量时，较早日志无法补发。

详见 [页面说明 — 日志](../web-admin/pages#日志-logs)。

OneBot 或官方 QQ 读取被引用消息失败时，日志保留平台、操作及可用的错误类别，省略协议端错误详情和被引用的消息正文。

内置 echo、积分等命令若因 OneBot 或官方 QQ 适配器异常而中断，NoneBot 的 Matcher 失败记录仍为 `ERROR`。日志保留处理器位置、适配器、异常类别和可用的数字错误码，省略回包及异常链。日志处理不触发补发或重新执行命令。

官方 QQ 接口调用可在 `DEBUG` 查看 API 名称，启动时省略服务地址。终端或文件设置为 `TRACE` 后，带跟踪标识的响应可查看 HTTP 状态码和跟踪标识的 SHA-256 前 12 位十六进制摘要。预签名上传地址和跟踪标识原文不会写入这两类日志。

## 开发约定

提交前可运行 `./.venv/bin/python scripts/check_logging.py`。GitHub CI 同步检查运行时代码的直接输出、日志配置越界和直接记录敏感字段等问题。检查范围与局限见[测试说明](../development/testing#代码检查)。

- 业务代码使用 `from nonebot.log import logger`，不要用 `print` 或 stdlib `logging`。
- 高频路径（轮询、单次检查）优先 `logger.debug`；周期性监控用 `CheckCycleLogger` 汇总，避免逐条 `info`。
- Cookie、Token 等敏感信息只记「是否配置」，不记值。
- B 站链接被会话策略排除时不报接口失败。实际失败按 BV/AV 号、动态 ID 或房间号排查。视频接口仅在创建或重建时记录初始化成功。
- 命令和链接匹配日志省略聊天正文。动态、视频查询及链接解析跳过普通聊天，命中后使用操作类型、目标数等信息排查。B 站和抖音短链失败时仅记录平台与故障类别等诊断信息，省略 URL 和异常原文。

高频日志优先使用占位符（如 `logger.debug("房间 {} 轮询完成", room_id)`），避免 f-string 无谓求值。异常栈交给 loguru，不要手写 `traceback.format_exc()`：

```python
try:
    ...
except Exception:
    logger.opt(exception=True).error("处理动态查询失败")
```

| 级别 | 用途 |
|------|------|
| `trace` | 框架内部流程、已去除正文的入站事件标记 |
| `debug` | Matcher 调度、轮询细节、单次检查、开发诊断 |
| `info` | 启动、配置变更、用户可见操作结果 |
| `success` | 可选；重大里程碑，如插件加载完成 |
| `warning` | 可降级继续、配置缺失、重试 |
| `error` | 单条失败、需关注的异常 |
| `critical` | 极少用；进程级致命问题 |

OneBot 名单查询和链接解析的发送日志不回显完整回包、错误文本或消息预览。排查时查看操作名称、异常类型、可用的数字返回码，以及首个未确认的分段序号和总段数。无法确认时不会因此重发已经送达的分段。

### 第三方日志

标准库日志通过 `LoguruHandler` 转发给 NoneBot。日志源的安全限制独立于终端和文件级别，调低输出级别不能恢复已过滤的内容。

| 来源 | 采集规则 |
|---|---|
| Uvicorn | 采集 `DEBUG` 及以上服务日志，省略请求头、消息帧和已识别的握手异常原文 |
| APScheduler | 默认采集 `DEBUG` 及以上。调度器、默认执行器的日常 `INFO` 降为 `DEBUG`。显式指定的 `APSCHEDULER_LOG_LEVEL` 仍负责限制源级别 |
| HTTPX、httpcore、aiohttp、Playwright | 采集 `WARNING` 及以上。无论启动级别为 `INFO`、`DEBUG` 还是 `TRACE`，都能在允许告警的通道查看后续告警 |
| aiosqlite、SQLAlchemy、Alembic | 只采集 `WARNING` 及以上，避免逐条 SQL 和绑定参数进入日志 |

aiohttp 的客户端、内部和 WebSocket 日志，以及 Playwright 事件日志，在携带异常时保留原有级别和异常类型。已知问题会附上分片编号或事件类型，其他异常只附日志来源、文件名和行号，省略原始参数和堆栈。

ORM 创建默认引擎和额外绑定时都会关闭 `echo` 和 `echo_pool` 并启用 `hide_parameters`，覆盖对应的引擎选项。不要依赖开启 SQL 回显来诊断问题。第三方转发方式见 [NoneBot 日志文档](https://nonebot.dev/docs/appendices/log)。

APScheduler、SQLAlchemy、Alembic 与 Uvicorn 如果已有可处理当前记录的 Loguru 转发器，根处理器会跳过重复转发。主服务的 FastAPI 和 Quart 驱动关闭 HTTP 访问日志。

Web Admin 的 Uvicorn 启动时使用 `log_config=None`、`access_log=False`，并调用 `bridge_uvicorn_loggers()`，只桥接 `uvicorn`、`uvicorn.error`、`uvicorn.asgi`；`uvicorn.access` 不进入 Web `/logs`。勿在 `broadcast.py` 重复挂载 Uvicorn handler。

新增启动/诊断日志时，沿用 `shared/security/database_url.py` 的 `mask_database_url()` 与 `bot.py` 的 `_format_env_value()` 脱敏规则。周期性监控汇总器位于 `shared/monitor/check_cycle.py`。

实现位置：

| 模块 | 职责 |
|------|------|
| `shared/logging/sources.py` | 第三方日志采集门槛、调度降噪和 ORM 参数保护 |
| `shared/logging/broadcast.py` | Web 环形缓冲与异步订阅广播 |
| `shared/logging/file_sink.py` | 磁盘会话日志与清理 |
| `shared/logging/levels.py` | 终端与文件的独立运行时级别、配置热重载 |
| `bot.py` | stdlib → loguru 桥接、安装 sink |
| `admin/api/v1/logs.py` | `/logs/recent` 与 `/logs/stream` SSE API |

## 可选功能启动提示

动态、直播和 X 监控在没有目标或已运行时以 `DEBUG` 记录跳过原因。视频查询、抖音与 X 链接解析仅在有可用会话时提示凭据缺失，判断时也会检查群或好友的消息总开关。这里的开关仅影响入站命令和解析，不影响监控主动推送。

## 故障排查

- Web Admin 只有在应用启动完成并监听端口后才记录 `Web Admin API 已启动`（`INFO`）。若出现 `Web Admin 启动失败`，请对照 Uvicorn 的错误日志检查监听地址、端口占用情况和应用初始化过程。面板绑定失败时机器人继续运行，修正配置后需要重启。关停时面板先停止接收新连接，最多等待 5 秒让在途请求完成。随后机器人关闭配置热重载并排空推送任务。
- 视频查询接口初始化失败时，记录一次 `ERROR` 并停止本次批量查询。机器人最多尝试发送一次失败提示。若发送也失败，可按对应异常类型排查。
- 推送队列定时清理任务导入或注册失败时，`WARNING` 会标明未注册。请检查调度器是否可用，修复后重启。启动清理和定时清理执行失败也会分别提示。
- 未显式传入推送间隔且读取快照失败时，使用默认 15 秒。持续失败时每分钟最多提示一次，后续读取恢复时记录一次 `INFO`。显式给定的间隔仍按原规则校验。

| 现象 | 建议 |
|------|------|
| 终端无 DEBUG | 在 Web `/logs` → 显示选项 → 输出级别中将终端改为 `DEBUG` 并保存；页面查看 DEBUG 需另选 Web 显示级别 |
| Web `/logs` 无新行 | 检查 SSE 连接状态与反向代理缓冲；确认 `WEB_ADMIN_ENABLED` 未禁用 |
| 磁盘无文件 | 确认 `LOG_FILE_ENABLED=true`；检查 `data/logs/` 权限 |
| `data/` 磁盘占满 | 在 Web 提高文件日志级别减少写入，或缩短 `LOG_FILE_RETENTION` 后重启；确认 `data/` 卷已挂载 |
| 需要 HTTP 访问审计 | 在 Nginx / 反向代理侧记录 access log；本程序默认不写 Uvicorn access |
| 查不到 SQLite 的逐条 SQL | SQLite 异步驱动 `aiosqlite` 只采集 `WARNING` 及以上记录。即使开启业务 `DEBUG` 或查看 Web 缓冲，驱动也不会输出逐条 SQL 和绑定参数。 |
