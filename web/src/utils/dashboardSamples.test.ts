import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  MAX_CONTIGUOUS_GAP_MS,
  SAMPLE_TTL_MS,
  appendDashboardSample,
  buildDashboardSampleScope,
  clearDashboardSamples,
  computeCheckSlots,
  extractSparklineSegments,
  getDashboardSampleEpoch,
  pruneDashboardSamplesStorage,
  readDashboardSamples,
  splitValueUnit,
  type DashboardSample,
} from './dashboardSamples'

function sample(overrides: Partial<DashboardSample> & { ts: number }): DashboardSample {
  return {
    dynamicChecks: 100,
    liveChecks: 50,
    xChecks: 20,
    processCpuPercent: 3.5,
    processMemoryMb: 256,
    diskPercent: 40,
    ...overrides,
  }
}

describe('dashboardSamples', () => {
  let store: Map<string, string>
  let setItemSpy: ReturnType<typeof vi.fn>
  let removeItemSpy: ReturnType<typeof vi.fn>

  beforeEach(() => {
    store = new Map<string, string>()
    setItemSpy = vi.fn((key: string, value: string) => { store.set(key, value) })
    removeItemSpy = vi.fn((key: string) => { store.delete(key) })
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: setItemSpy,
      removeItem: removeItemSpy,
      clear: () => { store.clear() },
    })
    clearDashboardSamples()
    setItemSpy.mockClear()
    removeItemSpy.mockClear()
  })

  it('builds stable user scopes and refuses unscoped reads/writes', () => {
    expect(buildDashboardSampleScope(null)).toBe('')
    expect(buildDashboardSampleScope(undefined)).toBe('')
    expect(buildDashboardSampleScope({ id: 7, username: 'alice' })).toBe('user:7:alice')

    expect(appendDashboardSample('', sample({ ts: 10_000 }), 10_000)).toEqual([])
    expect(readDashboardSamples('', 10_000)).toEqual([])
    expect(store.size).toBe(0)
  })

  it('computes real check deltas and marks resets, missing values, and overlong gaps as non-zero anomalies', () => {
    expect(computeCheckSlots([], 'dynamicChecks')).toEqual([])
    expect(computeCheckSlots([sample({ ts: 1000, dynamicChecks: 100 })], 'dynamicChecks')).toEqual([])

    const series = [
      sample({ ts: 1000, dynamicChecks: 100 }),
      sample({ ts: 31_000, dynamicChecks: 112 }), // normal +12
      sample({ ts: 61_000, dynamicChecks: 112 }), // real 0 delta
      sample({ ts: 91_000, dynamicChecks: 4 }), // process restart counter reset -> must NOT be 0
      sample({ ts: 121_000, dynamicChecks: 9 }), // normal +5
      sample({ ts: 151_000, dynamicChecks: null }), // missing reading
      sample({ ts: 181_000, dynamicChecks: 20 }), // previous reading missing
      sample({ ts: 181_000 + MAX_CONTIGUOUS_GAP_MS + 1000, dynamicChecks: 80 }), // overlong gap (>90s)
      sample({ ts: 181_000 + MAX_CONTIGUOUS_GAP_MS + 31_000, dynamicChecks: 86 }), // normal +6
    ]

    expect(computeCheckSlots(series, 'dynamicChecks')).toEqual([
      { ts: 31_000, delta: 12, status: 'ok' },
      { ts: 61_000, delta: 0, status: 'ok' },
      { ts: 91_000, delta: null, status: 'reset' },
      { ts: 121_000, delta: 5, status: 'ok' },
      { ts: 151_000, delta: null, status: 'missing' },
      { ts: 181_000, delta: null, status: 'missing' },
      { ts: 181_000 + MAX_CONTIGUOUS_GAP_MS + 1000, delta: null, status: 'gap' },
      { ts: 181_000 + MAX_CONTIGUOUS_GAP_MS + 31_000, delta: 6, status: 'ok' },
    ])
  })

  it('breaks sparkline segments across missing readings and overlong gaps instead of drawing continuous lines', () => {
    const t0 = 100_000
    const gapOnly = [
      sample({ ts: t0, processCpuPercent: 5 }),
      sample({ ts: t0 + MAX_CONTIGUOUS_GAP_MS + 5000, processCpuPercent: 15 }),
    ]
    const gapOnlySeries = extractSparklineSegments(gapOnly, 'processCpuPercent')
    expect(gapOnlySeries.segments).toEqual([])
    expect(gapOnlySeries.isolatedPoints).toHaveLength(2)
    expect(gapOnlySeries.hasBreaks).toBe(true)

    const withMissing = [
      sample({ ts: t0, processCpuPercent: 2 }),
      sample({ ts: t0 + 30_000, processCpuPercent: 4 }),
      sample({ ts: t0 + 60_000, processCpuPercent: null }),
      sample({ ts: t0 + 90_000, processCpuPercent: 6 }),
      sample({ ts: t0 + 120_000, processCpuPercent: 8 }),
    ]
    const missingSeries = extractSparklineSegments(withMissing, 'processCpuPercent')
    expect(missingSeries.segments).toHaveLength(2)
    expect(missingSeries.segments[0].map((p) => p.value)).toEqual([2, 4])
    expect(missingSeries.segments[1].map((p) => p.value)).toEqual([6, 8])
    expect(missingSeries.hasBreaks).toBe(true)

    const withGap = [
      sample({ ts: t0, processMemoryMb: 200 }),
      sample({ ts: t0 + 30_000, processMemoryMb: 210 }),
      sample({ ts: t0 + 30_000 + MAX_CONTIGUOUS_GAP_MS + 10_000, processMemoryMb: 240 }),
      sample({ ts: t0 + 60_000 + MAX_CONTIGUOUS_GAP_MS + 10_000, processMemoryMb: 245 }),
    ]
    const gapSeries = extractSparklineSegments(withGap, 'processMemoryMb')
    expect(gapSeries.segments).toHaveLength(2)
    expect(gapSeries.segments[1][0].slotIndex - gapSeries.segments[0][1].slotIndex).toBeGreaterThan(1)
    expect(gapSeries.hasBreaks).toBe(true)
  })

  it('keeps readDashboardSamples completely read-only (no storage mutation during render) while pruning explicitly in effects', () => {
    const scopeA = buildDashboardSampleScope({ id: 1, username: 'alice' })
    const scopeB = buildDashboardSampleScope({ id: 2, username: 'bob' })
    const base = 1_000_000

    appendDashboardSample(scopeA, sample({ ts: base, dynamicChecks: 10 }), base)
    setItemSpy.mockClear()
    removeItemSpy.mockClear()

    // Reading as user B or after TTL must return [] WITHOUT touching sessionStorage during render
    expect(readDashboardSamples(scopeB, base + 5000)).toEqual([])
    expect(readDashboardSamples(scopeA, base + SAMPLE_TTL_MS + 5000)).toEqual([])
    expect(setItemSpy).not.toHaveBeenCalled()
    expect(removeItemSpy).not.toHaveBeenCalled()

    // Explicit effect-time pruning removes foreign-scope storage cleanly
    expect(pruneDashboardSamplesStorage(scopeB, base + 6000)).toEqual([])
    expect(store.size).toBe(0)
  })

  it('rejects late in-flight sample writebacks after logout/clear via session epoch', () => {
    const scopeA = buildDashboardSampleScope({ id: 1, username: 'alice' })
    const base = 2_000_000

    const epochBeforeLogout = getDashboardSampleEpoch()
    // Simulate logout occurring while a Dashboard request is still in flight
    clearDashboardSamples()
    expect(getDashboardSampleEpoch()).toBeGreaterThan(epochBeforeLogout)

    // Late response arriving with the old epoch must NOT write back to storage or memory
    const result = appendDashboardSample(
      scopeA,
      sample({ ts: base, dynamicChecks: 77 }),
      base,
      epochBeforeLogout,
    )
    expect(result).toEqual([])
    expect(store.size).toBe(0)
    expect(readDashboardSamples(scopeA, base + 1000)).toEqual([])
  })

  it('expires samples after TTL and deletes stale storage during effect/write maintenance', () => {
    const scope = buildDashboardSampleScope({ id: 1, username: 'admin' })
    const t0 = 5_000_000

    store.set('cyxcbot.dashboardSamples.v1', '[{"ts":1}]')
    appendDashboardSample(scope, sample({ ts: t0, dynamicChecks: 10 }), t0)
    appendDashboardSample(scope, sample({ ts: t0 + 20 * 60 * 1000, dynamicChecks: 25 }), t0 + 20 * 60 * 1000)

    expect(store.has('cyxcbot.dashboardSamples.v1')).toBe(false)

    // At t0 + 31 min, pure read returns only the unexpired sample
    const partial = readDashboardSamples(scope, t0 + SAMPLE_TTL_MS + 60_000)
    expect(partial).toHaveLength(1)
    expect(partial[0]?.dynamicChecks).toBe(25)

    // Explicit maintenance once fully expired deletes storage entry
    const expired = pruneDashboardSamplesStorage(scope, t0 + 20 * 60 * 1000 + SAMPLE_TTL_MS + 1000)
    expect(expired).toEqual([])
    expect(store.size).toBe(0)
  })

  it('deduplicates rapid samples within 5 seconds and caps buffer at 36 entries', () => {
    const scope = buildDashboardSampleScope({ id: 1, username: 'admin' })
    const t0 = 10_000_000

    appendDashboardSample(scope, sample({ ts: t0, dynamicChecks: 1 }), t0)
    appendDashboardSample(scope, sample({ ts: t0 + 2000, dynamicChecks: 2 }), t0 + 2000)
    expect(readDashboardSamples(scope, t0 + 2000)).toHaveLength(1)
    expect(readDashboardSamples(scope, t0 + 2000)[0]?.dynamicChecks).toBe(2)

    for (let i = 1; i <= 42; i += 1) {
      const ts = t0 + i * 30_000
      appendDashboardSample(scope, sample({ ts, dynamicChecks: i + 10 }), ts)
    }
    const stored = readDashboardSamples(scope, t0 + 42 * 30_000)
    expect(stored).toHaveLength(36)
    expect(stored.at(-1)?.dynamicChecks).toBe(52)
  })

  it('splits value and unit cleanly for baseline-aligned typography', () => {
    expect(splitValueUnit('286.4 MB')).toEqual({ value: '286.4', unit: 'MB' })
    expect(splitValueUnit('1.25 GB')).toEqual({ value: '1.25', unit: 'GB' })
    expect(splitValueUnit('—')).toEqual({ value: '—', unit: '' })
  })
})
