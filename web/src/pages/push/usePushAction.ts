import { useState, type Dispatch, type SetStateAction } from 'react'
import { useOutletContext } from 'react-router-dom'
import { ApiClientError } from '../../api/client'
import type { PushQueueItem } from '../../api/types'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { actionStatusSummary, createCommandId, releaseFeedback } from './pushHelpers'
import type { useQueue } from './usePushQueries'

type Command = {
  id: string
  kind: 'release' | 'retry' | 'ignore'
  items: PushQueueItem[]
  intervalSeconds: number
  allowUncertain: boolean
}

export type PendingPushAction = { command: Command; error?: string }
type ActionState = [PendingPushAction | null, Dispatch<SetStateAction<PendingPushAction | null>>]
type Actions = Pick<ReturnType<typeof useQueue>, 'release' | 'ignore' | 'refresh'>

export function usePushAction({ release, ignore, refresh }: Actions, onStart?: () => void) {
  const { showToast } = useToast()
  // 确认框随页面关闭，已经发出的命令在待发送与发送记录之间共用。
  const [pending, setPending] = useOutletContext<ActionState>()
  const [draft, setDraft] = useState<Command | null>(null)
  const submitting = !!pending && !pending.error

  function open(kind: Command['kind'], items: PushQueueItem[], intervalSeconds = 0) {
    if (pending || !items.length) return
    setDraft({ id: createCommandId(), kind, items, intervalSeconds, allowUncertain: false })
  }

  async function submit(allowUncertain = false) {
    if (submitting || !draft) return
    // 重试永远采用首次确认的完整快照，不能从新列表、设置或选择中重建。
    const command = pending?.command ?? { ...draft, allowUncertain }
    const { id, items, kind, intervalSeconds } = command
    setPending({ command })
    if (!pending) onStart?.()
    try {
      if (kind === 'ignore') {
        const res = await ignore.mutateAsync([items, '', id])
        const conflicts = res.results.filter(r => r.status !== 'ignored')
        if (res.ignored_ids.length) {
          const summary = `已忽略 ${res.ignored_ids.length} 条消息的待处理目标${actionStatusSummary(res.results)}`
          if (conflicts.length) showToast('info', `${summary}。${conflicts.length} 条状态已变化（${conflicts[0].message}）`)
          else showToast('success', summary)
        } else {
          showToast('error', conflicts[0]?.message || '所选消息已处理，请核对发送记录')
        }
      } else {
        const res = await release.mutateAsync([items, id, command.allowUncertain, intervalSeconds])
        showToast(...releaseFeedback(res))
      }
    } catch (err) {
      const message = formatApiError(err, kind === 'ignore' ? '忽略请求异常' : '放行请求异常')
      // 拒绝本次重试不能证明先前超时的请求未写入。
      if (kind !== 'ignore' && err instanceof ApiClientError && err.status === 409 && err.code === 'push_interval_conflict') {
        // A replay can report an old interval. Only the refusal is final.
        showToast('error', '因补发间隔变化，原放行请求已拒绝。请核对最新间隔后重新选择。')
      } else if (!pending && err instanceof ApiClientError && err.status >= 400 && err.status < 500 && err.status !== 408) {
        showToast('error', message)
      } else {
        setPending({ command, error: message })
        return
      }
    }
    setPending(null)
    setDraft(null)
  }

  return {
    open, draft, pending, submitting, submit,
    close() {
      setDraft(null)
      if (pending) refresh()
    },
    review() {
      if (pending?.error) setDraft(pending.command)
    },
    dismiss() {
      if (pending?.error) setPending(null)
    },
  }
}
