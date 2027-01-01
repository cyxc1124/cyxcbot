import { useListScroll } from '../hooks/useListState'
import { SaveActions } from './SaveActions'
import { ConfirmDialog } from './ConfirmDialog'
import { UnsavedChanges } from './UnsavedChanges'
import { useConfirmDiscard } from '../hooks/useConfirmDiscard'
import { Icon } from './Icon'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import { ToggleSwitch } from './ToggleSwitch'
import { useRustRconCustomCommands } from '../hooks/useRustRconCustomCommands'

export function RustRconCustomCommandsTab() {
  const {
    items,
    bindings,
    bindingLabel,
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
  } = useRustRconCustomCommands()
  useListScroll('rust-custom', !showForm)
  const confirmDiscard = useConfirmDiscard()
  const cancelEdit = () => confirmDiscard({
    action: resetForm, message: '取消编辑将丢失自定义指令尚未保存的修改。',
  })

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
              <h3 className="section-title">自定义指令</h3>
              <span className="count-chip">{items.length}</span>
            </div>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              配置群内快捷 RCON 指令。模板中可使用{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">{'{steamid}'}</code>{' '}
              占位符。群内用法：
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 指令名 @群用户</code>
              （需对方已绑定 SteamID）或{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 指令名 SteamID64</code>
              。每条指令单独配置允许执行的 QQ；群须开启 Rust 远控。
            </p>
          </div>
          {!showForm && (
            <button
              type="button"
              className="btn-primary shrink-0"
              onClick={openCreate}
              disabled={bindings.length === 0}
            >
              <Icon name="plus" className="size-4" />
              添加指令
            </button>
          )}
        </div>

        {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

        {bindings.length === 0 && !error && (
          <p className="rounded-[9px] bg-surface-subtle px-3.5 py-3 text-xs text-muted-foreground">
            请先在「服务器绑定」中添加至少一台 RCON 服务器。
          </p>
        )}

        {showForm && (
          <form onSubmit={handleSubmit} className="record-card space-y-4">
            <h4 className="text-sm font-semibold text-foreground">
              {editingId === null ? '添加自定义指令' : '编辑自定义指令'}
            </h4>
            <div className="grid gap-4 sm:grid-cols-2">
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">指令名</span>
                <input
                  className="input w-full"
                  value={form.name}
                  disabled={saving}
                  placeholder="功能10"
                  onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
                />
              </label>
              <label className="space-y-1.5">
                <span className="block text-xs font-medium text-foreground">RCON 服务器</span>
                <select
                  className="input w-full"
                  value={form.binding_id}
                  disabled={saving}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, binding_id: e.target.value }))
                  }
                >
                  <option value="">请选择</option>
                  {bindings.map((binding) => (
                    <option key={binding.id} value={binding.id}>
                      {binding.name
                        ? `${binding.alias}（${binding.name}）`
                        : binding.alias}
                      {binding.enabled ? '' : '（已禁用）'}
                    </option>
                  ))}
                </select>
              </label>
              <label className="space-y-1.5 sm:col-span-2">
                <span className="block text-xs font-medium text-foreground">命令模板</span>
                <input
                  className="input w-full font-mono text-xs"
                  value={form.template}
                  disabled={saving}
                  placeholder="giveto {steamid} wood 1"
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, template: e.target.value }))
                  }
                />
              </label>
              <label className="space-y-1.5 sm:col-span-2">
                <span className="block text-xs font-medium text-foreground">允许执行的 QQ 号</span>
                <textarea
                  className="input min-h-24 w-full font-mono text-xs"
                  value={form.allowedQqText}
                  disabled={saving}
                  placeholder={'每行一个 QQ 号\n123456789'}
                  onChange={(e) =>
                    setForm((prev) => ({ ...prev, allowedQqText: e.target.value }))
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
              启用指令
            </label>
            <SaveActions sticky dirty={dirty} busy={saving} error={saveError} onDiscard={discard}>
              <button type="submit" className="btn-primary" disabled={saving || !dirty}>
                {saving ? '保存中…' : '保存'}
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled={saving}
                onClick={cancelEdit}
              >
                取消
              </button>
            </SaveActions>
          </form>
        )}

        {!showForm && items.length === 0 && !error && bindings.length > 0 && (
          <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
            尚未添加任何自定义指令。
          </p>
        )}

        {!showForm && items.length > 0 && (
          <div className="data-table-wrap">
            <table className="data-table min-w-[820px]">
              <thead className="data-table-head">
                <tr>
                  <th className="px-4 py-2.5 font-medium">指令名</th>
                  <th className="px-3 py-2.5 font-medium">命令模板</th>
                  <th className="px-3 py-2.5 font-medium">服务器</th>
                  <th className="px-3 py-2.5 font-medium">允许 QQ</th>
                  <th className="px-3 py-2.5 font-medium">启用</th>
                  <th className="px-4 py-2.5 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {items.map((item) => {
                  const toggling = togglingIds.has(item.id)
                  return (
                    <tr key={item.id} className="transition-colors hover:bg-hover">
                      <td className="px-4 py-3 font-mono font-medium text-foreground">{item.name}</td>
                      <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                        {item.template}
                      </td>
                      <td className="px-3 py-3">
                        <span className="badge-neutral text-[11px]">{bindingLabel(item.binding_id)}</span>
                      </td>
                      <td className="px-3 py-3 font-mono text-xs whitespace-pre-line text-muted-foreground">
                        {item.allowed_qq_ids.length > 0
                          ? item.allowed_qq_ids.join('\n')
                          : '—'}
                      </td>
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

      <ConfirmDialog
        open={deleteTarget !== null}
        title="删除自定义指令"
        message={
          deleteTarget
            ? `确定删除指令「${deleteTarget.name}」？此操作不可撤销。`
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
