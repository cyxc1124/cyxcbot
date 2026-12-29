import { QueryObserver } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'
import type { PushBatch, PushReleaseResponse } from '../../api/types'
import {
  applyRecentPage, applyRunningPage, createPushClient, finishPushWrite, initialProgress, invalidatePush,
  keys, type PendingSnapshot, markSettled, mergeBatch, readPendingSnapshot, reconcileRelease, refreshPush, verifyRelease,
  rememberUnconfirmedAbort,
} from './queries'

const one = { id: 1, status: 'running' } as PushBatch
const two = { ...one, id: 2 }
const signal = new AbortController().signal
const pending = (cache: ReturnType<typeof createPushClient>) =>
  cache.getQueryData<PendingSnapshot<number>>(keys.pendingTotal)?.value

it('does not let a late summary replace a newer queue count', async () => {
  const cache = createPushClient()
  let finish!: () => void
  const delayed = new Promise<{ pending_count: number }>(resolve => {
    finish = () => resolve({ pending_count: 1 })
  })
  const first = readPendingSnapshot(cache, signal, () => delayed)
  await readPendingSnapshot(cache, signal, async () => ({ pending_total: 0 }))
  expect(pending(cache)).toBe(0)
  finish()
  await first
  expect(pending(cache)).toBe(0)
  const other = createPushClient()
  expect(pending(other)).toBeUndefined()
  await readPendingSnapshot(other, signal, () => delayed)
  expect(pending(other)).toBe(1)
  expect(pending(cache)).toBe(0)
  other.clear()
  cache.clear()
})

it('uses a successful summary during a failed list refresh and lets the list catch up', async () => {
  const cache = createPushClient()
  const key = [...keys.queue, 'x_tweet']
  const first = await cache.fetchQuery({
    queryKey: key, queryFn: () => readPendingSnapshot(cache, signal, async () => ({ pending_total: 0 })),
  })
  await readPendingSnapshot(cache, signal, async () => ({ pending_count: 2 }))
  await expect(cache.fetchQuery({
    queryKey: key, queryFn: () => readPendingSnapshot(cache, signal, async () => { throw new Error('503') }),
  })).rejects.toThrow('503')
  const cached = cache.getQueryData<typeof first>(key)
  expect(cached).toBe(first)
  expect(pending(cache)).toBe(2)
  await readPendingSnapshot(cache, signal, async () => ({ pending_total: 1 }))
  expect(pending(cache)).toBe(1)
  cache.clear()
})

it.each([[0, 1], [1, 0]])('retains the newest global count (%i to %i) across filter failures', async (before, after) => {
  const cache = createPushClient()
  const key = [...keys.queue, 'bilibili_dynamic']
  await readPendingSnapshot(cache, signal, async () => ({ pending_count: before }))
  await cache.fetchQuery({
    queryKey: key, queryFn: () => readPendingSnapshot(cache, signal, async () => ({ pending_total: after })),
  })
  cache.removeQueries({ queryKey: key })
  for (const next of [[...keys.queue, 'bilibili_live'], keys.summary]) {
    await expect(cache.fetchQuery({
      queryKey: next, queryFn: () => readPendingSnapshot(cache, signal, async () => { throw new Error('503') }),
    })).rejects.toThrow('503')
    expect(pending(cache)).toBe(after)
  }
  const canceled = new AbortController()
  const late = readPendingSnapshot(cache, canceled.signal, async () => ({ pending_total: before }))
  canceled.abort()
  await expect(late).rejects.toMatchObject({ name: 'AbortError' })
  expect(pending(cache)).toBe(after)
  cache.clear()
})

describe('push query isolation', () => {
  it.each(['aborted', 'failed', 'partial', 'completed'])('removes only the %s batch', status => {
    expect(mergeBatch([one, two], { ...one, status })).toEqual([two])
  })

  it('keeps a stopping batch visible and independent of other batch controls', () => {
    const stopping = { ...one, abort_requested: true }
    expect(mergeBatch([two, one], stopping)).toEqual([stopping, two])
  })

  it('projects the acknowledged status even if the next read fails', () => {
    const cache = createPushClient()
    cache.setQueryData(keys.running, [one, two])
    cache.setQueryData(keys.recent, { items: [one, two] })
    const aborted = { ...one, status: 'aborted' }
    finishPushWrite(cache, aborted)
    expect(cache.getQueryData(keys.running)).toEqual([two])
    expect(cache.getQueryData(keys.recent)).toEqual({ items: [aborted, two] })
    cache.clear()
  })

  it('ignores a late 202 after a completed poll removed the batch, even without recent history', () => {
    const cache = createPushClient()
    cache.setQueryData(keys.running, [two])
    finishPushWrite(cache, { ...one, abort_requested: true })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    cache.clear()
  })

  it('preserves a terminal recent status while the running read is behind', () => {
    const cache = createPushClient()
    const stopped = { ...one, status: 'completed' }
    cache.setQueryData(keys.running, [one, two])
    cache.setQueryData(keys.recent, { items: [stopped, two] })
    finishPushWrite(cache, { ...one, abort_requested: true })
    expect(cache.getQueryData(keys.recent)).toEqual({ items: [stopped, two] })
    cache.clear()
  })

  it.each([keys.running, keys.detail, keys.settings, keys.records, keys.summary, keys.queue])(
    'manual refresh replaces a stalled first read of %s/%s', async (...key) => {
      const cache = createPushClient()
      const signals: AbortSignal[] = []
      const query = new QueryObserver(cache, {
        queryKey: key, queryFn: ({ signal }) => {
          signals.push(signal)
          return signals.length === 1 ? new Promise<string>(() => {}) : Promise.resolve('new')
        },
      })
      const stop = query.subscribe(() => {})
      invalidatePush(cache)
      refreshPush(cache)
      await vi.waitFor(() => expect(query.getCurrentResult().data).toBe('new'))
      expect(signals).toHaveLength(2)
      expect(signals[0].aborted).toBe(true)
      expect(signals[1].aborted).toBe(false)
      stop()
      cache.clear()
    },
  )

  it.each([true, false])('coalesces settlements and writes behind a slow read (success: %s)', async success => {
    const cache = createPushClient()
    let settle!: () => void
    const first = new Promise<string>((resolve, reject) => {
      settle = () => success ? resolve('before') : reject(new Error('503'))
    })
    const signals: AbortSignal[] = []
    const query = new QueryObserver(cache, {
      queryKey: [...keys.records, 1], queryFn: ({ signal }) => {
        signals.push(signal)
        return signals.length === 1 ? first : Promise.resolve('fresh')
      },
    })
    const stop = query.subscribe(() => {})
    for (let i = 0; i < 5; i++) {
      invalidatePush(cache, keys.records)
      finishPushWrite(cache, { ...two, status: 'completed' })
    }
    expect(signals).toHaveLength(1)
    expect(signals[0].aborted).toBe(false)
    settle()
    await vi.waitFor(() => expect(query.getCurrentResult().data).toBe('fresh'))
    expect(signals).toHaveLength(2)
    stop()
    cache.clear()
  })

  it('ignores an old filter response after changing filters', async () => {
    const cache = createPushClient()
    let finish!: (s: string) => void
    let old!: AbortSignal
    const query = new QueryObserver(cache, {
      queryKey: [...keys.queue, 'all'],
      queryFn: ({ signal }) => {
        old = signal
        return new Promise<string>(resolve => { finish = resolve })
      },
    })
    const stop = query.subscribe(() => {})
    invalidatePush(cache)
    query.setOptions({ queryKey: [...keys.queue, 'x'], queryFn: async () => 'x' })
    expect(old.aborted).toBe(true)
    finish('all')
    await vi.waitFor(() => expect(query.getCurrentResult().data).toBe('x'))
    stop()
    cache.clear()
  })

  it('a stalled settings read does not block other queries or commands', async () => {
    const cache = createPushClient()
    const stall = new QueryObserver(cache, {
      queryKey: keys.settings,
      queryFn: ({ signal }) => new Promise<void>(resolve => signal.addEventListener('abort', () => resolve())),
    })
    const stop = stall.subscribe(() => {})
    const active = await cache.fetchQuery({ queryKey: keys.running, queryFn: async () => [one, two] })
    expect(active).toHaveLength(2)
    finishPushWrite(cache, { ...one, status: 'aborted' })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    expect(stall.getCurrentResult().isFetching).toBe(true)
    stop()
    cache.clear()
  })
})

describe('running batch pages', () => {
  const three = { ...one, id: 3 }
  const release = { batch: two, accepted_ids: [9], interval_seconds: 15, at_all: false, results: [] } satisfies PushReleaseResponse

  it('stops abort checks only for settled batches across running and recent pages', () => {
    const cache = createPushClient()
    applyRunningPage(cache, undefined, { items: [three, two], next_before_id: 2 })
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    for (const batch of [one, two, three]) rememberUnconfirmedAbort(cache, batch.id)
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    expect(cache.getQueryData(keys.unconfirmedAborts)).toEqual([1, 2])
    applyRecentPage(cache, { items: [{ ...two, status: 'aborted' }], next_before_id: null })
    expect(cache.getQueryData(keys.unconfirmedAborts)).toEqual([1])
    applyRunningPage(cache, 2, { items: [], next_before_id: null })
    expect(cache.getQueryData(keys.unconfirmedAborts)).toEqual([])
    cache.clear()
  })

  it.each([false, true])('keeps a settled release out of the running list (parallel batch: %s)', parallel => {
    const cache = createPushClient()
    const other = parallel ? [one] : []
    applyRunningPage(cache, undefined, { items: [two, ...other], next_before_id: null })
    applyRunningPage(cache, undefined, { items: other, next_before_id: null })
    expect(reconcileRelease(cache, release)).toEqual({ ...release, batch: null })
    finishPushWrite(cache, two)
    expect(cache.getQueryData(keys.running)).toEqual(other)
    finishPushWrite(cache, three)
    expect(cache.getQueryData(keys.running)).toEqual([three, ...other])
    cache.clear()
  })

  it('preserves the last known progress and terminal result when release returns late', () => {
    const cache = createPushClient()
    const stopping = { ...two, abort_requested: true }
    applyRunningPage(cache, undefined, { items: [stopping], next_before_id: null })
    applyRunningPage(cache, undefined, { items: [two], next_before_id: null })
    expect(reconcileRelease(cache, release).batch).toEqual(stopping)
    const aborted = { ...two, status: 'aborted' }
    cache.setQueryData(keys.recent, { items: [aborted] })
    markSettled(cache, [two.id])
    expect(reconcileRelease(cache, release).batch).toEqual(aborted)
    cache.removeQueries({ queryKey: keys.recent })
    applyRunningPage(cache, undefined, { items: [two], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([])
    expect(reconcileRelease(cache, release).batch).toBeNull()
    cache.clear()
  })

  it('retains the unread tail and applies settlement only inside the successful page', () => {
    const cache = createPushClient()
    applyRunningPage(cache, undefined, { items: [three, two], next_before_id: 2 })
    expect(cache.getQueryData(keys.running)).toEqual([three, two])
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    expect(cache.getQueryData(keys.running)).toEqual([two, one])
    finishPushWrite(cache, three)
    expect(cache.getQueryData(keys.running)).toEqual([two, one])
    applyRunningPage(cache, 2, { items: [], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    cache.clear()
  })

  it('immediately exposes recent batches and ignores omissions in an older running read', () => {
    const cache = createPushClient()
    const known = [one]
    applyRunningPage(cache, undefined, { items: known, next_before_id: null })
    applyRecentPage(cache, { items: [two], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([two, one])
    applyRunningPage(cache, undefined, { items: [], next_before_id: null }, known)
    expect(cache.getQueryData(keys.running)).toEqual([two])
    applyRunningPage(cache, undefined, { items: [], next_before_id: null }, [two])
    expect(applyRecentPage(cache, { items: [two, one], next_before_id: null }).items).toEqual([])
    expect(cache.getQueryData(keys.running)).toEqual([])
    cache.clear()
  })

  it('keeps the latest progress, then stopping and terminal states across all sources', () => {
    const cache = createPushClient()
    const previous = { ...two, updated_at: '2026-12-21T10:00:00' }
    const newer = { ...two, updated_at: '2026-12-21T10:00:01', completed_items: 1 }
    const stopping = { ...newer, execution_phase: 'stopping' as const }
    const aborted = { ...newer, status: 'aborted' }
    const recent = (batch: PushBatch) => applyRecentPage(cache, { items: [batch], next_before_id: null })
    const running = (batch: PushBatch) => applyRunningPage(cache, undefined, { items: [batch], next_before_id: null })
    running(newer)
    expect(recent(previous).items).toEqual([newer])
    finishPushWrite(cache, previous)
    expect(cache.getQueryData(keys.running)).toEqual([newer])
    recent(stopping)
    running(newer)
    expect(cache.getQueryData(keys.running)).toEqual([stopping])
    expect(recent(previous).items).toEqual([stopping])
    cache.setQueryData(keys.recent, recent(aborted))
    running(stopping)
    expect(recent(previous).items).toEqual([aborted])
    expect(cache.getQueryData(keys.running)).toEqual([])
    cache.clear()
  })

  it('finishes an outstanding tail during repeated insertions without accumulating cursors', () => {
    const cache = createPushClient()
    const cursors = () => cache.getQueryData<typeof initialProgress>(keys.progress)?.cursors
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    const query = new QueryObserver(cache, {
      queryKey: [...keys.running, 2], queryFn: () => new Promise<null>(() => {}),
    })
    const stop = query.subscribe(() => {})
    for (let id = 3; id < 30; id++) {
      applyRunningPage(cache, undefined, { items: [{ ...two, id }], next_before_id: id })
    }
    expect(cursors()).toEqual([2])
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    expect(cache.getQueryData<PushBatch[]>(keys.running)?.at(-1)).toEqual(one)
    stop()
    cache.clear()
  })

  it('lets a slow tail finish during repeated local aborts and follows up with fresh data', async () => {
    const cache = createPushClient()
    cache.setQueryDefaults(keys.progress, { gcTime: Infinity })
    cache.setQueryDefaults(keys.running, { gcTime: Infinity })
    applyRunningPage(cache, undefined, { items: [three, two], next_before_id: 2 })
    let finish!: () => void
    const first = new Promise<void>(resolve => { finish = resolve })
    const signals: AbortSignal[] = []
    const tail = new QueryObserver(cache, {
      queryKey: [...keys.running, 2],
      queryFn: async ({ signal }) => {
        signals.push(signal)
        if (signals.length === 1) await first
        signal.throwIfAborted()
        applyRunningPage(cache, 2, { items: [one], next_before_id: null })
        return null
      },
    })
    const stop = tail.subscribe(() => {})
    finishPushWrite(cache, { ...three, status: 'aborted' })
    finishPushWrite(cache, { ...two, abort_requested: true })
    expect(signals).toHaveLength(1)
    expect(signals[0].aborted).toBe(false)
    finish()
    await vi.waitFor(() => expect(signals).toHaveLength(2))
    expect(cache.getQueryData(keys.running)).toEqual([{ ...two, abort_requested: true }, one])
    stop()
    cache.clear()
  })

  it('preserves a pending tail when the first page shrinks, then moves past a failed cursor', async () => {
    const cache = createPushClient()
    const cursors = () => cache.getQueryData<typeof initialProgress>(keys.progress)?.cursors
    applyRunningPage(cache, undefined, { items: [three], next_before_id: 3 })
    const request = cache.fetchQuery({
      queryKey: [...keys.running, 3], queryFn: async () => { throw new Error('offline') },
    })
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    expect(cursors()).toEqual([3])
    await expect(request).rejects.toThrow('offline')
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    expect(cursors()).toEqual([2])
    cache.clear()
  })

  it('still polls the known third page when the new middle page fails', () => {
    const cache = createPushClient()
    applyRunningPage(cache, undefined, { items: [three], next_before_id: 3 })
    applyRunningPage(cache, 3, { items: [two], next_before_id: 2 })
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    const four = { ...one, id: 4 }
    applyRunningPage(cache, undefined, { items: [four], next_before_id: 4 })
    applyRunningPage(cache, 2, { items: [], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([four, three, two])
    applyRunningPage(cache, 4, { items: [three], next_before_id: 3 })
    applyRunningPage(cache, 3, { items: [two], next_before_id: null })
    expect(cache.getQueryData<typeof initialProgress>(keys.progress)?.cursors).toEqual([4, 3])
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([four, three, two])
    cache.clear()
  })

  it('discards a late tail only after another page has covered it', () => {
    const cache = createPushClient()
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    applyRunningPage(cache, undefined, { items: [three], next_before_id: 3 })
    applyRunningPage(cache, 3, { items: [two], next_before_id: null })
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([three, two])
    cache.clear()
  })
})

describe('manual release acknowledgement', () => {
  const ack = { batch: one, accepted_ids: [21] } as PushReleaseResponse
  it('reads the exact batch when another administrator stopped it before the POST returned', async () => {
    const client = createPushClient()
    const aborted = { ...one, status: 'aborted', abort_requested: true }
    const read = vi.fn(async () => aborted)
    const result = await verifyRelease(client, ack, read)
    expect(read).toHaveBeenCalledWith(1)
    expect(result.batch).toEqual(aborted)
    finishPushWrite(client, result.batch)
    applyRunningPage(client, undefined, { items: [one], next_before_id: null })
    expect(client.getQueryData(keys.running)).toEqual([])
    client.clear()
  })

  it('does not turn a failed status read into either a new batch or a rejected write', async () => {
    const client = createPushClient()
    const read = vi.fn(async () => { throw new Error('offline') })
    const result = await verifyRelease(client, ack, read)
    expect(result).toEqual({ ...ack, batch: null })
    expect(read).toHaveBeenCalledOnce()
    finishPushWrite(client, result.batch)
    expect(client.getQueryData(keys.running)).toBeUndefined()
    client.clear()
  })

  it('does not resurrect a batch if it settled during the follow-up GET', async () => {
    const client = createPushClient()
    const result = await verifyRelease(client, ack, async () => {
      markSettled(client, [one.id])
      return one
    })
    expect(result.batch).toBeNull()
    client.clear()
  })
})
