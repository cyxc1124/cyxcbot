---
sidebar_position: 4
---

# 推送管理接口

所有路径以 `/api/v1/push` 开头。需已初始化并用管理员身份登录。浏览器在请求头 `X-Cyxcbot-Expected-Admin` 携带当前用户名的 `encodeURIComponent` 结果。此值只检查页面与当前会话是否一致。身份变化时返回 409 和 `X-Cyxcbot-Admin-Changed: 1`，须重新核对操作。未登录返回 401，普通账号返回 403。

管理范围仅包括统一推送队列中的数据。没有注册处理器的来源可查看或忽略，不能通过此接口绕过监控插件直接发送。历史补发只能使用采集时的原接收范围，后续退订和不可用通道会进一步缩小本次投递范围。

## 读取

| 请求 | 用途 |
| --- | --- |
| `GET /summary` | 待管理员处理的消息总数、按平台和事件分类的数量、运行中人工批次数与通道状态。无消息正文 |
| `GET /queue` | 默认查询待发送。返回当前筛选的 `total`、全局 `pending_total`、只读目标、进度、来源和媒体可用性 |
| `GET /queue/{id}` | 消息详情、最近 50 次分段尝试和关联记录。分段进度可独立于操作版本变化 |
| `GET /batches` | 人工批次。支持 `status` 和 `limit`，用 `next_before_id` 续查下一页的 `before_id` |
| `GET /batches/{id}` | 人工批次当前状态、执行阶段及处理计数。自动任务不开放人工中止 |
| `GET /records` | 自动和人工记录，可增加 `trigger_mode` 与 `outcome` 筛选。再次放行前重新读取消息详情 |

队列与记录支持 `category`、`platform`、逗号分隔的 `event_type`、`source_key`、关键词 `q`、`start_time`、`end_time`。使用带时区的 ISO 时间。队列的时间筛选、列表排序和放行调度均使用 `event_time`，缺失时回退到 `observed_at`。置顶变更始终用 `observed_at`，`event_time` 保留原帖发布时间。列表和放行批次均按时间从早到晚排列，同一时刻按队列 ID 升序排列。记录按记录生成时间筛选。页码 `page` 从 1 开始，`page_size` 默认 20，最大 100。

一条消息只要有未被认领的待决目标，就仍可能计入待处理数量。仅有待执行、发送中或终态目标的消息不计入。批次统计按本次批准的成员和真实回执结算，不能把失效、单独的群提醒或已提交但无回执当作正文送达。

新产生的发送异常只在目标最后错误和发送记录原因中保留安全摘要。可用信息包括异常类型、OneBot 的数字 `retcode`、官方 QQ 的 HTTP 状态和业务码。请结合目标状态与分段进度核实投递结果。协议端的原始错误文案和回包不写入这些摘要，历史记录不回写。

退订最后一个待发目标导致消息失效时，新建的 `expire` 记录只统计本次退订的目标。已送达和已拒收的目标只计入原执行记录。历史记录不会追溯修改。

推文列表与详情的 `tweet_text` 为已保存的纯文本。非推文和缺少正文的旧推文返回 `null`。客户端按文本展示，不需要请求原帖，也不接收原始载荷或媒体文件路径。

启动和定时清理会按队列项查找关联批次，保留未结批次涉及的消息。终态消息清理后仍可通过 `GET /records` 查询投递记录，此时 `queue_item_id` 为空。首次升级会自动为投递历史建索引，历史记录较多时请预留时间和磁盘空间。若已预建同名索引，请确认它覆盖整张表并完成构建。索引无效或尚未就绪时，升级会停止并提示核对。

## 处理

`POST /queue/release` 示例。先读取列表版本和 `GET /settings` 的 `release_interval_seconds`，用实际值替换示例。

```json
{
  "items": [{"id": 12, "version": 3}],
  "command_id": "a8ca3b187a5c45f993da345536545601",
  "expected_interval_seconds": 15,
  "allow_uncertain": false,
  "at_all": false
}
```

- 只提交明确选择的 1 到 200 条消息。不得传入群或好友。检查每个 `results` 和 `accepted_ids`，受理并不保证送达。间隔已变时返回 409 和 `push_interval_conflict`，需要重新确认。
- 默认跳过送达待核实目标。只有管理员核实后明确允许承担重复风险时才提交 `allow_uncertain: true`。中止或失败后先检查记录和剩余目标。
- `POST /queue/ignore` 同样提交 `items`、`command_id`，可附 `reason`。并发放行和忽略按同一 ID 顺序锁定记录。忽略结果按输入顺序返回，放行仍按事件时间调度。只忽略仍待决定的部分，不撤回先前放行。保留无需发请求。
- `POST /batches/{id}/abort` 请求停止新提交。正在等待在途回执时返回 202。随后读取批次和记录。中止请求与最终成功回执可同时存在。
- 每个新操作生成独立的 `command_id`，可用字母、数字、下划线和短横线，最长 96 个字符。同一管理员重试同一操作须使用原标识和原参数。变更参数请重新核实后发起新操作。
- Web Admin 提交放行或忽略前，在当前标签页的 `sessionStorage` 按管理员 ID 和用户名暂存命令。保存原命令 ID、操作类型、有序的消息编号和版本、间隔、待核实选项，以及确认需要的目标标识和状态、媒体状态。不保存正文、摘要、链接或错误详情。重试仍固定关闭 @全体，忽略原因仍为空。页面只恢复核实入口，不主动提交。收到明确结果、手动关闭核实提示或本页主动退出登录后清除。登录过期时，重新登录后按服务端返回的用户 ID、用户名和管理员权限确认归属，身份不符时清除。

## 保存与生效

用 `GET /settings` 读回配置，`PATCH /settings` 仅提交修改字段及这些字段的原值。例如将 15 秒改为 30 秒。

```json
{
  "push_target_interval_seconds": 30,
  "expected": {"push_target_interval_seconds": 15},
  "command_id": "474168994cde45708c53f79df30c583c"
}
```

可用 `expected_version` 核对整体配置版本。自动限速字段为 `push_auto_rate_limit_enabled`，在线时限为 `dynamic_online_push_timeout_minutes`。同目标间隔 1 至 3600 秒，时限 0 至 10080 分钟。0 只关闭在线时限。保存不放行历史消息。通用 `/api/v1/settings` 也返回同一份推送配置，推送字段与其他设置应分开保存，混合写入返回 422。

对照 `push_version`、`push_effective_version`、`push_effective` 和 `push_synced`。热重载未成功时，新放行按 `release_interval_seconds` 执行，新自动计划仍遵守 `auto_interval_seconds` 与 `online_timeout_minutes` 表示的更严限制。已有计划可保留更严的间隔或更早的截止时间。

接口返回配置快照时，部分模块仍可能没有应用新设置。请在运行日志中查找“配置热重载”。回调失败时，`ERROR` 汇总失败数量、模块名、函数名和异常类型，省略异常原文。仅发生取消或停机中断时记录 `WARNING`。如果新推送策略尚未完全应用，日志会同时列出保存版本和生效版本。排除故障后重新加载，核对 `push_synced`。

动态、直播或 X 监控有订阅却未能启动，或 AI 图片检测缓存清理失败时，回调会报告“模块降级”。仅发生降级时记录 `WARNING` 并列出模块，不阻止其他回调或推送策略生效。

保存结果未知时，原样重试可核实是否已写入。若决定改用新输入，先向 `POST /settings/commands/cancel` 提交完整原请求和标识。撤销先到会阻止迟到写入，已写入的修改不会回滚。版本或原值冲突返回 409，已持久拒绝的命令会附 `X-Cyxcbot-Error-Code: push_settings_rejected`。
