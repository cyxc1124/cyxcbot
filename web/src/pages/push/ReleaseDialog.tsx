import { useState } from 'react'
import type { PushQueueItem } from '../../api/types'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { channelLabel, summarizeSelection, targetStatusMeta, targetTypeLabel } from './pushHelpers'

type ReleaseDialogProps = {
  selection: PushQueueItem[]
  intervalSeconds: number
  submitting: boolean
  retry?: boolean
  onCancel: () => void
  onConfirm: (commandId: string, allowUncertain: boolean, expectedIntervalSeconds: number) => Promise<void>
}

// 在同一个确认框内重试网络请求时沿用操作 ID。
function createCommandId() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16).padStart(8, '0')).join('')
}

export function ReleaseDialog(props: ReleaseDialogProps) {
  const key = props.selection.map(({ id, version }) => `${id}:${version}`).join(',')
  return <ReleaseConfirmation key={key} {...props} />
}

function ReleaseConfirmation({ selection, intervalSeconds, submitting, retry, onCancel, onConfirm }: ReleaseDialogProps) {
  const [commandId] = useState(createCommandId)
  // 后台轮询不能改变本次确认和网络重试使用的间隔。
  const [expectedIntervalSeconds] = useState(intervalSeconds)
  const [confirmed, setConfirmed] = useState(false)
  const { itemCount, uniqueTargetCount } = summarizeSelection(selection)
  const recipients = selection.flatMap((item) =>
    item.targets
      .filter((t) => !t.owner_batch_id && ['pending', 'failed', 'uncertain'].includes(t.status))
      .map((target) => ({ item, target })),
  )
  const uncertain = recipients.filter(({ target }) => target.status === 'uncertain')
  const offline = recipients.filter(({ target }) => target.channel_available === false)
  const disabled = uniqueTargetCount === 0 || offline.length === recipients.length ||
    selection.some((item) => item.handler_available === false) || (uncertain.length > 0 && !confirmed)

  return (
    <ConfirmDialog
      open
      title={retry ? '确认再次放行该消息' : '确认放行待发送消息'}
      message={
        <div className="space-y-3">
          {retry && <p className="line-clamp-3 break-words">{selection[0]?.summary || selection[0]?.event_id}</p>}
          <p>
            即将按原始时间从早到晚补发 <strong className="text-foreground">{itemCount}</strong> 条消息，
            涉及 <strong className="text-foreground">{uniqueTargetCount}</strong> 个待投递目标。
          </p>
          <p>同一目标跨插件发送间隔为 {expectedIntervalSeconds} 秒，关闭 @全体。仅向原计划中仍订阅且在线的目标投递，离线目标继续等待。</p>
          {offline.length > 0 && (
            <p className="text-amber-700 dark:text-amber-300">
              {offline.length === recipients.length
                ? '当前目标均离线，请在通道恢复后刷新列表，再决定是否放行。'
                : `其中 ${offline.length} 个投递目标当前离线，提交时仍离线的目标将继续等待。`}
            </p>
          )}
          {(retry || uncertain.length > 0 || offline.length > 0) && (
            <div className="space-y-1">
              <p className="font-medium text-foreground">本次按当前待决范围放行</p>
              <ul className="max-h-32 divide-y divide-border overflow-auto rounded-lg border border-border px-3">
                {recipients.map(({ item, target }) => (
                  <li key={`${item.id}-${target.id}`} className="break-all py-2">
                    {itemCount > 1 && <span>消息 #{item.id} · </span>}
                    {channelLabel(target.channel)} · {targetTypeLabel(target.target_type)} {target.target_id}
                    <span className="ml-2 font-medium">{targetStatusMeta(target.status).label}</span>
                    {target.channel_available === false && <span> · 离线</span>}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {uncertain.length > 0 && (
            <div className="space-y-2 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-amber-800 dark:text-amber-300">
              <p>有 {uncertain.length} 次投递未获得完整回执，消息可能已送达。请先核实，避免重复发送。</p>
              <label className="flex cursor-pointer items-center gap-2">
                <input type="checkbox" checked={confirmed} disabled={submitting}
                  onChange={(event) => setConfirmed(event.target.checked)} />
                我已核实，确认重发这些消息
              </label>
            </div>
          )}
        </div>
      }
      confirmLabel="确认放行"
      cancelLabel="取消"
      loading={submitting}
      confirmDisabled={disabled}
      onCancel={onCancel}
      onConfirm={() => {
        if (!disabled && !submitting) void onConfirm(commandId, confirmed, expectedIntervalSeconds)
      }}
    />
  )
}
