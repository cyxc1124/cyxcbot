import { QueryObserver } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'
import type { PushBatch, PushReleaseResponse } from '../../api/types'
import { applyRunningPage, createPushClient, keys, markSettled, mergeBatch, reconcileRelease, refreshPush } from './queries'

const one = { id: 1, status: 'running' } as PushBatch
const two = { ...one, id: 2 }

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
    refreshPush(cache, keys.root, aborted)
    expect(cache.getQueryData(keys.running)).toEqual([two])
    expect(cache.getQueryData(keys.recent)).toEqual({ items: [aborted, two] })
    cache.clear()
  })

  it('ignores a late 202 after a completed poll removed the batch, even without recent history', () => {
    const cache = createPushClient()
    cache.setQueryData(keys.running, [two])
    refreshPush(cache, keys.root, { ...one, abort_requested: true })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    cache.clear()
  })

  it('preserves a terminal recent status while the running read is behind', () => {
    const cache = createPushClient()
    const stopped = { ...one, status: 'completed' }
    cache.setQueryData(keys.running, [one, two])
    cache.setQueryData(keys.recent, { items: [stopped, two] })
    refreshPush(cache, keys.root, { ...one, abort_requested: true })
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
      refreshPush(cache)
      await vi.waitFor(() => expect(query.getCurrentResult().data).toBe('new'))
      expect(signals).toHaveLength(2)
      expect(signals[0].aborted).toBe(true)
      expect(signals[1].aborted).toBe(false)
      stop()
      cache.clear()
    },
  )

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
    refreshPush(cache, keys.running, { ...one, status: 'aborted' })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    expect(stall.getCurrentResult().isFetching).toBe(true)
    stop()
    cache.clear()
  })
})

describe('running batch pages', () => {
  const three = { ...one, id: 3 }
  const release = { batch: two, accepted_ids: [9], interval_seconds: 15, at_all: false, results: [] } satisfies PushReleaseResponse

  it.each([false, true])('keeps a settled release out of the running list (parallel batch: %s)', parallel => {
    const cache = createPushClient()
    const other = parallel ? [one] : []
    applyRunningPage(cache, undefined, { items: [two, ...other], next_before_id: null })
    applyRunningPage(cache, undefined, { items: other, next_before_id: null })
    expect(reconcileRelease(cache, release)).toEqual({ ...release, batch: null })
    refreshPush(cache, keys.root, two)
    expect(cache.getQueryData(keys.running)).toEqual(other)
    refreshPush(cache, keys.root, three)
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
    refreshPush(cache, keys.root, three)
    expect(cache.getQueryData(keys.running)).toEqual([two, one])
    applyRunningPage(cache, 2, { items: [], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([two])
    cache.clear()
  })

  it('discards responses for cursors replaced by a new head page', () => {
    const cache = createPushClient()
    applyRunningPage(cache, undefined, { items: [two], next_before_id: 2 })
    applyRunningPage(cache, undefined, { items: [three], next_before_id: 3 })
    applyRunningPage(cache, 2, { items: [one], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([three, two])
    applyRunningPage(cache, 3, { items: [two, one], next_before_id: null })
    expect(cache.getQueryData(keys.running)).toEqual([three, two, one])
    cache.clear()
  })
})
