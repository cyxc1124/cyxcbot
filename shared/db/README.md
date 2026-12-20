# 数据库迁移维护

数据库模型在 [`models.py`](models.py)，Alembic 迁移在 [`migrations/`](migrations/)。启动时由 `bot.py` 的 `nonebot.init(alembic_startup_check=True)` 执行 Alembic **upgrade**；勿改用 sync 模式，模型变更失败时可能删表重建。

## 历史版本修复

启动前 `bot.py` 调用 [`alembic_repair.py`](alembic_repair.py) 的 `repair_alembic_version_if_needed()`，补救历史上 sync 模式（`alembic_startup_check=False`）留下的版本漂移。该模式会建表却把 `alembic_version` 清空，直接切到 upgrade 会因 `CREATE TABLE` 冲突失败。

repair 仅在**核心表已存在、但 `alembic_version` 空或缺失**时，根据现有表结构推断并回填一次 revision；`alembic_version` 非空的健康库一律不动。它按数据库 URL 尝试已安装的同步/异步驱动：`postgresql+asyncpg` 优先 async、再回退 `psycopg`；SQLite 固定用内置 pysqlite。缺驱动时跳过 repair，不阻断启动。

## 新增结构迁移

`infer_alembic_revision()` 的推断基础上限是切换前的 head（`g7h8i9j0k1l2`）：sync 模式切换前的漂移库只会止步于该版本。但若部署被回滚到仍带 `alembic_startup_check=False` 的旧版本并启动过一次，之后新增迁移引入的列/表（如 h8 的 `dynamic_enabled` 列）可能仍留在数据库中，而 `alembic_version` 被再次清空。

因此，新增会改表结构的 migration 时，仍需在 `infer_alembic_revision()` 中登记可唯一识别的表/列特征（参考 h8 分支的写法），否则 Alembic upgrade 可能因重复建表或加列而启动失败。

`alembic_repair.py` 是一次性过渡代码，只有确认所有历史部署都已迁移完毕、`alembic_version` 均已正常后，才可整体删除。

AI 图片缓存的保留顺序索引随启动数据库迁移自动建立，已有结果和预览会保留。

统一推送队列迁移（`f2g3h4i5j6k7`）在启动时自动新建以下 5 张表，不影响已有监控状态与旧快照：

- `shared_db_pushchannelstate`：按推送通道（`onebot` / `official_qq`）记录可用状态与恢复边界时间。
- `shared_db_pushbatch`：管理员人工放行批次的状态、进度与中止标记。
- `shared_db_pushqueueitem`：跨监控插件的统一待发送消息记录与内容快照。同一动态再次置顶会保留上一轮终态记录并分配新的 ID。
- `shared_db_pushqueuetarget`：每条待发送消息的原计划接收目标与分段投递进度。
- `shared_db_pushdeliveryrecord`：自动推送、人工补发、忽略及失效的处理记录。

迁移 `81bb625ba103` 在草稿版 `f2g3h4i5j6k7` 上追加通道代次、目标执行归属、在途分段、批次请求标识和 `shared_db_pushplantarget`。批次按批准时的成员执行，后续合入的目标不继承旧批准。启动时旧批次中止，未完成项回到待决，未取得回执的在途分段标为「送达待核实」。升级前备份数据库与媒体，回退前先停发并核对已发送记录，避免按旧游标重放。

迁移 `ce792d32b461` 追加订阅身份表 `shared_db_pushsubscriptionstate`、B 站和 X 分页暂存表 `shared_db_dynamictimelinecapture`、`shared_db_xtimelinecapture`、队列目标的订阅身份、仅因原目标撤销而失效的标记和动态监控当前置顶队列 ID。原订阅沿用空字符串身份，退订后重新订阅会分配新身份。旧版置顶没有可核对的轮次，后续变更从当前基准判断。

迁移 `eb93d1046a76` 增加订阅生效时间 `joined_at`、逐目标置顶基准 `pin_origins` 与投递时钟 `shared_db_pushtargetclock`。已存在的订阅没有可验证的生效时间时沿用原有身份，之后新增和重订从保存时刻生效。迁移会统一活跃投递中 OneBot 数字编号的前导零，保留历史回执，重复目标只保留一份可执行计划。降级不恢复等价编号的不同拼法。

迁移 `f72a8c04db19` 在 `eb93d1046a76` 之后执行，只修复数据。已结束或已失效的直播记录中，OneBot 数字目标与配置使用一致的编号。重复行保留各自的计划关联与回执，规范编号优先留给成功回执。多个同时启用的同号直播订阅保留各自的配置和已有身份，补齐有效接收人的身份及订阅起点。该迁移可重复执行，降级时保留修正结果。因没有新增表或列，空版本标记修复仍可从 `eb93d1046a76` 开始重放，健康版本标记不改写。

迁移 `c8b41d3a070e` 接续 `f72a8c04db19`，在推送记录中增加 `counted_as_aborted`，保存部分送达在批次中的统计口径。历史记录没有明确标记时沿用原统计逻辑。迁移还会规范混合状态中的成功回执编号和历史置顶基准，合并同号房间中持续订阅者的生效时间，不改变原计划行 ID。回退会移除新统计字段，保留已修正的数据。空版本标记可按新增字段识别此版本。

迁移 `6cf18ad7e0f9` 接续 `c8b41d3a070e`，新增三张表。旧批次保留原状态供启动恢复，不为其创建可执行任务，也不从旧进度推断分段回执。空版本标记可按三张表共同识别此版本。

- `shared_db_pushdispatchjob` 按批次保存唯一执行任务、领取凭证及期限，外键启用时随批次级联删除。
- `shared_db_pushattempt` 按原目标分别记录群提醒前缀和各段正文的提交尝试，外键启用时随目标级联删除。
- `shared_db_pushdecision` 按事件、接收人、订阅身份和决定去重。整条决定以 `*` 表示接收范围，清理正文和目标时保留决定。

迁移 `73f05d0a29e4` 接续 `6cf18ad7e0f9`，给 `shared_db_pushdispatchjob` 增加可空的 `auto_deadline_at`。对启用在线时限的普通动态和新投稿，批准时写入 UTC 截止时间。此列独立于执行权租期 `expires_at`。人工计划及原有任务保留空值，升级不会把历史任务放行。空版本号且发件箱三张表与新列都存在时可识别新版。降级前停止投递并备份数据库，降级会移除该列，重新升级不会还原旧的截止时间。

升级时会从保留的队列恢复整条忽略，以及带原订阅身份的已送达和已跳过目标。B 站普通动态和视频投稿共用动态 ID 去重，推文按 X 来源和推文 ID 去重。直播开播、下播分别记录，场次号只规范与来源同号的房间前缀，保留来源原编号及场次后缀。

上述队列已清理时，只有动作 `ignore` 且结果 `ignored` 的审计可恢复整条忽略。`partial` 只表示忽略了部分目标。旧审计无法证明原订阅身份，不能单凭审计为新订阅补记送达或赋予下播通知资格。置顶按轮次单独处理，只恢复未归档的置顶队列决定，以本轮观测时间为准。已脱离队列的置顶审计不能证明轮次，不会阻止同一动态再次置顶。

升级会同时切换订阅编辑接口与前端，旧页面收到冲突提示后应刷新。升级前备份数据库和媒体目录。降到 `c8b41d3a070e` 会删除上述三张表及其中的执行任务、分段尝试和处理决定，继续降级还可能删除订阅身份、轮次和未完成分页的暂存数据。需要回退时先停止投递，优先恢复对应版本的数据库及媒体备份，核对已发送分段后再恢复监控。
