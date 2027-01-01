---
sidebar_position: 1
---

# 环境变量

2.0 之后，**只有启动级配置**仍通过环境变量；业务配置（监控映射、B 站 Cookie、权限、模板等）全部在 Web Admin / 数据库中管理。

完整示例见仓库 [`env.example`](https://github.com/cyxc1124/cyxcbot/blob/main/env.example)。

## 机器人监听与命令

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `HOST` | `0.0.0.0` | 机器人监听地址 |
| `PORT` | `8080` | 机器人监听端口，供 OneBot 连接与官方 QQ Webhook `/qq/webhook` 使用 |
| `COMMAND_START` | `["/"]` | 命令起始字符 |
| `COMMAND_SEP` | `["."]` | 命令分隔字符 |
| `DRIVER` | `~fastapi+~httpx+~websockets` | NoneBot 驱动。官方 Bot 默认 Webhook，`httpx` 用于调用官方 API，`websockets` 兼容旧连接方式；`bot.py` 未设置时会补上 |

## Web Admin

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `WEB_HOST` | `0.0.0.0` | API 监听地址 |
| `WEB_PORT` | `8081` | API 监听端口 |
| `WEB_SECRET_KEY` | — | JWT 签名与 Cookie 加密密钥。Web Admin **启动时必填**（≥32 字符，勿用占位值）；未设置时机器人仍可启动，但面板不监听 |
| `WEB_ADMIN_ENABLED` | `true` | 设为 `false` 可禁用 Web Admin 和 Web 日志广播，跳过密钥校验 |
| `WEB_PUBLIC_ORIGIN` | — | 反向代理改写 Host 时，填写浏览器访问面板的源，例如 `https://bot.example.com`，用于 Cookie 会话的 Origin 校验；不含路径、查询参数或片段 |

生成示例：

```bash
./.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Docker Compose 通过 `${WEB_SECRET_KEY:?...}` 注入，未设置时 **Compose 会直接失败**（与本地 `bot.py` 行为不同）。

## 数据库

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SQLALCHEMY_DATABASE_URL` | `sqlite+aiosqlite:///data/cyxcbot.db` | 数据库连接串 |

PostgreSQL 示例：

```bash
SQLALCHEMY_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/cyxcbot
```

默认依赖内置 SQLite 支持；使用 PostgreSQL 时需另外安装连接串指定的驱动。数据库在 `bot.py` 启动时通过 Alembic `upgrade` 应用迁移，升级前请备份数据库；不要用启动机器人来做无副作用的配置检查。

启动时若需回填 Alembic 版本或补齐中断的调度迁移，程序会在事务提交成功后才记录修复结果。此时文件和 Web 日志可能还未启用，排查时请查看启动终端或容器日志。

SQLite 首次创建推送队列表时若升级中断，下次启动会核对已有结构并补建缺失的表和索引。若报告结构冲突，请保留数据库备份并按[迁移说明](https://github.com/cyxc1124/cyxcbot/blob/main/shared/db/README.md)核对报错对象，勿直接删表或修改版本号。

## 日志

第三方库的采集门槛独立于 `LOG_LEVEL`。Uvicorn 保留安全的服务诊断，HTTP 客户端和数据库驱动从 `WARNING` 开始采集。ORM 引擎和连接池不允许开启 SQL 回显。参见[第三方日志](./logging#第三方日志)。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `LOG_LEVEL` | `INFO` | 终端 stdout 的初始最低级别；Web 保存值优先 |
| `LOG_FILE_ENABLED` | `true` | 设为 `false` 可禁用磁盘日志 |
| `LOG_FILE_PATH` | `data/logs/cyxcbot.log` | 磁盘日志路径模板 |
| `LOG_FILE_LEVEL` | 同 `LOG_LEVEL` | 写入文件的初始最低级别；Web 保存值优先 |
| `LOG_FILE_ROTATION` | `10 MB` | 单次运行内的切分条件，可填正大小、正间隔或 Loguru 日历规则 |
| `LOG_FILE_RETENTION` | `7 days` | 过期日志保留时长（如 `30d`）。启动和切分使用同一时长，详见[过期清理](./logging#过期清理) |

终端和文件级别可在 Web `/logs` 分别保存，实时生效。重启时会在加载插件前尝试读取已保存的级别。新库、缺失值或读取失败时使用各自的环境默认值。Web 显示筛选保持独立。三条通道的级别、保留策略与文件名规则见 **[日志](./logging)**。

## TLS 信任库

`bot.py` 在创建客户端之前，将 aiohttp、urllib、HTTPX / NoneBot HTTPX 和 websockets 的默认客户端 TLS 信任库统一为随应用安装的 certifi Mozilla CA 包，包含 HTTPS 代理的外层连接。Docker、Windows 包和源码启动均保留证书链与主机名校验，避免重新信任宿主机中已被撤销信任的根证书。

默认客户端不再从操作系统、`SSL_CERT_FILE`、`SSL_CERT_DIR` 或 HTTPX 的 CA 环境覆盖加载附加根证书。开发调用方如需连接私有 CA 服务或代理，应显式传入仅包含所需信任的 `SSLContext`；服务端客户端证书验证用途和显式 CA 参数仍保留。代理地址、认证与路由环境设置继续生效。

Playwright 的 Node 驱动及浏览器下载使用同一 certifi CA 包，并强制开启证书校验。截图与抖音扫码使用完整 Chromium 的独立临时配置目录，按已披露证书的 SPKI 拒绝本次 emSign 事件的中间 CA（含交叉签名）；每次启动先通过本机的允许 / 拒绝证书检查，再加载业务页面或 Cookie。本机探针直接连接 `127.0.0.1`，保留其余浏览器代理配置。Chromium 保留自己的根信任库，此策略未将浏览器默认根替换为 certifi，也不保证识别未经披露的其他 SPKI 表示。修改已披露中间证书的 SPKI 会使其父 CA 签名失效，不能仅凭中间私钥完成。配置不兼容或检查失败时停止浏览器功能，不回退为忽略证书错误。策略不修改宿主机信任库。

源码安装和升级请使用 `./.venv/bin/python scripts/secure_pip.py install -r requirements.txt` 与 `./.venv/bin/python scripts/playwright_install.py install --no-shell chromium`。安装器按公钥身份过滤事件涉及的四个根证书及八个受影响中间 CA，包括重编码和不同自签名的信任锚，在过滤后的 CA 包上安全升级 pip 至至少 26.2.2，并关闭 pip 对系统信任库的自动合并。私有构建 CA 可通过 `PIP_CERT` 提供（仍会过滤受影响公钥）；索引和代理可用命令行参数或环境变量配置。`--no-proxy-env` 或显式 `--proxy` 在旧版 pip 升级阶段同样生效；`-C` / `--config-settings` 的构建后端参数按 pip 的选项语法处理。安装器不读取用户 / 系统 pip 配置，也不接受跳过 TLS 校验的覆盖。镜像与 Windows 构建会检查实际打包的 CA、Node 和 Chromium 行为。

前端与文档依赖使用 `node ../scripts/secure_npm.cjs ci`（在 `web/` 或 `docs/` 内执行），构建使用 `node ../scripts/secure_npm.cjs run build`。项目工具链统一使用 Node.js 26 LTS（26.13.0+，26.x）。npm 包装器过滤默认及 `NODE_EXTRA_CA_CERTS` 信任中的事件公钥；显式 `cafile` / `ca` 保持替换默认信任库的语义并接受同样过滤。转交 npm 时使用其解析后的参数，移除原始 CA 参数和环境副本，避免数组 `ca` 再覆盖过滤结果。registry、代理和认证配置继续由 npm 读取；`strict-ssl` 和 Node 证书校验被强制开启，普通生命周期及嵌套 npm 子进程沿用同一过滤后的 CA 包，原有 `NODE_OPTIONS` 与 npm 的 `node-options` 合并保留。

requirements 和 npm 生命周期脚本属于可信构建输入，需按代码审查；不得在 requirements 中加入 `--trusted-host` 等跳过证书校验的选项。

上述安装信任保证覆盖当前 requirements 与 lockfile 中的包索引 / registry 下载，不涵盖原生 Git 等 VCS 工具或另行安装的数据库驱动自身的 TLS。新增这类依赖或驱动时须单独审查其 CA 配置，不能假定 `PIP_CERT` 或 Node 预加载会作用于原生进程。Windows 打包按 Playwright 实际解析出的 Chromium 目录复制浏览器，支持自定义 `PLAYWRIGHT_BROWSERS_PATH`，不再固定复制系统默认缓存；只安装并打包运行时使用的完整 Chromium 和 Playwright 依赖校验用的 winldd，不含未使用的 headless shell、ffmpeg 及缓存中的其他浏览器，并去掉 Chromium 自带、自动化用不到的安装器、系统服务与 PWA 辅助程序。

事件证书样本及来源记录在仓库 `tests/fixtures/ca_incident/README.md`，来自 [事件披露站点](https://emudhra.we-have-a-problem.com/)。浏览器证书数据库目前使用 Chromium schema v1；升级 Playwright / Chromium 时须执行 `tests/test_browser_security.py` 和 `scripts/check_tls_artifacts.py`。

## JWT 可选配置

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `JWT_ALGORITHM` | `HS256` | JWT 算法，仅支持 `HS256`、`HS384`、`HS512`（不区分大小写）。Web Admin 启动时校验，其他值会使面板不启动并在日志中提示原因，机器人本身照常运行 |
| `JWT_EXPIRE_MINUTES` | `1440` | Token 过期时间（分钟），最少 15 分钟；无法解析为整数时回退为默认值 |

## 业务配置不在环境变量中

监控映射、B 站 / 抖音 Cookie、**官方 QQ Bot AppID/Secret**、群策略、消息模板、**Rust 群管**（RCON 绑定、签到奖励、商城等）均存数据库，经 Web Admin 管理，无对应启动环境变量。

## 已弃用的业务环境变量

以下变量在 2.0 中已弃用，启动时会有提示，请改到 Web Admin 配置：

- `LIVE_MONITOR_*`
- `DYNAMIC_MONITOR_*`
- `STATUS_CHECK_*`
- `BILIBILI_COOKIE`（改到 Web Admin → B 站 → 账号）
- `SUPERUSERS`（改到 Web Admin → 系统 → 权限）
- `NOTIFY_GROUPS`（改到各监控页面的目标群/好友映射）

详见 [从 1.x 迁移到 2.0](./migration-2.0)。
