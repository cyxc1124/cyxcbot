import { QueryClient, type QueryKey } from '@tanstack/react-query'
import type { PushBatch, PushBatchListResponse, PushReleaseResponse } from '../../api/types'

export const ACTIVE_DELAY = 2000
export const DISCOVERY_DELAY = 10000
export const IDLE_DELAY = 30000

// 列表与摘要并行读取，按发起顺序比较成功快照。慢响应和失败重试都不能刷新旧快照的顺序。
let pendingReadOrder = 0
export type PendingSnapshot<T> = { order: number, value: T }

export async function readPendingSnapshot<T extends { pending_total: number } | { pending_count: number }>(
  client: QueryClient, signal: AbortSignal, read: () => Promise<T>,
): Promise<PendingSnapshot<T>> {
  const order = ++pendingReadOrder
  const value = await read()
  signal.throwIfAborted()
  // 切换筛选会回收旧列表，仅保留当前管理员最后一次成功读取的全局数量。
  const count = 'pending_total' in value ? value.pending_total : value.pending_count
  if (Number.isSafeInteger(count)) {
    client.setQueryData<PendingSnapshot<number>>(keys.pendingTotal, last =>
      last && last.order > order ? last : { order, value: count },
    )
  }
  return { order, value }
}

export const keys = {
  root: ['push'],
  running: ['push', 'running'],
  abort: ['push', 'abort'],
  unconfirmedAborts: ['push', 'unconfirmedAborts'],
  abortCheck: ['push', 'abortCheck'],
  progress: ['push', 'progress'],
  recent: ['push', 'recent'],
  summary: ['push', 'summary'],
  pendingTotal: ['push', 'pendingTotal'],
  settings: ['push', 'settings'],
  queue: ['push', 'queue'],
  records: ['push', 'records'],
  detail: ['push', 'detail'],
} as const

export function createPushClient() {
  const client = new QueryClient({
    defaultOptions: {
      queries: {
        gcTime: 0, retry: false, refetchOnWindowFocus: true,
        refetchIntervalInBackground: false,
      },
      mutations: { retry: false },
    },
  })
  // These facts outlive the individual tabs but never the authenticated route.
  for (const key of [keys.unconfirmedAborts, keys.progress, keys.pendingTotal]) {
    client.setQueryDefaults(key, { gcTime: Infinity })
  }
  return client
}

export function mergeBatch(list: PushBatch[], changed: PushBatch) {
  const rest = list.filter(item => item.id !== changed.id)
  return changed.status === 'running' ? [changed, ...rest] : rest
}

export function isStopping(batch: PushBatch) {
  return batch.abort_requested || batch.execution_phase === 'stopping'
}

export function rememberUnconfirmedAbort(client: QueryClient, id: number) {
  client.setQueryData<number[]>(keys.unconfirmedAborts, ids => ids?.includes(id) ? ids : [...(ids ?? []), id])
}

export function resolveAbort(client: QueryClient, ...ids: number[]) {
  if (!ids.length) return
  const resolved = new Set(ids)
  client.setQueryData<number[]>(keys.unconfirmedAborts, pending => pending?.filter(id => !resolved.has(id)))
}

// 运行列表、最近批次、写入回执可能乱序到达。中止不可逆，其他进度以更新时间为准。
function latestRunning(current: PushBatch | undefined, incoming: PushBatch) {
  if (!current) return incoming
  if (isStopping(current) !== isStopping(incoming)) return isStopping(current) ? current : incoming
  return current.updated_at > incoming.updated_at ? current : incoming
}

export const initialProgress = { cursors: [] as number[], settled: new Set<number>() }

function progress(client: QueryClient) {
  return client.getQueryData<typeof initialProgress>(keys.progress) ?? initialProgress
}

// 批次结束后不会再次运行。只在推送管理路由内保留 ID，避免迟到的放行、
// 中止或分页响应覆盖已确认的终态，即使该批次已移出最近十条记录。
export function markSettled(client: QueryClient, ids: number[]) {
  const { settled, cursors } = progress(client)
  resolveAbort(client, ...ids)
  if (!ids.some(id => !settled.has(id))) return
  const next = new Set([...settled, ...ids])
  client.setQueryData(keys.progress, { cursors, settled: next })
  client.setQueryData<PushBatch[]>(keys.running, rows => rows?.filter(b => !next.has(b.id)))
}

export function applyRecentPage(client: QueryClient, page: PushBatchListResponse) {
  markSettled(client, page.items.filter(b => b.status !== 'running').map(b => b.id))
  const { settled } = progress(client)
  const rows = new Map(client.getQueryData<PushBatch[]>(keys.running)?.map(b => [b.id, b]))
  const previous = client.getQueryData<PushBatchListResponse>(keys.recent)
  const items: PushBatch[] = []
  for (const batch of page.items) {
    if (batch.status !== 'running') items.push(batch)
    else if (settled.has(batch.id)) {
      const ended = previous?.items.find(b => b.id === batch.id && b.status !== 'running')
      if (ended) items.push(ended)
    } else {
      const active = latestRunning(rows.get(batch.id), batch)
      rows.set(batch.id, active)
      items.push(active)
    }
  }
  client.setQueryData(keys.running, [...rows.values()].sort((a, b) => b.id - a.id))
  return { ...page, items }
}

function advanceCursors(client: QueryClient, cursors: number[], index: number, next: number | null) {
  if ((cursors[index] ?? null) === (next ?? null)) return cursors
  const prefix = cursors.slice(0, index)
  if (next == null) return prefix
  // 只跳过已被本页完整覆盖的区间。边界两侧仍可能有独立读取的尾页。
  const remaining = cursors.slice(index)
  const overlap = remaining.findLastIndex(id => id >= next)
  const tail = remaining.slice(Math.max(0, overlap))
  if (tail[0] === next) return [...prefix, ...tail]
  if (tail.length) {
    const first = client.getQueryState([...keys.running, tail[0]])
    // 每个缺口只保留一个首次读取，持续增减时让慢页读完，失败后再换到最新边界。
    if (first?.fetchStatus === 'fetching' && !first.dataUpdatedAt) return [...prefix, ...tail]
    if (tail[0] > next || (first?.status === 'error' && !first.dataUpdatedAt)) tail.shift()
  }
  return [...prefix, next, ...tail]
}

export function applyRunningPage(
  client: QueryClient, beforeId: number | undefined, page: PushBatchListResponse, known?: PushBatch[],
) {
  const { cursors, settled } = progress(client)
  const index = beforeId == null ? 0 : cursors.indexOf(beforeId) + 1
  if (beforeId != null && !index) return
  const next = page.next_before_id
  const current = client.getQueryData<PushBatch[]>(keys.running) ?? []
  const rows = new Map(page.items.filter(b => b.status === 'running' && !settled.has(b.id)).map(b => [b.id, b]))
  const startedWith = known && current !== known ? new Set(known.map(b => b.id)) : null
  const ended: number[] = []
  for (const batch of current) {
    const row = rows.get(batch.id)
    // 本次快照无法证明请求发出后才从其他来源发现的批次已结束。
    const covered = (beforeId == null || batch.id < beforeId) && (next == null || batch.id >= next)
    if (!row && covered && (!startedWith || startedWith.has(batch.id))) ended.push(batch.id)
    else rows.set(batch.id, row ? latestRunning(batch, row) : batch)
  }
  const updated = advanceCursors(client, cursors, index, next)
  resolveAbort(client, ...ended)
  if (updated !== cursors || ended.length) {
    client.setQueryData(keys.progress, {
      cursors: updated,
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
  return { ...result, batch: latestRunning(active, batch) }
}

// A POST describes acceptance. A second administrator may have stopped the
// batch before its response arrives, even if we never saw it on the running page.
export async function verifyRelease(
  client: QueryClient, response: PushReleaseResponse, read: (id: number) => Promise<PushBatch>,
): Promise<PushReleaseResponse> {
  const result = reconcileRelease(client, response)
  const batch = result.batch
  if (!batch || batch.status !== 'running') return result
  try {
    const current = await read(batch.id)
    if (current.id === batch.id && ['running', 'completed', 'failed', 'partial', 'aborted'].includes(current.status)) {
      return reconcileRelease(client, { ...result, batch: current })
    }
  } catch {
    // Never retry a successful write because a status read failed.
  }
  const known = reconcileRelease(client, result)
  return known.batch?.status === 'running' ? { ...known, batch: null } : known
}

// 手动刷新可以替换卡住的首次读取。
export function refreshPush(client: QueryClient) {
  void client.cancelQueries({ queryKey: keys.root })
  void client.invalidateQueries({ queryKey: keys.root })
}

// 每个在途请求最多挂一次补读。不能等待整组查询，一页卡住时其他页仍需更新。
const queued = new WeakSet<Promise<unknown>>()

export function invalidatePush(client: QueryClient, scope: QueryKey = keys.root) {
  const filters = { queryKey: scope, type: 'active' as const }
  for (const query of client.getQueryCache().findAll({ ...filters, fetchStatus: 'fetching' })) {
    const request = query.promise
    if (!request || queued.has(request)) continue
    queued.add(request)
    const followUp = () => {
      if (query.isActive() && query.state.fetchStatus === 'idle') {
        void client.refetchQueries({ queryKey: query.queryKey, exact: true, type: 'active' }, { cancelRefetch: false })
      }
    }
    void request.then(followUp, followUp)
  }
  void client.invalidateQueries({ ...filters, fetchStatus: 'idle' }, { cancelRefetch: false })
}

export function finishPushWrite(client: QueryClient, batch?: PushBatch | null) {
  if (batch?.status === 'running') {
    const active = client.getQueryData<PushBatch[]>(keys.running)?.find(b => b.id === batch.id)
    const recent = client.getQueryData<PushBatchListResponse>(keys.recent)?.items.find(b => b.id === batch.id)
    if (progress(client).settled.has(batch.id) || (recent && recent.status !== 'running')) return
    if ((!active && isStopping(batch)) || latestRunning(active, batch) !== batch) return
  }
  if (batch) {
    if (isStopping(batch)) resolveAbort(client, batch.id)
    if (batch.status !== 'running') markSettled(client, [batch.id])
    else client.setQueryData<PushBatch[]>(keys.running, current => mergeBatch(current ?? [], batch))
    client.setQueryData<PushBatchListResponse>(keys.recent, current => current && ({
      ...current, items: current.items.map(row => row.id === batch.id ? batch : row),
    }))
  }
  invalidatePush(client)
}
