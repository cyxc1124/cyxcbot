import { ConfirmDialog } from '../../components/ConfirmDialog'
import { PushCommandMessages } from './PushCommandMessages'
import { ReleaseDialog } from './ReleaseDialog'
import { summarizeSelection } from './pushHelpers'
import type { usePushAction } from './usePushAction'

type Props = { selectionChanged?: boolean; stale?: boolean; action: ReturnType<typeof usePushAction> }

export function PushActionDialog({ action, stale, selectionChanged }: Props) {
  const { draft, pending, submitting, close, submit } = action
  const error = pending?.error && `${pending.error}。请核对批次和发送记录。若原请求未受理，重试可能执行这次操作。`

  if (!draft) {
    if (!pending) return null
    const { kind, items } = pending.command
    return (
      <div role="status" className="space-y-2 rounded-xl bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-300">
        <p className="break-words">
          {kind === 'ignore' ? '忽略' : '放行'} {items.length} 条消息。
          {submitting
            ? '正在等待回执，仍可中止运行中的批次。'
            : '结果未确认，请核对批次和发送记录。若原请求未受理，重试可能执行这次操作。'}
        </p>
        {!submitting && (
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn-secondary" onClick={action.review}>核对原命令并重试</button>
            <button type="button" className="btn-ghost" onClick={action.dismiss}>已核实，关闭提示</button>
          </div>
        )}
      </div>
    )
  }

  if (stale && !pending) {
    return <ConfirmDialog open title="消息或设置已变化" message="请关闭此窗口，刷新并重新核对后再操作。" confirmDisabled
      confirmLabel="等待核对" cancelLabel="关闭" onCancel={close} onConfirm={close} />
  }

  const notice = selectionChanged && !pending
    ? '部分消息已变化或移出当前页。仍按打开此窗口时的选择提交，服务器会跳过版本已变化的消息。'
    : undefined

  if (draft.kind !== 'ignore') {
    return (
      <ReleaseDialog
        key={draft.id}
        selection={draft.items}
        notice={notice}
        intervalSeconds={draft.intervalSeconds}
        submitting={submitting}
        originalAllowUncertain={pending?.command.allowUncertain}
        retry={draft.kind === 'retry'}
        error={error}
        onCancel={close}
        onConfirm={submit}
      />
    )
  }

  const summary = summarizeSelection(draft.items)
  return (
    <ConfirmDialog
      open
      title="确认忽略剩余待处理目标"
      message={
        <div className="space-y-2">
          {notice && <p role="status">{notice}</p>}
          {error && <PushCommandMessages items={draft.items} />}
          <p>
            仅忽略所选 {summary.itemCount} 条消息中尚未放行的目标，
            涉及 {summary.uniqueTargetCount} 个群或好友，共 {summary.recipients.length} 次待投递。
          </p>
          <p>已放行的目标会继续投递。如需停止人工补发，请使用「中止批次」。</p>
          {submitting && <p role="status">返回列表不会撤销请求。</p>}
        </div>
      }
      confirmLabel="确认忽略"
      cancelLabel={submitting ? '返回列表' : '取消'}
      loading={submitting}
      allowCloseWhileLoading
      error={error}
      onCancel={close}
      onConfirm={() => void submit()}
    />
  )
}
