import { useLayoutEffect, useRef, useState } from 'react'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { getPushQueueItem } from '../../api/client'
import type { ActionItem } from '../../utils/pendingPushAction'
import { PushCommandMessages } from './PushCommandMessages'
import { channelLabel, mediaStatusMeta, summarizeSelection, targetStatusMeta, targetTypeLabel } from './pushHelpers'

type MediaPreview = Pick<ActionItem, 'id' | 'media_status' | 'media_note' | 'release_blocked_reason'>

function mediaPreview({ id, media_status, media_note, release_blocked_reason }: ActionItem): MediaPreview {
  return { id, media_status, media_note: media_note ?? null, release_blocked_reason: release_blocked_reason ?? null }
}

type ReleaseDialogProps = {
  notice?: string
  selection: ActionItem[]
  intervalSeconds: number
  submitting: boolean
  originalAllowUncertain?: boolean
  error?: string
  retry?: boolean
  onCancel: () => void
  onConfirm: (allowUncertain: boolean) => void
}

export function ReleaseDialog({
  notice, selection, intervalSeconds, submitting, originalAllowUncertain, error, retry, onCancel, onConfirm,
}: ReleaseDialogProps) {
  const [confirmed, setConfirmed] = useState(false)
  const [media, setMedia] = useState(() => selection
    .filter(item => item.media_status === 'available' || mediaStatusMeta(item.media_status).isWarning)
    .map(mediaPreview))
  const [checking, setChecking] = useState(false)
  const [mediaNotice, setMediaNotice] = useState('')
  const request = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => request.current?.abort(), [])
  const warnings = media.filter(item => mediaStatusMeta(item.media_status).isWarning || item.release_blocked_reason)
  const summaries = new Map(selection.map(item => [item.id, item.summary || item.source_name || item.source_key]))
  const { itemCount, uniqueTargetCount, recipients } = summarizeSelection(selection)
  const uncertain = recipients.filter(({ target }) => target.status === 'uncertain')
  const offline = recipients.filter(({ target }) => target.channel_available === false)
  // 重放不能扩大原命令范围。原来包含待核实项时，即使另有失败目标，也必须重新核实。
  const includeUncertain = originalAllowUncertain ?? confirmed
  const canRelease = recipients.some(({ target }) =>
    target.channel_available !== false && (includeUncertain || target.status !== 'uncertain'),
  )
  const disabled = !canRelease || media.some(item => item.release_blocked_reason) ||
    selection.some((item) => item.handler_available === false || !!item.release_blocked_reason) ||
    (originalAllowUncertain === true && !confirmed)
  const loading = submitting || checking

  function handleClose() {
    request.current?.abort()
    onCancel()
  }

  async function confirm() {
    if (disabled || submitting || request.current) return
    // File loss does not bump the queue version. Recheck media without
    // substituting new recipients, versions or commands into this approval.
    if (media.length) {
      const controller = new AbortController()
      request.current = controller
      setChecking(true)
      try {
        const latest = await Promise.all(media.map(async item =>
          mediaPreview(await getPushQueueItem(item.id, controller.signal)),
        ))
        if (controller.signal.aborted) return
        if (latest.some((item, index) => item.id !== media[index].id || !item.media_status)) {
          setMediaNotice('无法核实媒体状态，本次未提交。请刷新后重试。')
          return
        }
        const changed = latest.some((item, index) => item.media_status !== media[index].media_status ||
          item.release_blocked_reason !== media[index].release_blocked_reason)
        // 刷新后不保留媒体说明，重新读到说明不代表文件状态发生了变化。
        if (changed || latest.some((item, index) => item.media_note !== media[index].media_note)) {
          setMedia(latest)
          setConfirmed(false)
          setMediaNotice(changed
            ? '媒体状态已变化，本次未提交。请核对最新内容后再确认。'
            : '已重新读取媒体说明，本次未提交。请核对后再确认。')
          return
        }
      } catch {
        if (!controller.signal.aborted) setMediaNotice('无法核实媒体状态，本次未提交。请刷新后重试。')
        return
      } finally {
        request.current = null
        if (!controller.signal.aborted) setChecking(false)
      }
    }
    setMediaNotice('')
    setConfirmed(false)
    onConfirm(includeUncertain)
  }

  return (
    <ConfirmDialog
      open
      title={retry ? '确认再次放行该消息' : '确认放行待发送消息'}
      message={
        <div className="space-y-3 leading-6 text-body">
          {notice && (
            <p
              role="status"
              className="rounded-[9px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)]"
            >
              {notice}
            </p>
          )}
          {mediaNotice && (
            <p
              role="alert"
              className="rounded-[9px] border border-[var(--status-warning-fg)]/25 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 font-medium text-[var(--status-warning-fg)]"
            >
              {mediaNotice}
            </p>
          )}
          {warnings.length > 0 && (
            <div
              role="alert"
              className="space-y-2 rounded-[10px] border border-[var(--status-warning-fg)]/25 bg-[var(--status-warning-bg)] p-3 text-xs leading-5 text-[var(--status-warning-fg)]"
            >
              <p className="font-medium">媒体不完整，放行后可能仅发送文字或剩余内容。</p>
              <ul className="max-h-36 space-y-1.5 overflow-y-auto">
                {warnings.map(item => (
                  <li key={item.id} className="break-words">
                    <span className="font-medium tabular-nums">
                      {`消息 #${item.id} · ${mediaStatusMeta(item.media_status).label}`}
                    </span>
                    {selection.length > 1 && <p className="line-clamp-2 opacity-90">{summaries.get(item.id)}</p>}
                    <p>{item.release_blocked_reason || item.media_note}</p>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {error ? <PushCommandMessages items={selection} /> : (
            retry && (
              <p className="line-clamp-3 rounded-[9px] border border-border bg-surface-subtle px-3 py-2 text-xs leading-5 text-body break-words">
                {selection[0]?.summary || selection[0]?.event_id}
              </p>
            )
          )}
          <p className="tabular-nums">
            {uncertain.length ? (error ? '原命令选择' : '已选') : '按原始时间从早到晚补发'} <strong className="font-semibold text-foreground">{itemCount}</strong> 条消息，
            涉及 <strong className="font-semibold text-foreground">{uniqueTargetCount}</strong> 个群或好友，共 <strong className="font-semibold text-foreground">{recipients.length}</strong> 次待投递。
          </p>
          <p className="text-xs leading-5 text-muted-foreground tabular-nums">
            {uncertain.length > 0 && '按原始时间从早到晚补发。'}同一目标跨插件发送间隔为 {intervalSeconds} 秒，关闭 @全体。仅向原计划中仍订阅且在线的目标投递，离线目标继续等待。
          </p>
          {offline.length > 0 && (
            <p className="rounded-[9px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)]">
              {offline.length === recipients.length
                ? '当前目标均离线，请在通道恢复后刷新列表，再决定是否放行。'
                : `其中 ${offline.length} 次投递的目标当前离线，提交时仍离线的目标将继续等待。`}
            </p>
          )}
          {(retry || error || uncertain.length > 0 || offline.length > 0) && (
            <div className="space-y-1.5 text-xs">
              <p className="font-medium text-foreground">{error ? '原命令的待决目标' : '待决目标'}</p>
              <ul className="max-h-36 divide-y divide-border/70 overflow-y-auto rounded-[9px] border border-border bg-surface-subtle px-3">
                {recipients.map(({ item, target }) => (
                  <li key={`${item.id}-${target.id}`} className="py-2 font-mono text-foreground break-all">
                    {itemCount > 1 && <span className="font-sans text-muted-foreground">消息 #{item.id} · </span>}
                    {channelLabel(target.channel)} · {targetTypeLabel(target.target_type)} {target.target_id}
                    <span className="ml-2 font-sans font-medium text-body">{targetStatusMeta(target.status).label}</span>
                    {target.channel_available === false && <span className="font-sans text-[var(--status-warning-fg)]"> · 离线</span>}
                    {target.status === 'uncertain' && !includeUncertain && <span className="font-sans text-muted-foreground"> · 本次不发</span>}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {uncertain.length > 0 && (
            <div className="space-y-2 rounded-[10px] border border-[var(--status-warning-fg)]/25 bg-[var(--status-warning-bg)] p-3 text-xs leading-5 text-[var(--status-warning-fg)]">
              <p>有 {uncertain.length} 次投递未获得完整回执，消息可能已送达。请先核实，避免重复发送。</p>
              {error && originalAllowUncertain === false ? (
                <p>原命令未放行待核实目标，重试时仍会跳过。</p>
              ) : (
                <>
                  {error && originalAllowUncertain === true
                    ? <p>原命令包含待核实目标，重试前须再次确认。</p>
                    : uncertain.length < recipients.length && <p>不勾选时，仅放行待发送和明确失败的目标。</p>}
                  <label className="flex cursor-pointer items-center gap-2 font-medium text-foreground">
                    <input
                      type="checkbox"
                      className="size-4 shrink-0 rounded border-input accent-primary"
                      checked={submitting ? includeUncertain : confirmed}
                      disabled={submitting || checking}
                      onChange={(event) => setConfirmed(event.target.checked)}
                    />
                    我已核实，确认重发这些消息
                  </label>
                </>
              )}
            </div>
          )}
          {submitting && (
            <p role="status" className="text-xs text-muted-foreground">
              返回列表不会撤销请求。可在列表核实进度或中止批次。
            </p>
          )}
        </div>
      }
      confirmLabel="确认放行"
      cancelLabel={submitting ? '返回列表' : '取消'}
      loading={loading}
      allowCloseWhileLoading
      error={error}
      confirmDisabled={disabled}
      confirmVariant="primary"
      onCancel={handleClose}
      onConfirm={() => void confirm()}
    />
  )
}
