import { useEffect, useRef } from 'react'
import { queryOptions, skipToken, useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  getPushBatch, getPushBatches, getPushQueue, getPushRecords, getPushSettings,
  getPushSummary, getRunningPushBatchPage, ignorePushItems, releasePushItems,
} from '../../api/client'
import type { PushBatch } from '../../api/types'
import { formatApiError } from '../../utils/apiError'
import {
  ACTIVE_DELAY, DISCOVERY_DELAY, IDLE_DELAY, applyRecentPage, applyRunningPage,
  finishPushWrite, initialProgress, invalidatePush, isStopping, keys, type PendingSnapshot, readPendingSnapshot,
  refreshPush, resolveAbort, verifyRelease,
} from './queries'

const empty: PushBatch[] = []

function useActivity(hint: boolean) {
  const client = useQueryClient()
  // 队列和记录共用已知批次。各游标独立轮询和重试，离开页面时取消尚未完成的读取。
  const { data: batches = empty } = useQuery<PushBatch[]>({
    queryKey: keys.running, queryFn: skipToken, gcTime: Infinity,
  })
  const { data: unconfirmedAborts = [] } = useQuery<number[]>({
    queryKey: keys.unconfirmedAborts, queryFn: skipToken, gcTime: Infinity,
  })
  const checked = useQueries({
    queries: unconfirmedAborts.map(id => queryOptions({
      queryKey: [...keys.abortCheck, id],
      queryFn: async ({ signal }) => {
        const batch = await getPushBatch(id, signal)
        signal.throwIfAborted()
        return batch
      },
      refetchInterval: ACTIVE_DELAY,
    })),
  })
  useEffect(() => {
    for (const { data: batch } of checked) {
      if (batch && (batch.status !== 'running' || isStopping(batch))) {
        finishPushWrite(client, batch)
        resolveAbort(client, batch.id)
      }
    }
  }, [checked, client])
  const { data: { cursors } = initialProgress } = useQuery<typeof initialProgress>({
    queryKey: keys.progress, queryFn: skipToken, gcTime: Infinity,
  })
  const pages = useQueries({
    queries: [undefined, ...cursors].map(beforeId => queryOptions({
      queryKey: [...keys.running, beforeId],
      queryFn: async ({ signal }) => {
        const known = client.getQueryData<PushBatch[]>(keys.running) ?? empty
        const page = await getRunningPushBatchPage(beforeId, signal)
        signal.throwIfAborted()
        applyRunningPage(client, beforeId, page, known)
        return null
      },
      refetchInterval: q => q.state.error || hint || batches.length || cursors.length ? ACTIVE_DELAY : DISCOVERY_DELAY,
    })),
  })
  const failed = pages.find(page => page.error)?.error
  const batchNotice = failed
    ? '运行批次列表不完整，部分状态可能已过期。将自动重试读取失败的页面。'
    : pages.some(page => page.isPending) && (hint || batches.length || cursors.length)
      ? '正在核实运行批次，当前列表可能不完整。' : ''
  const settings = useQuery({
    queryKey: keys.settings,
    queryFn: ({ signal }) => getPushSettings(signal),
    refetchInterval: IDLE_DELAY,
  })
  const previous = useRef<PushBatch[]>(empty)
  useEffect(() => {
    const prior = previous.current
    previous.current = batches
    const current = new Set(batches.map(b => b.id))
    if (prior.some(batch => !current.has(batch.id))) {
      // Polls started before settlement can contain the old queue or records.
      for (const key of [keys.queue, keys.summary, keys.records, keys.recent, keys.detail]) {
        invalidatePush(client, key)
      }
    }
  }, [client, batches])

  const refresh = () => refreshPush(client)
  const finishWrite = (batch?: PushBatch | null) => finishPushWrite(client, batch)
  const release = useMutation({
    networkMode: 'always',
    mutationFn: async (args: Parameters<typeof releasePushItems>) =>
      verifyRelease(client, await releasePushItems(...args), getPushBatch),
    onSettled: result => finishWrite(result?.batch),
  })
  const ignore = useMutation({
    networkMode: 'always',
    mutationFn: (args: Parameters<typeof ignorePushItems>) => ignorePushItems(...args),
    onSettled: () => finishWrite(),
  })
  return {
    runningBatches: batches, batchNotice, settings: settings.isError ? undefined : settings.data, refresh, finishWrite,
    release, ignore, delay: batches.length || hint ? ACTIVE_DELAY : IDLE_DELAY,
    error: failed || settings.error,
  }
}

export function useQueue(params: Parameters<typeof getPushQueue>[0]) {
  const client = useQueryClient()
  const { data: total } = useQuery<PendingSnapshot<number>>({
    queryKey: keys.pendingTotal, queryFn: skipToken, gcTime: Infinity,
  })
  const summary = useQuery({
    queryKey: keys.summary,
    queryFn: ({ signal }) => readPendingSnapshot(client, signal, () => getPushSummary(signal)),
    refetchInterval: q => q.state.data?.value.active_batches ? ACTIVE_DELAY : DISCOVERY_DELAY,
  })
  const activity = useActivity(!!summary.data?.value.active_batches)
  const queue = useQuery({
    queryKey: [...keys.queue, params],
    queryFn: ({ signal }) => readPendingSnapshot(client, signal, () => getPushQueue(params, signal)),
    refetchInterval: activity.delay,
  })
  const pendingTotal = total?.value
  const snapshot = queue.data?.value
  const countChanged = snapshot?.pending_total != null && pendingTotal !== snapshot.pending_total
  const channels = summary.data?.value.channels
  const availabilityChanged = !!(channels && summary.data && queue.data && summary.data.order > queue.data.order &&
    snapshot?.items.some(item => item.targets.some(target => {
      const channel = channels[target.channel]
      return channel && target.channel_available !== channel.available
    })))
  const outdated = countChanged || availabilityChanged
  const { refetch } = queue
  useEffect(() => {
    // 不取消慢请求。旧列表返回后仍与新摘要不符才补读，失败则等下一次轮询。
    if (outdated) void refetch({ cancelRefetch: false })
  }, [outdated, queue.data?.order, summary.data?.order, refetch])
  const error = queue.error || summary.error || activity.error
  return {
    ...activity, queue: queue.data?.value, summary: summary.data?.value, pendingTotal, outdated, listFailed: queue.isError,
    loading: queue.isPending, error: error ? formatApiError(error, '加载待发送队列失败') : '',
  }
}

export function useRecords(params: Parameters<typeof getPushRecords>[0]) {
  const client = useQueryClient()
  const recent = useQuery({
    queryKey: keys.recent,
    queryFn: async ({ signal }) => {
      const page = await getPushBatches({ limit: 10 }, signal)
      signal.throwIfAborted()
      return applyRecentPage(client, page)
    },
    refetchInterval: q => q.state.error || q.state.data?.items.some(b => b.status === 'running') ? ACTIVE_DELAY : DISCOVERY_DELAY,
  })
  const activity = useActivity(!!recent.data?.items.some(b => b.status === 'running'))
  const records = useQuery({
    queryKey: [...keys.records, params],
    queryFn: ({ signal }) => getPushRecords(params, signal),
    refetchInterval: activity.delay,
  })
  const error = records.error || recent.error || activity.error
  return {
    ...activity, data: records.data, listFailed: records.isError,
    batches: recent.data?.items.flatMap(b => {
      if (b.status !== 'running') return [b]
      const active = activity.runningBatches.find(row => row.id === b.id)
      return active ? [active] : []
    }) ?? empty,
    loading: records.isPending, error: error ? formatApiError(error, '加载发送记录失败') : '',
  }
}
