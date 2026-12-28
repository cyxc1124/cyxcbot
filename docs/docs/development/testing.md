---
sidebar_position: 2
---

# 测试

使用仓库根目录的 Python **3.15** 虚拟环境，以及 Node.js **26 LTS（26.13.0+，26.x）**。安装步骤见 [本地开发](../getting-started/local-dev)。按改动范围选择测试；文档文字调整通常只需检查链接与文档构建。

## 运行测试

```bash
./.venv/bin/pytest
```

测试文件位于 `tests/` 目录，使用 pytest + pytest-asyncio。可将相关文件传给 pytest，仅运行受影响的回归测试，例如 `./.venv/bin/pytest tests/test_dynamic_timestamps.py`。

使用隔离数据库和测试目标。不要把启动 `bot.py` 当作无副作用的检查：启动会连接配置的数据库、执行迁移并加载监控任务。

### 推送队列与恢复

`isolated_push_db` 和 `dispatcher_env` 在同一次 pytest 运行中复用空 SQLite 库的表结构。每个用例使用独立的临时文件和连接，仍可验证锁竞争、事务回滚和重启恢复。需要验证建表或迁移本身时，请单独创建测试库。PostgreSQL 继续按原有方式初始化。

用 `./.venv/bin/pytest tests/test_push_cursor_proof.py tests/test_push_legacy_time.py tests/test_push_monitor_capture.py tests/test_push_core_rejection.py tests/test_push_x_legacy_evidence.py` 核对分段凭据、历史时间、旧 X 停止原因与拒收回执。在采集、制卡和进程重启前后退订再加入，确认持续订阅者仍从原进度续发。分段用例应同时覆盖顺序交换、审批后补录、恢复、前缀移除和正文段数变化。提交应答丢失时应在重复恢复后仍然拒绝普通放行。


接收人证据、运行批次清理及动态和直播创建事务的专项测试使用 `./.venv/bin/pytest tests/test_push_recipient_evidence.py tests/test_push_retention_expiry.py tests/test_push_target_transactions.py`。验证旧记录重导、别名顺序、退订后轮换、确认后外部失效和恢复两次。

在独立临时库运行 `./.venv/bin/pytest tests/test_push_roster.py tests/test_push_asset_*.py tests/test_push_execution_counts.py tests/test_push_recovery_contract.py`。重点核对同事件两份正文、实际订阅、清理前后与中断重启的结果。按实际升级版本验证空库、旧计划、有历史记录的草稿库和重复升级，检查原始成员、媒体、目标时钟及批次审计。禁止将真实账号作为投递测试目标。

## 代码检查

```bash
./.venv/bin/ruff check .
./.venv/bin/ruff format --check .
```

Ruff 配置见 `pyproject.toml`，`web/` 与 `.venv/` 已排除。实际格式化时只对本次修改的 Python 文件执行 `ruff format`。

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

文档 workflow 在相关路径变更时触发：`develop` 推送与 PR 仅构建校验，`main` 推送构建成功后将静态制品部署到 GitHub Pages，制品包含 Docusaurus 生成的 `.nojekyll`。Python 和前端检查由独立构建 workflow 执行，见仓库 `.github/workflows/`。

## 编写测试

- 新功能优先在 `tests/` 添加单元测试
- 异步代码使用 `pytest.mark.asyncio`
- 命令测试应使用 `monkeypatch` 显式设置 NoneBot 的 `command_start` 及配置快照中的额外前缀，测试结束后恢复；不要依赖开发机 `.env` 中的 `COMMAND_START`。自定义前缀与未配置前缀均应按影响覆盖。
- 测试配置见 `tests/conftest.py`

## 旧监控恢复与推送交接

在隔离数据库运行以下回归。协议测试使用本地模拟对端。覆盖动态、置顶、开播、下播和 X 的中断恢复，分批补录、同号房间与后置钩子取消。复核时要同时检查实际提交次数、目标剩余名单、正文进度和再次放行结果。

```bash
./.venv/bin/pytest tests/test_push_{import_stops,legacy_delivery_journal,legacy_qq_receipts,legacy_sdk_hooks,live_permit,x_body_receipts}.py
```

使用 `tests/test_push_legacy_hook_results.py` 检查前置钩子拦截、后置钩子替换结果和真实消息回执之间的区别。`tests/test_push_legacy_routes.py` 覆盖钩子更改接收人和上传参数、OneBot 角色查询超时、重复回显及同号重连。断线或改投时核对实际请求数，确认没有向错误目标提交消息。官方 QQ 拒绝纯链接时，分别核对主动推送的停止决定和被动回复的提示文字。
