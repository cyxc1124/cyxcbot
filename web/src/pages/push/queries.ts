import { QueryClient, type QueryKey } from '@tanstack/react-query'
import type { PushBatch, PushBatchListResponse, PushReleaseResponse } from '../../api/types'

export const ACTIVE_DELAY = 2000
export const DISCOVERY_DELAY = 10000
export const IDLE_DELAY = 30000

export const keys = {
  root: ['push'],
  running: ['push', 'running'],
  progress: ['push', 'progress'],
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

export const initialProgress = { cursors: [] as number[], settled: new Set<number>() }

function progress(client: QueryClient) {
  return client.getQueryData<typeof initialProgress>(keys.progress) ?? initialProgress
}

// 批次结束后不会再次运行。只在推送管理路由内保留 ID，避免迟到的放行、
// 中止或分页响应覆盖已确认的终态，即使该批次已移出最近十条记录。
export function markSettled(client: QueryClient, ids: number[]) {
  const { settled, cursors } = progress(client)
  if (!ids.some(id => !settled.has(id))) return
  const next = new Set([...settled, ...ids])
  client.setQueryData(keys.progress, { cursors, settled: next })
  client.setQueryData<PushBatch[]>(keys.running, rows => rows?.filter(b => !next.has(b.id)))
}

export function applyRunningPage(
  client: QueryClient, beforeId: number | undefined, page: PushBatchListResponse,
) {
  const { cursors, settled } = progress(client)
  const index = beforeId == null ? 0 : cursors.indexOf(beforeId) + 1
  if (beforeId != null && !index) return
  const next = page.next_before_id
  const current = client.getQueryData<PushBatch[]>(keys.running) ?? []
  const rows = new Map(page.items.filter(b => b.status === 'running' && !settled.has(b.id)).map(b => [b.id, b]))
  const ended: number[] = []
  for (const batch of current) {
    const row = rows.get(batch.id)
    // 成功页只证明 [next_before_id, before_id) 区间。保留尚未读到或读取失败的其他页。
    const covered = (beforeId == null || batch.id < beforeId) && (next == null || batch.id >= next)
    if (!row && covered) ended.push(batch.id)
    else if (!row || (isStopping(batch) && !isStopping(row))) rows.set(batch.id, batch)
  }
  const changed = (cursors[index] ?? null) !== (next ?? null)
  if (changed || ended.length) {
    client.setQueryData(keys.progress, {
      cursors: changed ? [...cursors.slice(0, index), ...(next == null ? [] : [next])] : cursors,
      settled: ended.length ? new Set([...settled, ...ended]) : settled,
    })
  }
  client.setQueryData(keys.running, [...rows.values()].sort((a, b) => b.id - a.id))
}

export function reconcileRelease(client: QueryClient, result: PushReleaseResponse): PushReleaseResponse {
  const { batch } = result
  if (batch?.status !== 'running') return result
  const recent = client.getQueryData<PushBatchListResponse>(keys.recent)?.items.find(b => b.id === batch.id)
  if (recent && recent.status !== 'running') return { ...result, batch: recent }
  if (progress(client).settled.has(batch.id)) return { ...result, batch: null }
  const active = client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batch.id)
  if (active && !isStopping(batch) && (isStopping(active) || active.updated_at > batch.updated_at)) {
    return { ...result, batch: active }
  }
  return result
}

// Explicit retries must replace even a stuck initial read. Signal cancellation
// protects the next request when an older response arrives after a mutation.
export function refreshPush(client: QueryClient, scope: QueryKey = keys.root, batch?: PushBatch | null) {
  if (batch?.status === 'running') {
    const active = client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batch.id)
    const recent = client.getQueryData<PushBatchListResponse>(keys.recent)?.items.find(b => b.id === batch.id)
    if (progress(client).settled.has(batch.id) || (recent && recent.status !== 'running')) return
    if ((!active && isStopping(batch)) || (active && isStopping(active) && !isStopping(batch))) return
  }
  void client.cancelQueries({ queryKey: scope })
  if (batch) {
    if (batch.status !== 'running') markSettled(client, [batch.id])
    else client.setQueryData<PushBatch[]>(keys.running, current => mergeBatch(current ?? [], batch))
    client.setQueryData<PushBatchListResponse>(keys.recent, current => current && ({
      ...current, items: current.items.map(row => row.id === batch.id ? batch : row),
    }))
  }
  void client.invalidateQueries({ queryKey: scope })
}
