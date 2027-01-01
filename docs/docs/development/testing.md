---
sidebar_position: 2
---

# 测试

Python 和前端测试在开发测试机的隔离副本中运行。日常开发按改动范围选择用例。准备发版时建议记录受测提交、运行命令和结果，便于核对候选版本。

PR 和镜像推送前的 CI 保留 Ruff、前端 ESLint、类型检查和构建。CodeQL、文档、Docker 和 Windows 构建按各自的触发条件执行。GitHub Actions 与 GitLab CI 均不运行 pytest 或 Vitest，也不连接开发测试机。

## 日志测试隔离

修改进程级日志配置的用例（如 Uvicorn 的 `dictConfig`、安装 Web 广播）应在独立的 Python 子进程中验证。直接恢复根日志器的级别和处理器列表无法重新打开已经关闭的处理器。

复查测试顺序时，在隔离副本中分别执行下列命令。两种顺序都应通过，不应修改其他用例的脱敏断言。

```bash
bash scripts/test-dev.sh python -q tests/test_log_broadcast.py tests/test_forward_ws_logging.py tests/test_unreadable_credentials.py
bash scripts/test-dev.sh python -q tests/test_unreadable_credentials.py tests/test_forward_ws_logging.py tests/test_log_broadcast.py
```

## 开发测试机

只同步本次需要的代码和测试文件，排除生产配置、凭据和运行数据。在仓库根目录按 [本地开发](../getting-started/local-dev) 准备 Python **3.15** 的 `.venv`、Node.js **26 LTS（26.13.0+，26.x）** 和 Chromium。Linux 环境需具备 Chromium 运行库及中文字体（如 `fonts-noto-cjk`）。安装前端依赖后即可运行测试，无需启动机器人。

```bash
(cd web && node ../scripts/secure_npm.cjs ci)
bash scripts/test-dev.sh                            # 常规 Python 和前端套件
bash scripts/test-dev.sh python tests/test_github_workflows.py
bash scripts/test-dev.sh web src/pages/push
```

单独执行 `python` 或 `web` 子命令时，后续参数分别传给 pytest 和 Vitest。前端文件路径以 `web/` 为基准。脚本为 Python 测试进程生成临时 Web 密钥，默认库使用内存 SQLite。下文的浏览器联测、持续压力测试和独立 PostgreSQL 验收按需单独运行。

Windows 打包相关的 TLS 和浏览器回归包含在常规 Python 套件中。修改打包流程时，在装有 PowerShell 7 的测试环境执行 `pwsh -NoProfile -File tests/test_windows_build.ps1`，核对打包失败处理和归档布局。实际制品仍在构建时校验。

使用隔离数据库和测试目标。不要把启动 `bot.py` 当作无副作用的检查：启动会连接配置的数据库、执行迁移并加载监控任务。

### 推送管理接口

在隔离环境运行 `./.venv/bin/pytest tests/test_push_admin*.py tests/test_push_policy.py`，核对[管理接口](./push-admin)的权限、版本冲突、离线保留、并发放行与忽略、中止后的迟到回执、设置撤销及热重载。协议交接由本地模拟对端接收。

### B 站动态和置顶

用 `./.venv/bin/pytest tests/test_dynamic_push_queue.py tests/test_pinned_push_queue.py` 复验离线积压、跨页重试、分段回执和置顶变更。构建前端并安装 Chromium 后，执行 `./.venv/bin/pytest tests/push_bilibili_browser.py`，从概览弹框进入待发送，分别保留普通动态、忽略投稿、放行置顶。使用模拟来源和本地协议端。

### 推送队列与恢复

`isolated_push_db` 和 `dispatcher_env` 在同一次 pytest 运行中复用空 SQLite 库的表结构。每个用例使用独立的临时文件和连接，仍可验证锁竞争、事务回滚和重启恢复。需要验证建表或迁移本身时，请单独创建测试库。PostgreSQL 继续按原有方式初始化。

用 `./.venv/bin/pytest tests/test_push_{policy_activation,revocation_results,qq_account_policy,receipt_commit}.py` 检查提交与断连顺序、退订后的拒收结算、账号重排和回执慢写。数据库联测需包含真实写锁、事务回滚、提交后延迟或丢失应答、连续恢复两次及再次普通放行。模拟对端的请求数和审计结果都要核实。

用 `./.venv/bin/pytest tests/test_push_cursor_proof.py tests/test_push_legacy_time.py tests/test_push_monitor_capture.py tests/test_push_core_rejection.py tests/test_push_x_legacy_evidence.py` 核对分段凭据、历史时间、旧 X 停止原因与拒收回执。在采集、制卡和进程重启前后退订再加入，确认持续订阅者仍从原进度续发。分段用例应同时覆盖顺序交换、审批后补录、恢复、前缀移除和正文段数变化。提交应答丢失时应在重复恢复后仍然拒绝普通放行。


接收人证据、运行批次清理及动态和直播创建事务的专项测试使用 `./.venv/bin/pytest tests/test_push_recipient_evidence.py tests/test_push_retention_expiry.py tests/test_push_target_transactions.py`。验证旧记录重导、别名顺序、退订后轮换、确认后外部失效和恢复两次。

在独立临时库运行 `./.venv/bin/pytest tests/test_push_roster.py tests/test_push_asset_*.py tests/test_push_execution_counts.py tests/test_push_recovery_contract.py`。重点核对同事件两份正文、实际订阅、清理前后与中断重启的结果。按实际升级版本验证空库、旧计划、有历史记录的草稿库和重复升级，检查原始成员、媒体、目标时钟及批次审计。禁止将真实账号作为投递测试目标。

### 持续投递与隔离

用 `./.venv/bin/pytest tests/test_push_waits.py` 验证 16 个官方 QQ 目标的来源复核。测试在各目标完成限速时钟读取后同步放行，同批目标共享一次复核。分批场景按 15+1、12+4、8+8 到达，后组等前组开始复核后再进入，必须发起新的复核。两种场景都在原有 5 秒内检查网络名额、OneBot 投递和断线清理。

用 `./.venv/bin/pytest tests/test_push_collection.py tests/test_push_gateway.py tests/test_push_transport_gateway.py tests/test_push_effective_policy.py` 验证采集边界、配置收紧和放宽、数据库等待、协议入口与回执。所有对端均使用本地测试替身。

先运行 `./.venv/bin/pytest -q -s tests/push_pressure.py -k "not continuous"`，再对同一候选连续运行三次 `./.venv/bin/pytest -q -s tests/push_pressure.py::test_continuous_mixed_five_minutes`。每轮 300 秒，保留 `PUSH_MINUTE` 的完整 JSON。每 10 秒两种协议均须有实际提交。小批等待、协议或批次有竞争时的无进展时间均须小于 10 秒，后到目标超越次数小于 192，未完成目标不超过 192。最后名额专项要求等待小于 2 秒且被超越不超过 4 次。中止计时覆盖平台受理和持久化，不含未来管理端的 HTTP 开销。单独记录吞吐、目标检查次数、写锁等待和持有时间、排空时间。禁止向真实群发送负载。

## 代码检查

```bash
./.venv/bin/ruff check .
./.venv/bin/python scripts/check_logging.py
./.venv/bin/ruff format --check .
```

Ruff 配置见 `pyproject.toml`，`web/` 与 `.venv/` 已排除。实际格式化时只对本次修改的 Python 文件执行 `ruff format`。

GitHub Actions 的 Python 检查还会运行 `scripts/check_logging.py`。脚本只用标准库解析 `bot.py` 和 `admin/`、`plugins/`、`shared/`、`utils/` 下的 Python 源码，不加载业务模块或读取配置。报错只指明文件、行号和原因。测试、运维脚本以及模块中供直接运行的 `__main__` 示例不在检查范围内。

- 业务代码应通过 `nonebot.log.logger` 输出，避免 `print`、手写 traceback 和另建日志器。日志级别与输出通道由入口和 `shared/logging/` 统一管理。业务模块不能修改 `logging.root` 的级别或处理器，也不能调用日志初始化入口。
- 不要将 Cookie、Token、密码、数据库地址或消息原文作为日志实参或直接插入格式字符串。检查包括直接读取敏感环境变量的 `os.getenv` 及其导入别名，以及 `event.message`、`event.get_message()` 和 `event.get_plaintext()` 等常用写法。可以记录是否配置、数量或调用已有脱敏函数。详见[日志约定](../configuration/logging)。
- 静态检查根据直接调用和字段名识别常见写法，不追踪赋值后的数据流。自定义包装、异常内容与脱敏函数仍需代码审查。修改规则时运行 `./.venv/bin/pytest tests/test_check_logging.py tests/test_github_workflows.py`。

## 前端

```bash
cd web
node ../scripts/secure_npm.cjs run lint
node ../scripts/secure_npm.cjs test        # Vitest；可追加 -- <相关测试文件>
node ../scripts/secure_npm.cjs run build   # 类型检查 + 构建
```

## 文档站

```bash
cd docs
node ../scripts/secure_npm.cjs run build   # 构建静态文档
node ../scripts/secure_npm.cjs start       # 本地预览（http://localhost:3000）
```

文档 workflow 在相关路径变更时触发。`develop` 推送与 PR 仅构建校验，`main` 推送构建成功后将静态制品部署到 GitHub Pages，制品包含 Docusaurus 生成的 `.nojekyll`。

## 编写测试

- 新功能优先在 `tests/` 添加单元测试
- 异步代码使用 `pytest.mark.asyncio`
- 命令测试应使用 `monkeypatch` 显式设置 NoneBot 的 `command_start` 及配置快照中的额外前缀，测试结束后恢复；不要依赖开发机 `.env` 中的 `COMMAND_START`。自定义前缀与未配置前缀均应按影响覆盖。
- 测试配置见 `tests/conftest.py`

推送平台的跨模块回归包括 `tests/test_push_boundary_races.py`、`test_push_retention_join.py`、`test_push_deadline_join.py`、`test_push_protocol_capacity.py` 和 `test_push_legacy_compat.py`。分别覆盖配置变更和接收范围、运行批次的清理、截止后的回执归属、双通道竞争及旧插件重试。外部协议使用本地模拟传输。

用 `./.venv/bin/pytest tests/test_push_approved_evidence.py tests/test_push_receipt_commit.py tests/test_push_stop_order.py tests/test_push_qq_handoff.py` 复验批准后补录、提交应答丢失、停机回滚、首次停止原因、官方回执和分段交接。SQLite 写锁测试使用 `PRAGMA` 和第二条本地连接，须留在 SQLite 套件中。两种数据库共用回滚和重试等待期间的停机测试。

## 旧监控恢复与推送交接

在隔离数据库运行以下回归。协议测试使用本地模拟对端。覆盖动态、置顶、开播、下播和 X 的中断恢复，分批补录、同号房间与后置钩子取消。复核时要同时检查实际提交次数、目标剩余名单、正文进度和再次放行结果。

```bash
./.venv/bin/pytest tests/test_push_{import_stops,legacy_delivery_journal,legacy_qq_receipts,legacy_sdk_hooks,live_permit,x_body_receipts}.py
```

统一投递另行运行以下用例。用 `tests/test_push_settlement_order.py` 核对命令或同轮失效落库前回执已保存、正式审计尚未发布，随后再核对结果和重复恢复。自动截止用可控时钟分别检查截止前一微秒、截止时刻和截止后一微秒。压力测试继续使用真实计时。模拟发送器在 `before_part()` 成功后，还需在交接点调用 `take_permit()`。未消费许可的预留不能证明已经发出。登录和刷新要检查原实例在线，上传还要逐片复查来源和资格，正文另核对交接次数和时钟。

```bash
./.venv/bin/pytest tests/test_push_{source_observation,auth_throttle,segment_receipts,command_observation,plan_failure_migration}.py
```

使用 `tests/test_push_legacy_hook_results.py` 检查前置钩子拦截、后置钩子替换结果和真实消息回执之间的区别。`tests/test_push_legacy_routes.py` 覆盖钩子更改接收人和上传参数、OneBot 角色查询超时、重复回显及同号重连。断线或改投时核对实际请求数，确认没有向错误目标提交消息。官方 QQ 拒绝纯链接时，分别核对主动推送的停止决定和被动回复的提示文字。
