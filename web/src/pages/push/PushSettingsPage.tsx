import { SaveActions } from '../../components/SaveActions'
import type { PushSettingsValues } from '../../api/types'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { ToggleSwitch } from '../../components/ToggleSwitch'
import { isSynced, usePushSettingsEditor } from './usePushSettingsEditor'

function describe(values: PushSettingsValues) {
  const timeout = values.dynamic_online_push_timeout_minutes
  const rate = values.push_auto_rate_limit_enabled ? '开' : '关'
  return `间隔 ${values.push_target_interval_seconds} 秒 · 自动限速${rate} · 在线时限${timeout ? ` ${timeout} 分钟` : '关闭（0 分钟）'}`
}

export function PushSettingsPage() {
  const editor = usePushSettingsEditor()
  const { saved, busy, conflict, pending, error, loadError } = editor
  if (!saved) return (
    <div className="max-w-4xl space-y-4">
      {editor.rechecking && (
        <p
          role="alert"
          className="rounded-[11px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-sm leading-6 text-[var(--status-warning-fg)]"
        >
          上次保存结果尚未核实。已保留你的输入，需重新读取服务器设置。
        </p>
      )}
      {loadError ? <LoadErrorBanner message={loadError} onRetry={editor.verify} /> : <PageLoading />}
    </div>
  )

  const synced = isSynced(saved)
  const canReload = !synced && !pending && !conflict && !loadError
  const cancelLabel = editor.cancelling ? '重试撤销并核实' : '撤销未执行的请求并核实'
  const saveLabel = editor.retry
    ? editor.reloading ? '重试重新加载' : '重试原请求'
    : pending ? cancelLabel : conflict === 'confirm' ? '确认覆盖并保存' : '保存设置'
  const saveDisabled = busy || (!pending && !editor.dirty && !conflict) || (!(pending && !editor.retry) && (conflict === 'read' || !!loadError))

  return (
    <div className="max-w-4xl space-y-5">
      <UnsavedChanges when={editor.dirty} />
      <div>
        <h2 className="page-title">推送设置</h2>
        <p className="page-subtitle">
          设置仅适用于已接入统一队列的来源。修改设置不会自动放行待发送消息。
        </p>
      </div>

      {loadError && <LoadErrorBanner message={loadError} onRetry={editor.verify} />}

      <section className="card space-y-3.5 text-sm" aria-label="服务器设置">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="section-title">服务器同步状态</h3>
          <span className={synced ? 'badge-success' : 'badge-warning'}>
            {synced ? '已同步' : '待同步'}
          </span>
        </div>

        {(!synced || pending || loadError) && (
          <p
            role="alert"
            className="rounded-[10px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)]"
          >
            {pending && '上次保存结果尚未核实。若请求仍在处理，设置可能稍后变化。'}
            {!synced && '已保存设置尚未同步。请核实当前状态或重新加载已保存设置。'}
            {(pending || loadError) && '下方显示上次读取的值。'}
          </p>
        )}

        <dl className="grid gap-2.5 sm:grid-cols-2">
          <div className="record-card space-y-1 px-3.5 py-3">
            <dt className="text-xs font-medium text-foreground tabular-nums">
              已保存（数据库版本 {saved.push_version}）
            </dt>
            <dd className="text-xs leading-5 text-muted-foreground tabular-nums">{describe(saved)}</dd>
          </div>
          <div className="record-card space-y-1 px-3.5 py-3">
            <dt className="text-xs font-medium text-foreground tabular-nums">
              当前生效（版本 {saved.push_effective_version ?? '未知'}）
            </dt>
            <dd className="text-xs leading-5 text-muted-foreground tabular-nums">{describe(saved.push_effective)}</dd>
          </div>
        </dl>

        {!synced && saved.release_interval_seconds != null && saved.auto_interval_seconds != null &&
          saved.online_timeout_minutes != null && (
            <p className="rounded-[10px] bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs leading-5 text-[var(--status-warning-fg)] tabular-nums">
              同步完成前按较严格的限制执行。新补发间隔 {saved.release_interval_seconds} 秒，
              自动限速{saved.auto_interval_seconds ? `间隔 ${saved.auto_interval_seconds} 秒` : '关闭'}，
              在线时限{saved.online_timeout_minutes ? `${saved.online_timeout_minutes} 分钟` : '关闭'}。
            </p>
          )}

        <div className="flex flex-wrap items-center gap-2 border-t border-border pt-3">
          <button type="button" className="btn-secondary btn-compact" disabled={busy} onClick={editor.verify}>
            核实服务器设置
          </button>
          {editor.retry && (
            <button type="button" className="btn-secondary btn-compact" disabled={busy} onClick={editor.cancel}>
              {cancelLabel}
            </button>
          )}
          {canReload && (
            <button type="button" className="btn-secondary btn-compact" disabled={busy} onClick={editor.reload}>
              重新加载已保存设置
            </button>
          )}
        </div>
      </section>

      <form
        noValidate
        onSubmit={event => {
          event.preventDefault()
          void editor.save()
        }}
        className="card space-y-5"
      >
        <div className="setting-row">
          <label htmlFor="push-interval-seconds" className="text-sm font-medium text-foreground sm:pt-2">
            同目标发送间隔（秒）
          </label>
          <div className="min-w-0 space-y-1.5">
            <input
              id="push-interval-seconds"
              type="number"
              min={1}
              max={3600}
              step={1}
              className="setting-input tabular-nums"
              value={editor.intervalRaw}
              disabled={busy}
              onChange={(e) => editor.setInterval(e.target.value)}
            />
            <p className="text-xs leading-5 text-muted-foreground">
              同一通道内，每个群或好友在 B 站动态、直播和 X 推文之间共用发送间隔（默认 15 秒，范围 1–3600 秒）。人工补发始终限速，每段消息和重试都从上一次消息请求完成后计时，重启后继续等待剩余时间。命令回复不使用人工补发间隔。官方 QQ 同一会话仍有 3 秒协议保护。
            </p>
          </div>
        </div>

        <div className="setting-row border-t border-border pt-5">
          <span id="push-auto-rate-limit-label" className="text-sm font-medium text-foreground sm:pt-0.5">
            自动推送限速
          </span>
          <div className="min-w-0 space-y-2">
            <ToggleSwitch
              checked={editor.autoRateLimit}
              onChange={editor.setRate}
              disabled={busy}
              ariaLabelledBy="push-auto-rate-limit-label"
            />
            <p className="text-xs leading-5 text-muted-foreground">
              开启后，日常自动推送也按上方间隔顺序发送到同一目标。关闭时，日常自动推送不额外等待，但在与人工补发交错发送时仍会遵守补发间隔。
            </p>
          </div>
        </div>

        <div className="setting-row border-t border-border pt-5">
          <label htmlFor="dynamic-online-timeout" className="text-sm font-medium text-foreground sm:pt-2">
            动态在线时限（分钟）
          </label>
          <div className="min-w-0 space-y-1.5">
            <input
              id="dynamic-online-timeout"
              type="number"
              min={0}
              max={10080}
              step={1}
              className="setting-input tabular-nums"
              value={editor.timeoutRaw}
              disabled={busy}
              onChange={(e) => editor.setTimeout(e.target.value)}
            />
            <p className="text-xs leading-5 text-muted-foreground">
              B 站普通动态和新投稿按原始发布时间计算，达到时限时未发送的部分转入「待发送」。放宽或关闭时限不会延长已批准计划的截止时间。
              <strong className="font-medium text-foreground"> 设为 0 表示仅关闭在线推送时限，不会影响离线积压规则。机器草或通道离线期间积压的历史消息无论该项设为 0 还是 240 分钟，始终进入待发送队列等待人工决定。</strong>
            </p>
          </div>
        </div>

        {error && (
          <p
            role="alert"
            className="rounded-[9px] bg-[var(--status-danger-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-danger-fg)] break-words"
          >
            {error}
          </p>
        )}
        {!pending && conflict && (
          <p
            role="alert"
            className="rounded-[9px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)]"
          >
            设置冲突。已保留你的输入。
            {conflict === 'read'
              ? '请先核实服务器设置，再决定是否覆盖。'
              : '请对照上方已保存值，确认后只会覆盖你修改的字段。'}
          </p>
        )}
        {pending && (
          <p className="rounded-[9px] border border-border bg-surface-subtle px-3 py-2 text-xs leading-5 text-muted-foreground">
            {editor.cancelling
              ? '尚未收到撤销回执。请重试撤销，确认后再保存新修改。'
              : editor.retry
                ? '重试将使用原请求。服务器已处理过的请求不会重复写入。'
                : '请先撤销未执行的请求。已写入的设置不会自动回滚，新修改需要另行保存。'}
          </p>
        )}

        <SaveActions
          sticky
          dirty={editor.dirty}
          busy={busy}
          onDiscard={!pending && !conflict ? editor.discard : undefined}
        >
          {!pending && conflict && conflict !== 'read' && (
            <button type="button" className="btn-secondary" disabled={busy || !!loadError} onClick={editor.discard}>
              放弃修改并采用已保存值
            </button>
          )}
          {!pending && conflict && (
            <button type="button" className="btn-secondary" disabled={busy} onClick={editor.verify}>
              保留当前草稿并核实
            </button>
          )}
          <button type="submit" className="settings-save" disabled={saveDisabled}>
            {busy ? '处理中…' : saveLabel}
          </button>
        </SaveActions>
      </form>
    </div>
  )
}
