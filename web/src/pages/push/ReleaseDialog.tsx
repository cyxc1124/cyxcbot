import { useState } from 'react'
import type { PushQueueItem } from '../../api/types'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { PushCommandMessages } from './PushCommandMessages'
import { channelLabel, summarizeSelection, targetStatusMeta, targetTypeLabel } from './pushHelpers'

type ReleaseDialogProps = {
  notice?: string
  selection: PushQueueItem[]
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
  const { itemCount, uniqueTargetCount, recipients } = summarizeSelection(selection)
  const uncertain = recipients.filter(({ target }) => target.status === 'uncertain')
  const offline = recipients.filter(({ target }) => target.channel_available === false)
  // 重放不能扩大原命令范围。原来包含待核实项时，即使另有失败目标，也必须重新核实。
  const includeUncertain = originalAllowUncertain ?? confirmed
  const canRelease = recipients.some(({ target }) =>
    target.channel_available !== false && (includeUncertain || target.status !== 'uncertain'),
  )
  const disabled = !canRelease ||
    selection.some((item) => item.handler_available === false || !!item.release_blocked_reason) ||
    (originalAllowUncertain === true && !confirmed)

  return (
    <ConfirmDialog
      open
      title={retry ? '确认再次放行该消息' : '确认放行待发送消息'}
      message={
        <div className="space-y-3">
          {notice && <p role="status">{notice}</p>}
          {error ? <PushCommandMessages items={selection} /> : (
            retry && <p className="line-clamp-3 break-words">{selection[0]?.summary || selection[0]?.event_id}</p>
          )}
          <p>
            {uncertain.length ? (error ? '原命令选择' : '已选') : '按原始时间从早到晚补发'} <strong className="text-foreground">{itemCount}</strong> 条消息，
            涉及 <strong className="text-foreground">{uniqueTargetCount}</strong> 个群或好友，共 <strong className="text-foreground">{recipients.length}</strong> 次待投递。
          </p>
          <p>{uncertain.length > 0 && '按原始时间从早到晚补发。'}同一目标跨插件发送间隔为 {intervalSeconds} 秒，关闭 @全体。仅向原计划中仍订阅且在线的目标投递，离线目标继续等待。</p>
          {offline.length > 0 && (
            <p className="text-amber-700 dark:text-amber-300">
              {offline.length === recipients.length
                ? '当前目标均离线，请在通道恢复后刷新列表，再决定是否放行。'
                : `其中 ${offline.length} 次投递的目标当前离线，提交时仍离线的目标将继续等待。`}
            </p>
          )}
          {(retry || error || uncertain.length > 0 || offline.length > 0) && (
            <div className="space-y-1">
              <p className="font-medium text-foreground">{error ? '原命令的待决目标' : '待决目标'}</p>
              <ul className="max-h-32 divide-y divide-border overflow-auto rounded-lg border border-border px-3">
                {recipients.map(({ item, target }) => (
                  <li key={`${item.id}-${target.id}`} className="break-all py-2">
                    {itemCount > 1 && <span>消息 #{item.id} · </span>}
                    {channelLabel(target.channel)} · {targetTypeLabel(target.target_type)} {target.target_id}
                    <span className="ml-2 font-medium">{targetStatusMeta(target.status).label}</span>
                    {target.channel_available === false && <span> · 离线</span>}
                    {target.status === 'uncertain' && !includeUncertain && <span> · 本次不发</span>}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {uncertain.length > 0 && (
            <div className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-800 dark:text-amber-300">
              <p>有 {uncertain.length} 次投递未获得完整回执，消息可能已送达。请先核实，避免重复发送。</p>
              {error && originalAllowUncertain === false ? (
                <p>原命令未放行待核实目标，重试时仍会跳过。</p>
              ) : (
                <>
                  {error && originalAllowUncertain === true
                    ? <p>原命令包含待核实目标，重试前须再次确认。</p>
                    : uncertain.length < recipients.length && <p>不勾选时，仅放行待发送和明确失败的目标。</p>}
                  <label className="flex cursor-pointer items-center gap-2">
                    <input type="checkbox" checked={submitting ? includeUncertain : confirmed} disabled={submitting}
                      onChange={(event) => setConfirmed(event.target.checked)} />
                    我已核实，确认重发这些消息
                  </label>
                </>
              )}
            </div>
          )}
          {submitting && <p role="status">返回列表不会撤销请求。可在列表核实进度或中止批次。</p>}
        </div>
      }
      confirmLabel="确认放行"
      cancelLabel={submitting ? '返回列表' : '取消'}
      loading={submitting}
      allowCloseWhileLoading
      error={error}
      confirmDisabled={disabled}
      onCancel={onCancel}
      onConfirm={() => {
        if (disabled || submitting) return
        setConfirmed(false)
        onConfirm(includeUncertain)
      }}
    />
  )
}
