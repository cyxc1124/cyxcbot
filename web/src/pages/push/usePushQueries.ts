import { useEffect, useMemo, useRef } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  getPushBatches, getPushQueue, getPushRecords, getPushSettings,
  getPushSummary, getRunningPushBatches, ignorePushItems, releasePushItems,
} from '../../api/client'
import type { PushBatch } from '../../api/types'
import { formatApiError } from '../../utils/apiError'
import { ACTIVE_DELAY, DISCOVERY_DELAY, IDLE_DELAY, keys, refreshPush } from './queries'

const empty: PushBatch[] = []

function useActivity(hint: boolean, recent: PushBatch[] = empty) {
  const client = useQueryClient()
  const running = useQuery({
    queryKey: keys.running,
    queryFn: ({ signal }) => getRunningPushBatches(signal),
    refetchInterval: q => hint || q.state.error || q.state.data?.length ? ACTIVE_DELAY : DISCOVERY_DELAY,
  })
  const settings = useQuery({
    queryKey: keys.settings,
    queryFn: ({ signal }) => getPushSettings(signal),
    refetchInterval: IDLE_DELAY,
  })
  // 最近批次与运行列表独立轮询，慢分页尚未结束时也要尊重已知终态。
  const batches = useMemo(() => (running.data ?? empty).filter(batch =>
    !recent.some(row => row.id === batch.id && row.status !== 'running')), [running.data, recent])
  const previous = useRef<PushBatch[]>(empty)
  useEffect(() => {
    const prior = previous.current
    previous.current = batches
    const current = new Set(batches.map(b => b.id))
    if (prior.some(batch => !current.has(batch.id))) {
      // Polls started before settlement can contain the old queue or records.
      for (const key of [keys.queue, keys.summary, keys.records, keys.recent, keys.detail]) {
        refreshPush(client, key)
      }
    }
  }, [client, batches])

  const refresh = () => refreshPush(client)
  const finishWrite = (batch?: PushBatch | null) => refreshPush(client, keys.root, batch)
  const release = useMutation({
    mutationFn: (args: Parameters<typeof releasePushItems>) => releasePushItems(...args),
    onSettled: result => finishWrite(result?.batch),
  })
  return {
    runningBatches: batches, settings: settings.data, refresh, finishWrite,
    release, delay: batches.length || hint ? ACTIVE_DELAY : IDLE_DELAY,
    error: running.error || settings.error,
  }
}

export function useQueue(params: Parameters<typeof getPushQueue>[0]) {
  const client = useQueryClient()
  const summary = useQuery({
    queryKey: keys.summary,
    queryFn: ({ signal }) => getPushSummary(signal),
    refetchInterval: q => q.state.data?.active_batches ? ACTIVE_DELAY : DISCOVERY_DELAY,
  })
  const activity = useActivity(!!summary.data?.active_batches)
  const queue = useQuery({
    queryKey: [...keys.queue, params],
    queryFn: ({ signal }) => getPushQueue(params, signal),
    refetchInterval: activity.delay,
  })
  const ignore = useMutation({
    mutationFn: (args: Parameters<typeof ignorePushItems>) => ignorePushItems(...args),
    onSettled: () => refreshPush(client),
  })
  const error = queue.error || summary.error || activity.error
  return {
    ...activity, queue: queue.data, summary: summary.data, ignore,
    loading: queue.isPending, error: error ? formatApiError(error, '加载待发送队列失败') : '',
  }
}

export function useRecords(params: Parameters<typeof getPushRecords>[0]) {
  const recent = useQuery({
    queryKey: keys.recent,
    queryFn: ({ signal }) => getPushBatches({ limit: 10 }, signal),
    refetchInterval: q => q.state.error || q.state.data?.items.some(b => b.status === 'running') ? ACTIVE_DELAY : DISCOVERY_DELAY,
  })
  const activity = useActivity(!!recent.data?.items.some(b => b.status === 'running'), recent.data?.items)
  const records = useQuery({
    queryKey: [...keys.records, params],
    queryFn: ({ signal }) => getPushRecords(params, signal),
    refetchInterval: activity.delay,
  })
  const error = records.error || recent.error || activity.error
  return {
    ...activity, data: records.data, batches: recent.data?.items ?? empty,
    loading: records.isPending, error: error ? formatApiError(error, '加载发送记录失败') : '',
  }
}
