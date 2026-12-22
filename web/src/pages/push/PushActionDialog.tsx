import { ConfirmDialog } from '../../components/ConfirmDialog'
import { ReleaseDialog } from './ReleaseDialog'
import { summarizeSelection } from './pushHelpers'
import type { usePushAction } from './usePushAction'

type Props = { action: ReturnType<typeof usePushAction> }

export function PushActionDialog({ action }: Props) {
  const { draft, pending, submitting, close, submit } = action
  const error = pending?.error && `${pending.error}。请先返回列表核对批次和发送记录。再次确认将重试原命令，未受理的请求可能执行。`

  if (!draft) {
    if (!pending) return null
    const { kind, items } = pending.command
    return (
      <div role="status" className="space-y-2 rounded-xl bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-300">
        <p className="break-words">
          {kind === 'ignore' ? '忽略' : '放行'} {items.length} 条消息，{submitting ? '等待回执' : '结果未确认'}。
          {error || '请核实批次和发送记录，仍可中止运行中的批次。'}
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

  if (draft.kind !== 'ignore') {
    return (
      <ReleaseDialog
        key={draft.id}
        selection={draft.items}
        intervalSeconds={draft.intervalSeconds}
        submitting={submitting}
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
