import { useListState, useListScroll } from '../hooks/useListState'
import { SaveActions } from './SaveActions'
import { useMemo } from 'react'
import { UnsavedChanges } from './UnsavedChanges'
import { useConfirmDiscard } from '../hooks/useConfirmDiscard'
import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import { ToggleSwitch } from './ToggleSwitch'
import { ValidatedForm, ValidatedInput } from './ValidatedForm'
import { useRustShopItems } from '../hooks/useRustShopItems'

export function RustShopItemsTab() {
  const {
    items,
    loading,
    error,
    retryLoad,
    showForm,
    dirty,
    saveError,
    discard,
    editingId,
    form,
    setForm,
    saving,
    togglingIds,
    deleteTarget,
    setDeleteTarget,
    deleting,
    openCreate,
    openEdit,
    resetForm,
    handleSubmit,
    handleToggleEnabled,
    handleDelete,
  } = useRustShopItems()
  const confirmDiscard = useConfirmDiscard()
  const cancelEdit = () => confirmDiscard({
    action: resetForm, message: '取消编辑将丢失商城商品尚未保存的修改。',
  })

  const [query, setQuery] = useListState('shop:query', '')
  const [viewMode, setViewMode] = useListState<'grid' | 'table'>('shop:viewMode', 'grid')
  useListScroll('shop', !showForm)

  const filteredItems = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return items
    return items.filter(
      (item) =>
        item.name.toLowerCase().includes(keyword) ||
        item.item_id.toLowerCase().includes(keyword),
    )
  }, [items, query])

  if (loading && items.length === 0 && !error) {
    return <PageLoading />
  }

  return (
    <div className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border pb-3.5">
          <div>
            <div className="flex items-center gap-2">
              <h3 className="section-title">积分商城商品</h3>
              <span className="count-chip">{items.length}</span>
            </div>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              配置可用积分兑换的游戏内物品。群成员发送{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 商品列表</code>{' '}
              查看商品，发送{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 兑换商品 物品ID</code>{' '}
              或{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 兑换商品 商品中文名 数量</code>{' '}
              兑换。兑换成功后通过 RCON 执行{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">giveto SteamID 物品ID 数量</code>
              （需该群已在「群权限」中开启 Rust RCON）。
            </p>
          </div>
          {!showForm && (
            <button type="button" className="btn-primary shrink-0" onClick={openCreate}>
              <Icon name="plus" className="size-4" />
              添加商品
            </button>
          )}
        </div>

        {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

        {showForm && (
          <ValidatedForm onSubmit={handleSubmit} className="record-card space-y-4">
            <h4 className="text-sm font-semibold text-foreground">
              {editingId === null ? '添加商品' : '编辑商品'}
            </h4>
            <div className="grid gap-4 sm:grid-cols-2">
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">商品中文名</span>
                <input
                  className="input w-full"
                  value={form.name}
                  disabled={saving}
                  onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
                />
              </label>
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">物品 ID</span>
                <input
                  className="input w-full font-mono text-xs"
                  value={form.item_id}
                  disabled={saving}
                  onChange={(e) => setForm((prev) => ({ ...prev, item_id: e.target.value }))}
                />
              </label>
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">所需积分</span>
                <ValidatedInput
                  type="number"
                  min={1}
                  max={1000000}
                  className="input w-full tabular-nums"
                  value={form.points_cost}
                  disabled={saving}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, points_cost: e.target.value }))
                  }
                />
              </label>
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">排序（越小越靠前）</span>
                <ValidatedInput
                  type="number"
                  className="input w-full tabular-nums"
                  value={form.sort_order}
                  disabled={saving}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, sort_order: e.target.value }))
                  }
                />
              </label>
            </div>
            <label className="flex items-center gap-2.5 text-sm text-foreground">
              <ToggleSwitch
                checked={form.enabled}
                disabled={saving}
                onChange={(enabled) => setForm((prev) => ({ ...prev, enabled }))}
              />
              启用上架
            </label>
            <SaveActions sticky dirty={dirty} busy={saving} error={saveError} onDiscard={discard}>
              <button type="submit" className="btn-primary" disabled={saving || !dirty}>
                {saving ? '保存中…' : '保存'}
              </button>
              <button type="button" className="btn-secondary" disabled={saving} onClick={cancelEdit}>
                取消
              </button>
            </SaveActions>
          </ValidatedForm>
        )}

        {!showForm && items.length === 0 && !error && (
          <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
            尚未添加任何商品。
          </p>
        )}

        {!showForm && items.length > 0 && (
          <div className="space-y-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2.5">
              <div className="relative w-full sm:w-64">
                <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
                <input
                  type="search"
                  className="input min-h-8 py-1.5 pl-8 text-xs"
                  placeholder="搜索商品名称或物品 ID"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
              <div role="group" aria-label="商品视图切换" className="inline-flex items-center gap-0.5 rounded-lg border border-input bg-surface-subtle p-0.5">
                <button
                  type="button"
                  aria-label="卡片网格"
                  title="卡片网格"
                  aria-pressed={viewMode === 'grid'}
                  onClick={() => setViewMode('grid')}
                  className={`inline-flex size-7 items-center justify-center rounded-[6px] transition-colors ${
                    viewMode === 'grid'
                      ? 'bg-background text-foreground shadow-[var(--control-shadow)]'
                      : 'text-icon-muted hover:text-foreground'
                  }`}
                >
                  <Icon name="grid" className="size-3.5" />
                </button>
                <button
                  type="button"
                  aria-label="紧凑列表"
                  title="紧凑列表"
                  aria-pressed={viewMode === 'table'}
                  onClick={() => setViewMode('table')}
                  className={`inline-flex size-7 items-center justify-center rounded-[6px] transition-colors ${
                    viewMode === 'table'
                      ? 'bg-background text-foreground shadow-[var(--control-shadow)]'
                      : 'text-icon-muted hover:text-foreground'
                  }`}
                >
                  <Icon name="list" className="size-3.5" />
                </button>
              </div>
            </div>

            {filteredItems.length === 0 ? (
              <div className="flex flex-col items-center gap-2 py-8 text-center">
                <p className="text-sm text-muted-foreground">没有匹配的商品</p>
                <button type="button" className="btn-secondary btn-compact" onClick={() => setQuery('')}>
                  清除搜索
                </button>
              </div>
            ) : viewMode === 'grid' ? (
              <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
                {filteredItems.map((item) => {
                  const toggling = togglingIds.has(item.id)
                  return (
                    <div key={item.id} className="record-card flex flex-col justify-between gap-3">
                      <div>
                        <div className="flex items-start justify-between gap-2">
                          <div className="min-w-0">
                            <h4 className="truncate text-[15px] leading-5 font-semibold text-foreground">
                              {item.name}
                            </h4>
                            <p className="mt-1 truncate font-mono text-xs text-muted-foreground">
                              {item.item_id}
                            </p>
                          </div>
                          <span className={item.enabled ? 'badge-success text-[11px]' : 'badge-neutral text-[11px]'}>
                            {item.enabled ? '已上架' : '已下架'}
                          </span>
                        </div>
                        <div className="mt-3 flex items-baseline justify-between gap-2">
                          <p className="flex items-baseline gap-1">
                            <span className="text-[22px] leading-7 font-semibold tracking-[-0.02em] tabular-nums text-foreground">
                              {item.points_cost.toLocaleString('zh-CN')}
                            </span>
                            <span className="text-xs text-muted-foreground">积分</span>
                          </p>
                          <span className="text-xs text-muted-foreground tabular-nums">排序 #{item.sort_order}</span>
                        </div>
                      </div>

                      <div className="flex items-center justify-between gap-2 border-t border-border/70 pt-2.5">
                        <ToggleSwitch immediate
                          checked={item.enabled}
                          disabled={toggling}
                          onChange={() => handleToggleEnabled(item)}
                        />
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            className="btn-secondary btn-compact"
                            disabled={toggling}
                            onClick={() => openEdit(item)}
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                            disabled={toggling}
                            onClick={() => setDeleteTarget(item)}
                          >
                            删除
                          </button>
                        </div>
                      </div>
                    </div>
                  )
                })}
              </div>
            ) : (
              <div className="data-table-wrap">
                <table className="data-table min-w-[700px]">
                  <thead className="data-table-head">
                    <tr>
                      <th className="px-4 py-2.5 font-medium">商品中文名</th>
                      <th className="px-3 py-2.5 font-medium">物品 ID</th>
                      <th className="px-3 py-2.5 font-medium">所需积分</th>
                      <th className="px-3 py-2.5 font-medium">排序</th>
                      <th className="px-3 py-2.5 font-medium">启用</th>
                      <th className="px-4 py-2.5 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border">
                    {filteredItems.map((item) => {
                      const toggling = togglingIds.has(item.id)
                      return (
                        <tr key={item.id} className="transition-colors hover:bg-hover">
                          <td className="px-4 py-3 font-medium text-foreground">{item.name}</td>
                          <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                            {item.item_id}
                          </td>
                          <td className="px-3 py-3 font-medium tabular-nums text-foreground">
                            {item.points_cost.toLocaleString('zh-CN')}
                          </td>
                          <td className="px-3 py-3 text-muted-foreground tabular-nums">{item.sort_order}</td>
                          <td className="px-3 py-3">
                            <ToggleSwitch immediate
                              checked={item.enabled}
                              disabled={toggling}
                              onChange={() => handleToggleEnabled(item)}
                            />
                          </td>
                          <td className="px-4 py-3 text-right">
                            <div className="inline-flex justify-end gap-1.5">
                              <button
                                type="button"
                                className="btn-secondary btn-compact"
                                disabled={toggling}
                                onClick={() => openEdit(item)}
                              >
                                编辑
                              </button>
                              <button
                                type="button"
                                className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                                disabled={toggling}
                                onClick={() => setDeleteTarget(item)}
                              >
                                删除
                              </button>
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </div>

      <ConfirmDialog
        open={deleteTarget !== null}
        title="删除商品"
        message={
          deleteTarget
            ? `确定删除商品「${deleteTarget.name}」（${deleteTarget.item_id}）？此操作不可撤销。`
            : ''
        }
        confirmLabel="删除"
        loading={deleting}
        onConfirm={() => void handleDelete()}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  )
}
