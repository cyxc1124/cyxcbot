# 统一推送队列共享层（`shared/push/`）

为 `dynamic_monitor`、`live_monitor`、`x_monitor` 及 Web Admin 提供统一的待发送队列、通道恢复判定、持久化媒体与旧快照兼容能力。

## 核心职责

- **独立通道恢复判定**（`channel_state.py`）：
  - 分别维护 `onebot` 与 `official_qq` 的 `available`、`unavailable_since`、`recovered_at` 和 `last_seen_available_at`。
  - 进程启动时将全部通道重置为离线，确保即使经历非正常退出（如断电 / SIGKILL），各通道首次连回也会写入新的 `recovered_at`。
  - 多 OneBot 账号仅在最后一个断开时才标记 `onebot` 离线；单条消息发送失败不会把通道标为离线。
  - 按 `event_time < recovered_at`、通道离线或 `event_time_reliable=False` 判定积压，仅将受影响通道的目标转入待发送队列。
- **队列与事务一致性**（`queue_store.py`）：
  - 所有写入接口支持传入调用方的 SQLAlchemy `AsyncSession`，允许监控插件在**同一个数据库事务**内完成入队、移出旧重试状态和推进游标。
  - 按 `(platform, dedupe_kind, source_key, event_id)` 去重：同一动态的普通发布/新投稿（`dynamic`）与置顶变更（`pinned`）使用独立命名空间，互不覆盖。重新置顶开启新一轮时分配新的队列 ID，旧记录与发送历史保持关联。放行和忽略支持按管理员查看的版本逐项核对，过期选择返回冲突。
  - 已被管理员忽略（`ignored`）或已完成（`completed`）的记录不会被重复轮询或延迟翻页复活。
  - 仅 `status == "pending"` 的记录计入待管理员决策总数；同一条消息有多个目标或分段仅计 1 条。
  - 启动时调用 `recover_interrupted_items()`，将中断前停留在 `queued` / `sending` 的条目退回 `pending`，并保留已确认的目标和分段进度。
- **持久化媒体生命周期**（`media.py`）：
  - 队列媒体保存在 `data/push_media/`（`push-media://<sha256>[.ext]`），不受 `shared/notify/pending_media.py` 12 小时清理影响。
  - 终态清理（`cleanup_terminal_items()`）仅清理超过保留期的终态（`completed` / `ignored` / `expired`）记录，并只删除不再被任何队列记录引用的媒体文件。
  - 缺失媒体还原为 `MISSING_PENDING_MEDIA` 占位段，保持官方 QQ 续传分段下标对齐。
- **旧版本状态兼容**（`legacy_compat.py`）：
  - 支持将旧 `PendingDelivery`（动态/直播）和旧 X `pending_*` 列转换为统一入队请求，保留已确认目标与分段偏移；缺失可靠发布时间时固定标注 `event_time_reliable=False`。
- **跨插件同目标限速**（`rate_limiter.py`）：
  - 按 `(channel, target_type, target_id)` 共享发送时钟，B 站动态、直播与 X 推文及不同批次共用间隔。
  - 人工批量补发始终保留正间隔（默认 15 秒）；自动推送支持独立开关（`push_auto_rate_limit_enabled`），与人工补发交错时同样遵守补发间隔，并在同一目标等待队列中优先于积压补发。
  - 按实际发送时间计算，不同目标互不阻塞，不限制命令与链接解析回复。
- **人工放行调度器**（`dispatcher.py`）：
  - 仅放行管理员显式选中的记录，按原始事件时间从早到晚调度，默认关闭 `@全体` 并通过 `resolve_effective_start()` 对齐分段下标。
  - 每个目标等待限速结束后重新核对批次归属、提醒有效性、最新订阅关系和投递进度，只发给原计划中仍订阅且未成功的目标，绝不发给新增目标。
  - 中止批次、通道再次离线或进程重启时立即停止剩余投递、保存已确认目标与分段进度，未完成部分回到 `pending`。
  - 推送参数（`push_target_interval_seconds`、`push_auto_rate_limit_enabled`、`dynamic_online_push_timeout_minutes`）经 `ConfigService` 热重载生效，修改设置不会放行历史消息。

## Web Admin 管理接口（`/api/v1/push`）

所有接口均沿用管理员鉴权（`RequireSetup` + `AdminUser`），并经 `admin/services/monitor_bridge.py` 桥接调用，不在接口层直接导入 `plugins.*`；请求体严格禁止自定义接收人字段：

- `GET /api/v1/push/summary`：轻量级待发送总数（`pending_count`）、按平台/类型计数、运行中批次计数及双通道可用状态，与未筛选待发送列表口径一致。
- `GET /api/v1/push/queue` / `GET /api/v1/push/queue/{item_id}`：分页筛选（状态、分类、平台、事件类型、作者/房间、关键词、时间范围）及只读目标与分段进度详情。
- `POST /api/v1/push/queue/release`：对显式选中的 `items` 发起单条或批量放行（默认 `at_all=false`），返回批次信息与逐条结果（含并发冲突、失效等原因）。
- `POST /api/v1/push/queue/ignore`：对显式选中的 `items` 确认忽略并写入处理记录。
- `GET /api/v1/push/batches` / `GET /api/v1/push/batches/{batch_id}` / `POST /api/v1/push/batches/{batch_id}/abort`：查看批次进度并支持立即中止。
- `GET /api/v1/push/records`：分页查询自动推送、人工补发、忽略和失效记录，并标注哪些记录当前仍可再次放行（`can_re_release`）。
- `GET /api/v1/push/settings` / `PATCH /api/v1/push/settings`：读写跨插件目标间隔、自动限速开关与 B 站动态在线推送时限，保存后热生效且不放行历史消息。

放行和忽略均提交 `{"items":[{"id":12,"version":3}]}`，版本来自管理员看到的记录。缺少版本、重复 ID 或自定义接收人会被拒绝（HTTP 422）。批量操作逐条返回结果，版本变化的条目返回 `conflict`，请刷新后重新确认。
