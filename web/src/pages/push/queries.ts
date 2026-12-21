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

// Explicit retries must replace even a stuck initial read. Signal cancellation
// protects the next request when an older response arrives after a mutation.
export function refreshPush(client: QueryClient, scope: QueryKey = keys.root, batch?: PushBatch | null) {
  void client.cancelQueries({ queryKey: scope })
  if (batch) {
    client.setQueryData<PushBatch[]>(keys.running, current => mergeBatch(current ?? [], batch))
    client.setQueryData<PushBatchListResponse>(keys.recent, current => current && ({
      ...current, items: current.items.map(row => row.id === batch.id ? batch : row),
    }))
  }
  void client.invalidateQueries({ queryKey: scope })
}
