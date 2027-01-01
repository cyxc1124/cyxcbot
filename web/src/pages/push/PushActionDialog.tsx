import { ConfirmDialog } from '../../components/ConfirmDialog'
import { PushCommandMessages } from './PushCommandMessages'
import { ReleaseDialog } from './ReleaseDialog'
import { summarizeSelection } from './pushHelpers'
import type { usePushAction } from './usePushAction'

type Props = { selectionChanged?: boolean; stale?: boolean; action: ReturnType<typeof usePushAction> }

export function PushActionDialog({ action, stale, selectionChanged }: Props) {
  const { draft, pending, submitting, close, submit } = action
  const storageWarning = pending?.memoryOnly ? '浏览器无法暂存本次操作。刷新或关闭标签页将失去原命令的重试入口，请先核实。' : ''
  const error = pending?.error && `${pending.error}。请核对批次和发送记录。若原请求未受理，重试可能执行这次操作。${storageWarning}`

  if (!draft) {
    if (!pending) return null
    const { kind, items } = pending.command
    return (
      <div
        role="status"
        className="space-y-2.5 rounded-[11px] border border-[var(--status-warning-fg)]/25 bg-[var(--status-warning-bg)] px-4 py-3 text-sm text-[var(--status-warning-fg)]"
      >
        <p className="leading-6 break-words tabular-nums">
          {kind === 'ignore' ? '忽略' : '放行'} {items.length} 条消息。
          {submitting
            ? '正在等待回执，仍可中止运行中的批次。'
            : '结果未确认，请核对批次和发送记录。若原请求未受理，重试可能执行这次操作。'}
        </p>
        {storageWarning && <p>{storageWarning}</p>}
        {!submitting && (
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn-secondary btn-compact" onClick={action.review}>
              核对原命令并重试
            </button>
            <button
              type="button"
              className="btn-ghost btn-compact text-[var(--status-warning-fg)] hover:bg-black/5 hover:text-[var(--status-warning-fg)] dark:hover:bg-white/10"
              onClick={action.dismiss}
            >
              已核实，关闭提示
            </button>
          </div>
        )}
      </div>
    )
  }

  if (stale && !pending) {
    return (
      <ConfirmDialog
        open
        title="消息或设置已变化"
        message="请关闭此窗口，刷新并重新核对后再操作。"
        confirmDisabled
        confirmVariant="primary"
        confirmLabel="等待核对"
        cancelLabel="关闭"
        onCancel={close}
        onConfirm={close}
      />
    )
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
        <div className="space-y-2.5 text-sm leading-6 text-body">
          {notice && (
            <p
              role="status"
              className="rounded-[9px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3 py-2 text-xs leading-5 text-[var(--status-warning-fg)]"
            >
              {notice}
            </p>
          )}
          {error && <PushCommandMessages items={draft.items} />}
          <p className="tabular-nums">
            仅忽略所选 {summary.itemCount} 条消息中尚未放行的目标，
            涉及 {summary.uniqueTargetCount} 个群或好友，共 {summary.recipients.length} 次待投递。
          </p>
          <p className="text-xs leading-5 text-muted-foreground">
            已放行的目标会继续投递。如需停止人工补发，请使用「中止批次」。
          </p>
          {submitting && (
            <p role="status" className="text-xs text-muted-foreground">
              返回列表不会撤销请求。
            </p>
          )}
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
