import { useListState, useListScroll } from '../hooks/useListState'
import { SaveActions } from './SaveActions'
import { useMemo, useState } from 'react'
import { UnsavedChanges } from './UnsavedChanges'
import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'
import { LoadErrorBanner } from './LoadErrorBanner'
import { LoadingSpinner, PageLoading } from './LoadingSpinner'
import { useRustPlayers } from '../hooks/useRustPlayers'

export function RustPlayersTab() {
  const {
    items,
    checkInConfig,
    dirty,
    rconBindings,
    loading,
    error,
    retryLoad,
    configLoading,
    configError,
    retryConfig,
    configDisabled,
    configDirty, configSaveError, discardConfig,
    rowErrors, discardPoints,
    bindingUnavailable,
    configForm,
    setConfigForm,
    savingConfig,
    savingRowKeys,
    unbindingUserIds,
    draftPoints,
    setDraftPoints,
    rowKey,
    handleSaveConfig,
    handleSavePoints,
    handleUnbind,
  } = useRustPlayers()

  const [unbindTarget, setUnbindTarget] = useState<{ userId: string; steamId: string } | null>(
    null,
  )
  const [query, setQuery] = useListState('players:query', '')
  useListScroll('players')

  const boundCount = useMemo(() => items.filter((item) => Boolean(item.steam_id)).length, [items])
  const totalPoints = useMemo(() => items.reduce((sum, item) => sum + item.points, 0), [items])

  const filteredItems = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return items
    return items.filter((item) =>
      (item.group_id ?? '').toLowerCase().includes(keyword) ||
      item.user_id.toLowerCase().includes(keyword) ||
      (item.steam_id ?? '').toLowerCase().includes(keyword),
    )
  }, [items, query])

  if (loading && configLoading) {
    return <PageLoading />
  }

  return (
    <div className="space-y-5">
      <UnsavedChanges when={dirty} />
      {items.length > 0 && (
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 sm:gap-3">
          <div className="metric-card py-3.5">
            <p className="text-xs font-medium text-muted-foreground">玩家记录</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {items.length}
            </p>
          </div>
          <div className="metric-card py-3.5">
            <p className="text-xs font-medium text-muted-foreground">已绑定 SteamID</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {boundCount}
            </p>
          </div>
          <div className="metric-card col-span-2 py-3.5 sm:col-span-1">
            <p className="text-xs font-medium text-muted-foreground">累计持有积分</p>
            <p className="mt-1.5 text-[28px] leading-8 font-semibold tracking-[-0.03em] tabular-nums text-foreground">
              {totalPoints.toLocaleString('zh-CN')}
            </p>
          </div>
        </div>
      )}

      <div className="card space-y-4">
        <div className="border-b border-border pb-3">
          <h3 className="section-title">签到与奖励规则</h3>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            群成员发送 <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 签到</code>{' '}
            时随机获得基础积分（每日一次）；已绑定 SteamID 且在游戏内在线时可领取在线加成，离线签到后上线可再次签到补领。
            首次绑定 SteamID 可获一次性奖励积分。签到、绑定、查积分、商城等 Rust 群管指令均需本群开启 Rust RCON，未开启时会被静默忽略。
          </p>
        </div>

        {configLoading && <LoadingSpinner />}
        {!configLoading && configError && <LoadErrorBanner message={configError} onRetry={retryConfig} />}

        <div className="flex flex-wrap items-end gap-3">
          <label className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">最小积分</span>
            <input
              type="number"
              min={0}
              max={1000000}
              className="input w-28 tabular-nums"
              value={configForm.min_points}
              disabled={configDisabled}
              onChange={(e) =>
                setConfigForm((prev) => ({ ...prev, min_points: e.target.value }))
              }
            />
          </label>
          <label className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">最大积分</span>
            <input
              type="number"
              min={0}
              max={1000000}
              className="input w-28 tabular-nums"
              value={configForm.max_points}
              disabled={configDisabled}
              onChange={(e) =>
                setConfigForm((prev) => ({ ...prev, max_points: e.target.value }))
              }
            />
          </label>
          <label className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">在线加成积分</span>
            <input
              type="number"
              min={0}
              max={1000000}
              className="input w-28 tabular-nums"
              value={configForm.online_bonus_points}
              disabled={configDisabled}
              onChange={(e) =>
                setConfigForm((prev) => ({
                  ...prev,
                  online_bonus_points: e.target.value,
                }))
              }
            />
          </label>
          <label className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">首次绑定奖励</span>
            <input
              type="number"
              min={0}
              max={1000000}
              className="input w-28 tabular-nums"
              value={configForm.steam_bind_bonus_points}
              disabled={configDisabled}
              onChange={(e) =>
                setConfigForm((prev) => ({
                  ...prev,
                  steam_bind_bonus_points: e.target.value,
                }))
              }
            />
          </label>
          <label className="space-y-1.5">
            <span className="block text-xs font-medium text-muted-foreground">RCON 服务器</span>
            <select
              className="input min-w-44"
              value={configForm.rcon_binding_id}
              disabled={configDisabled}
              onChange={(e) =>
                setConfigForm((prev) => ({ ...prev, rcon_binding_id: e.target.value }))
              }
            >
              {!checkInConfig && <option value="">尚未加载</option>}
              {bindingUnavailable && (
                <option disabled value={configForm.rcon_binding_id}>
                  绑定 #{configForm.rcon_binding_id} 不可用，请重新选择
                </option>
              )}
              <option value="0">首个启用的绑定</option>
              {rconBindings
                .filter((binding) => binding.enabled)
                .map((binding) => (
                  <option key={binding.id} value={String(binding.id)}>
                    {binding.name || binding.alias} ({binding.host}:{binding.port})
                  </option>
                ))}
            </select>
          </label>
        </div>
        <SaveActions dirty={configDirty} busy={savingConfig} error={configSaveError} onDiscard={discardConfig}>
          <button
            type="button"
            className="btn-primary"
            disabled={configDisabled || bindingUnavailable || !configDirty}
            onClick={() => void handleSaveConfig()}
          >
            {savingConfig ? '保存中…' : '保存配置'}
          </button>
        </SaveActions>

        {checkInConfig && (
          <p className="rounded-[9px] bg-surface-subtle px-3 py-2 text-xs text-muted-foreground tabular-nums">
            当前生效：基础 {checkInConfig.min_points}–{checkInConfig.max_points}，在线加成{' '}
            {checkInConfig.online_bonus_points}，首次绑定 {checkInConfig.steam_bind_bonus_points}
          </p>
        )}
      </div>

      <div className="card space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border pb-3.5">
          <div>
            <div className="flex items-center gap-2">
              <h3 className="section-title">积分与 SteamID 绑定</h3>
              <span className="count-chip">
                {filteredItems.length === items.length
                  ? items.length
                  : `${filteredItems.length} / ${items.length}`}
              </span>
            </div>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              用户通过 <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 绑定 SteamID64</code>{' '}
              绑定账号（不可自助换绑，首次绑定可获奖励积分）；查询积分：
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 我的积分</code> 或{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 积分</code>。
            </p>
          </div>
          {items.length > 0 && (
            <div className="relative w-full sm:w-64">
              <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
              <input
                type="search"
                className="input min-h-8 py-1.5 pl-8 text-xs"
                placeholder="搜索群号、QQ 或 SteamID"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
          )}
        </div>

        {loading && <LoadingSpinner />}
        {!loading && error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

        {!loading && !error && items.length === 0 && (
          <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
            尚无签到或绑定记录。
          </p>
        )}

        {items.length > 0 && filteredItems.length === 0 && (
          <div className="flex flex-col items-center gap-2 py-8 text-center">
            <p className="text-sm text-muted-foreground">没有匹配的记录</p>
            <button type="button" className="btn-secondary btn-compact" onClick={() => setQuery('')}>
              清除搜索
            </button>
          </div>
        )}

        {filteredItems.length > 0 && (
          <div className="data-table-wrap">
            <table className="data-table min-w-[720px]">
              <thead className="data-table-head">
                <tr>
                  <th className="px-4 py-2.5 font-medium">群号</th>
                  <th className="px-3 py-2.5 font-medium">QQ 号</th>
                  <th className="px-3 py-2.5 font-medium">积分</th>
                  <th className="px-3 py-2.5 font-medium">SteamID</th>
                  <th className="px-4 py-2.5 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {filteredItems.map((item) => {
                  const key = rowKey(item)
                  const saving = savingRowKeys.has(key)
                  const rowDirty = (draftPoints[key] ?? String(item.points)) !== String(item.points)
                  const unbinding = unbindingUserIds.has(item.user_id)
                  return (
                    <tr key={key} className="transition-colors hover:bg-hover">
                      <td className="px-4 py-3 font-mono text-xs text-muted-foreground">
                        {item.group_id ?? '—'}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs font-medium text-foreground">
                        {item.user_id}
                      </td>
                      <td className="px-3 py-3">
                        <div className="flex items-center gap-2">
                          <input
                            type="number"
                            min={0}
                            max={1000000}
                            className="input min-h-8 w-24 py-1 text-xs tabular-nums"
                            disabled={saving || !item.group_id}
                            value={draftPoints[key] ?? String(item.points)}
                            onChange={(e) =>
                              setDraftPoints((prev) => ({ ...prev, [key]: e.target.value }))
                            }
                          />
                          <button
                            type="button"
                            className="btn-secondary btn-compact"
                            disabled={saving || !item.group_id || !rowDirty}
                            onClick={() => void handleSavePoints(item)}
                          >
                            {saving ? '保存中…' : '保存'}
                          </button>
                          {rowDirty && (
                            <button type="button" className="btn-secondary btn-compact" disabled={saving} onClick={() => discardPoints(key, item.points)}>
                              放弃修改
                            </button>
                          )}
                        </div>
                        {rowDirty && <span className="badge-warning mt-1">有未保存修改</span>}
                        {rowErrors[key] && <p role="alert" className="mt-1 text-xs text-[var(--status-danger-fg)]">{rowErrors[key]}</p>}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs break-all text-muted-foreground">
                        {item.steam_id ?? '—'}
                      </td>
                      <td className="px-4 py-3 text-right">
                        {item.steam_id ? (
                          <button
                            type="button"
                            className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                            disabled={unbinding}
                            onClick={() =>
                              setUnbindTarget({
                                userId: item.user_id,
                                steamId: item.steam_id!,
                              })
                            }
                          >
                            {unbinding ? '解除中…' : '解除绑定'}
                          </button>
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={unbindTarget !== null}
        title="解除 SteamID 绑定"
        message={
          unbindTarget
            ? `确定解除 QQ ${unbindTarget.userId} 与 SteamID ${unbindTarget.steamId} 的绑定？用户需重新发送绑定指令才能再次绑定。`
            : ''
        }
        confirmLabel="解除绑定"
        loading={unbindTarget !== null && unbindingUserIds.has(unbindTarget.userId)}
        onConfirm={() => {
          if (!unbindTarget) return
          void handleUnbind(unbindTarget.userId).then(() => setUnbindTarget(null))
        }}
        onCancel={() => setUnbindTarget(null)}
      />
    </div>
  )
}
