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
