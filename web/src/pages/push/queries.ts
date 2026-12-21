import { QueryClient, type QueryKey } from '@tanstack/react-query'
import type { PushBatch, PushBatchListResponse } from '../../api/types'

export const ACTIVE_DELAY = 2000
export const DISCOVERY_DELAY = 10000
export const IDLE_DELAY = 30000

export const keys = {
  root: ['push'],
  running: ['push', 'running'],
  recent: ['push', 'recent'],
  summary: ['push', 'summary'],
  settings: ['push', 'settings'],
  queue: ['push', 'queue'],
  records: ['push', 'records'],
  detail: ['push', 'detail'],
} as const

export function createPushClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        gcTime: 0, retry: false, refetchOnWindowFocus: true,
        refetchIntervalInBackground: false,
      },
      mutations: { retry: false },
    },
  })
}

export function mergeBatch(list: PushBatch[], changed: PushBatch) {
  const rest = list.filter(item => item.id !== changed.id)
  return changed.status === 'running' ? [changed, ...rest] : rest
}

export function isStopping(batch: PushBatch) {
  return batch.abort_requested || batch.execution_phase === 'stopping'
}

// Explicit retries must replace even a stuck initial read. Signal cancellation
// protects the next request when an older response arrives after a mutation.
export function refreshPush(client: QueryClient, scope: QueryKey = keys.root, batch?: PushBatch | null) {
  if (batch?.status === 'running') {
    const active = client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batch.id)
    const recent = client.getQueryData<PushBatchListResponse>(keys.recent)?.items.find(b => b.id === batch.id)
    // 中止只作用于已有批次。轮询已确认结束时，迟到的 202 不能重新创建运行项。
    if ((recent && recent.status !== 'running') || (!active && isStopping(batch))) return
    if (active && isStopping(active) && !isStopping(batch)) return
  }
  void client.cancelQueries({ queryKey: scope })
  if (batch) {
    client.setQueryData<PushBatch[]>(keys.running, current => mergeBatch(current ?? [], batch))
    client.setQueryData<PushBatchListResponse>(keys.recent, current => current && ({
      ...current, items: current.items.map(row => row.id === batch.id ? batch : row),
    }))
  }
  void client.invalidateQueries({ queryKey: scope })
}
