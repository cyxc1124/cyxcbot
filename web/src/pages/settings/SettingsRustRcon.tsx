import { useListScroll } from '../../hooks/useListState'
import { SaveActions } from '../../components/SaveActions'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { useConfirmDiscard } from '../../hooks/useConfirmDiscard'
import { Icon } from '../../components/Icon'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { ToggleSwitch } from '../../components/ToggleSwitch'
import { ValidatedForm, ValidatedInput } from '../../components/ValidatedForm'
import { useRustRconBindings } from '../../hooks/useRustRconBindings'

export function SettingsRustRconPage({ embedded = false }: { embedded?: boolean }) {
  const {
    bindings,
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
  } = useRustRconBindings()
  useListScroll('rust-bindings', !showForm)
  const confirmDiscard = useConfirmDiscard()
  const cancelEdit = () => confirmDiscard({
    action: resetForm, message: '取消编辑将丢失服务器绑定尚未保存的修改。',
  })

  if (loading && bindings.length === 0 && !error) {
    return <PageLoading />
  }

  return (
    <div className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border pb-3.5">
          <div>
            {!embedded ? (
              <>
                <h3 className="section-title">Rust 远控</h3>
                <p className="mt-1 text-xs leading-5 text-muted-foreground">
                  配置 Rust 服务器远控连接，并为每个服务器定义触发词。在已开启远控的群/好友中发送{' '}
                  <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 触发词 命令</code>{' '}
                  （私聊无需 @）即可向对应服务器发送远控指令。
                </p>
              </>
            ) : (
              <div className="flex items-center gap-2">
                <h3 className="section-title">服务器绑定</h3>
                <span className="count-chip">{bindings.length}</span>
              </div>
            )}
          </div>
          {!showForm && (
            <button type="button" className="btn-primary shrink-0" onClick={openCreate}>
              <Icon name="plus" className="size-4" />
              添加绑定
            </button>
          )}
        </div>

        {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

        {!showForm && bindings.length === 0 && !error && (
          <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
            尚未配置任何远控绑定。
          </p>
        )}

        {!showForm && bindings.length > 0 && (
          <div className="data-table-wrap">
            <table className="data-table min-w-[740px]">
              <thead className="data-table-head">
                <tr>
                  <th className="px-4 py-2.5 font-medium">触发词</th>
                  <th className="px-3 py-2.5 font-medium">名称</th>
                  <th className="px-3 py-2.5 font-medium">服务器地址</th>
                  <th className="px-3 py-2.5 font-medium">密码</th>
                  <th className="px-3 py-2.5 font-medium">允许 QQ</th>
                  <th className="px-3 py-2.5 font-medium">启用</th>
                  <th className="px-4 py-2.5 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {bindings.map((binding) => {
                  const toggling = togglingIds.has(binding.id)
                  return (
                    <tr key={binding.id} className="transition-colors hover:bg-hover">
                      <td className="px-4 py-3 font-mono font-medium text-foreground">
                        {binding.alias}
                      </td>
                      <td className="px-3 py-3 text-foreground">
                        {binding.name ?? '—'}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs text-muted-foreground tabular-nums">
                        {binding.host}:{binding.port}
                      </td>
                      <td className="px-3 py-3 text-xs text-muted-foreground">
                        {binding.password.unreadable
                          ? <span className="badge-warning">无法解密</span>
                          : binding.password.configured ? binding.password.preview ?? '已配置' : '未配置'}
                      </td>
                      <td className="px-3 py-3 font-mono text-xs whitespace-pre-line text-muted-foreground">
                        {binding.allowed_qq_ids.length > 0
                          ? binding.allowed_qq_ids.join('\n')
                          : '—'}
                      </td>
                      <td className="px-3 py-3">
                        <div className="inline-flex items-center gap-2">
                          <span
                            className={`text-xs font-medium ${
                              binding.enabled
                                ? 'text-[var(--status-success-fg)]'
                                : 'text-muted-foreground'
                            }`}
                          >
                            {binding.enabled ? '已启用' : '已关闭'}
                          </span>
                          <ToggleSwitch immediate
                            checked={binding.enabled}
                            disabled={toggling}
                            onChange={() => handleToggleEnabled(binding)}
                          />
                        </div>
                      </td>
                      <td className="px-4 py-3 text-right">
                        <div className="inline-flex gap-1.5">
                          <button
                            type="button"
                            className="btn-secondary btn-compact"
                            disabled={toggling}
                            onClick={() => openEdit(binding)}
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                            disabled={toggling}
                            onClick={() => setDeleteTarget(binding)}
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

      {showForm && (
        <ValidatedForm className="card space-y-5" onSubmit={(e) => void handleSubmit(e)}>
          <div className="flex items-center justify-between gap-3 border-b border-border pb-3">
            <h3 className="section-title">
              {editingId ? '编辑远控绑定' : '添加远控绑定'}
            </h3>
            <button type="button" className="btn-secondary btn-compact" disabled={saving} onClick={cancelEdit}>
              取消
            </button>
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <div>
              <label className="label" htmlFor="rcon-alias">
                触发词
              </label>
              <input
                id="rcon-alias"
                className="input font-mono"
                placeholder="例如 rcon1"
                value={form.alias}
                disabled={saving}
                onChange={(e) => setForm((prev) => ({ ...prev, alias: e.target.value }))}
              />
              <p className="mt-1 text-xs text-muted-foreground">
                群内使用 <code className="font-mono">@机器人 {form.alias || '触发词'} 命令</code>
              </p>
            </div>

            <div>
              <label className="label" htmlFor="rcon-name">
                显示名称（可选）
              </label>
              <input
                id="rcon-name"
                className="input"
                placeholder="例如 主服 / 测试服"
                value={form.name}
                disabled={saving}
                onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
              />
            </div>

            <div>
              <label className="label" htmlFor="rcon-host">
                服务器地址
              </label>
              <input
                id="rcon-host"
                className="input font-mono"
                placeholder="例如 192.168.1.10"
                value={form.host}
                disabled={saving}
                onChange={(e) => setForm((prev) => ({ ...prev, host: e.target.value }))}
              />
            </div>

            <div>
              <label className="label" htmlFor="rcon-port">
                端口
              </label>
              <ValidatedInput
                id="rcon-port"
                type="number"
                min={1}
                max={65535}
                className="input font-mono tabular-nums"
                value={form.port}
                disabled={saving}
                onChange={(e) => setForm((prev) => ({ ...prev, port: e.target.value }))}
              />
            </div>

            <div className="sm:col-span-2">
              <label className="label" htmlFor="rcon-allowed-qq">
                允许执行的 QQ 号
              </label>
              <textarea
                id="rcon-allowed-qq"
                className="input min-h-24 font-mono text-sm"
                placeholder="每行一个 QQ 号"
                value={form.allowedQqText}
                disabled={saving}
                onChange={(e) =>
                  setForm((prev) => ({ ...prev, allowedQqText: e.target.value }))
                }
              />
              <p className="mt-1 text-xs text-muted-foreground">
                仅列表中的 QQ 号可触发此绑定的远控命令；每行填写一个 QQ 号。
              </p>
            </div>

            <div className="sm:col-span-2">
              <label className="label" htmlFor="rcon-password">
                远控密码
              </label>
              {bindings.some((row) => row.id === editingId && row.password.unreadable) && (
                <p className="mb-1.5 text-xs text-[var(--status-warning-fg)]">
                  已保存的密码无法解密，请检查 WEB_SECRET_KEY 或重新填写密码。留空保留原密文。
                </p>
              )}
              <input
                id="rcon-password"
                type="password"
                className="input font-mono"
                placeholder={editingId ? '留空表示不修改' : '必填'}
                value={form.password}
                disabled={saving}
                autoComplete="new-password"
                onChange={(e) => setForm((prev) => ({ ...prev, password: e.target.value }))}
              />
            </div>
          </div>

          <div className="flex items-center gap-3 rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5">
            <ToggleSwitch
              checked={form.enabled}
              disabled={saving}
              onChange={(enabled) => setForm((prev) => ({ ...prev, enabled }))}
            />
            <span className="text-sm text-foreground">
              {form.enabled ? '启用此绑定' : '关闭此绑定（保留配置）'}
            </span>
          </div>

          <SaveActions sticky dirty={dirty} busy={saving} error={saveError} onDiscard={discard}>
            <button type="submit" className="btn-primary" disabled={saving || !dirty}>
              {saving ? '保存中…' : editingId ? '保存更改' : '创建绑定'}
            </button>
            <button type="button" className="btn-secondary" disabled={saving} onClick={cancelEdit}>
              取消
            </button>
          </SaveActions>
        </ValidatedForm>
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title="删除远控绑定"
        message={
          deleteTarget ? (
            <>
              确定删除触发词「<span className="font-mono">{deleteTarget.alias}</span>
              」的远控绑定？此操作不可撤销。
            </>
          ) : (
            ''
          )
        }
        confirmLabel="删除"
        loading={deleting}
        onCancel={() => {
          if (!deleting) setDeleteTarget(null)
        }}
        onConfirm={() => void handleDelete()}
      />
    </div>
  )
}
