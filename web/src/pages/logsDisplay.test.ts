import { describe, expect, it } from 'vitest'
import type { RuntimeLogEntry } from '../api/types'
import {
  DISPLAY_MAX,
  LOG_FLUSH_MS,
  LOG_VIEW_PRESETS,
  NEAR_BOTTOM_PX,
  appendToLogBuffer,
  filterLogs,
  isNearBottom,
  logViewPreset,
  mergeLogs,
  minLogLevel,
  serializeLogs,
  trimLogs,
} from './logsDisplay'

function entry(n: number, sessionId = 'sess-a'): RuntimeLogEntry {
  return {
    session_id: sessionId,
    entry_id: n,
    ts: `2026-01-01T00:00:0${n % 10}.000Z`,
    level: 'INFO',
    logger: 'test',
    message: `message-${n}`,
  }
}

describe('logsDisplay', () => {
  it('filters levels and searches messages, modules, timestamps and levels without regex', () => {
    const items = [
      { ...entry(1), level: 'DEBUG', logger: 'monitor', message: 'poll (OK)' },
      { ...entry(2), level: 'ERROR', message: 'connection failed' },
    ]
    expect(filterLogs(items, LOG_VIEW_PRESETS.运维)).toEqual([items[1]])
    expect(filterLogs(items, LOG_VIEW_PRESETS.开发, ' MONITOR ')).toEqual([items[0]])
    expect(filterLogs(items, LOG_VIEW_PRESETS.开发, '(ok)')).toEqual([items[0]])
    expect(filterLogs(items, LOG_VIEW_PRESETS.开发, 'error')).toEqual([items[1]])
    expect(filterLogs(items, LOG_VIEW_PRESETS.开发, '2026-01-01')).toEqual(items)
    expect(filterLogs(items, { ...LOG_VIEW_PRESETS.开发, levels: [] })).toEqual([])
  })

  it('limits filtered results to the newest rows without discarding matching older history first', () => {
    const items = [entry(1), { ...entry(2), level: 'DEBUG' }, entry(3)]
    expect(filterLogs(items, { ...LOG_VIEW_PRESETS.运维, limit: 1 })).toEqual([items[2]])
    expect(filterLogs(items, { ...LOG_VIEW_PRESETS.运维, limit: 1 }, 'message-1')).toEqual([items[0]])
    expect(items).toHaveLength(3)
  })

  it('recognizes presets and derives the server threshold without losing the default INFO history', () => {
    expect(LOG_VIEW_PRESETS.运维.limit).toBe(DISPLAY_MAX)
    expect(logViewPreset(LOG_VIEW_PRESETS.开发)).toBe('开发')
    expect(logViewPreset(LOG_VIEW_PRESETS.运维)).toBe('运维')
    expect(logViewPreset(LOG_VIEW_PRESETS.精简)).toBe('精简')
    expect(logViewPreset({ ...LOG_VIEW_PRESETS.运维, wrap: false })).toBe('自定义')
    expect(minLogLevel(LOG_VIEW_PRESETS.运维.levels)).toBe('INFO')
    expect(minLogLevel(['ERROR', 'DEBUG'])).toBe('DEBUG')
    expect(minLogLevel([])).toBe('INFO')
  })

  it('exports full timestamps, levels, modules and multiline messages as plain text', () => {
    const items = [{ ...entry(1), message: '<script>\nsecond line' }]
    expect(serializeLogs(items)).toBe(`${items[0]!.ts} | INFO     | test | <script>\nsecond line`)
    expect(serializeLogs([])).toBe('')
  })

  it('keeps flush interval within suggested batching window', () => {
    expect(LOG_FLUSH_MS).toBeGreaterThanOrEqual(100)
    expect(LOG_FLUSH_MS).toBeLessThanOrEqual(250)
  })

  it('isNearBottom treats edge and small slack as following', () => {
    expect(
      isNearBottom({ scrollHeight: 1000, scrollTop: 800, clientHeight: 200 }),
    ).toBe(true)
    expect(
      isNearBottom({
        scrollHeight: 1000,
        scrollTop: 800 - NEAR_BOTTOM_PX,
        clientHeight: 200,
      }),
    ).toBe(true)
    expect(
      isNearBottom({
        scrollHeight: 1000,
        scrollTop: 800 - NEAR_BOTTOM_PX - 1,
        clientHeight: 200,
      }),
    ).toBe(false)
  })

  it('mergeLogs returns previous list when incoming is empty', () => {
    const prev = [entry(1)]
    expect(mergeLogs(prev, [])).toBe(prev)
  })

  it('mergeLogs appends incoming entries', () => {
    const prev = [entry(1)]
    const merged = mergeLogs(prev, [entry(2), entry(3)])
    expect(merged).toHaveLength(3)
    expect(merged[2]?.message).toBe('message-3')
  })

  it('mergeLogs skips entries already present by session and entry_id', () => {
    const prev = [entry(1), entry(2)]
    const merged = mergeLogs(prev, [entry(1), entry(3)])
    expect(merged).toHaveLength(3)
    expect(merged.map((item) => item.entry_id)).toEqual([1, 2, 3])
  })

  it('mergeLogs keeps order when SSE replays REST history', () => {
    const prev = Array.from({ length: DISPLAY_MAX }, (_, i) => entry(i + 1))
    const replay = Array.from({ length: DISPLAY_MAX }, (_, i) => entry(i + 1))
    const merged = mergeLogs(prev, replay)
    expect(merged).toBe(prev)
    expect(merged[0]?.entry_id).toBe(1)
    expect(merged.at(-1)?.entry_id).toBe(DISPLAY_MAX)
  })

  it('mergeLogs replaces list when log session changes after restart', () => {
    const prev = [entry(1, 'old-session'), entry(2, 'old-session')]
    const merged = mergeLogs(prev, [entry(1, 'new-session'), entry(2, 'new-session')])
    expect(merged).toHaveLength(2)
    expect(merged.every((item) => item.session_id === 'new-session')).toBe(true)
  })

  it('mergeLogs appends entries with reused ids from a new session', () => {
    const prev = [entry(1, 'old-session'), entry(2, 'old-session')]
    const merged = mergeLogs(prev, [entry(1, 'new-session')])
    expect(merged).toHaveLength(1)
    expect(merged[0]?.session_id).toBe('new-session')
  })

  it('mergeLogs trims to DISPLAY_MAX', () => {
    const prev = Array.from({ length: DISPLAY_MAX }, (_, i) => entry(i))
    const merged = mergeLogs(prev, [entry(9999)])
    expect(merged).toHaveLength(DISPLAY_MAX)
    expect(merged.at(-1)?.message).toBe('message-9999')
    expect(merged[0]?.message).toBe('message-1')
  })

  it('trimLogs keeps arrays at or below DISPLAY_MAX', () => {
    const items = Array.from({ length: DISPLAY_MAX - 1 }, (_, i) => entry(i))
    expect(trimLogs(items)).toBe(items)
    expect(trimLogs(items).length).toBe(DISPLAY_MAX - 1)
  })

  it('bounds a long paused stream to the newest DISPLAY_MAX entries in arrival order', () => {
    let buffer: RuntimeLogEntry[] = []
    for (let i = 0; i < 12001; i++) {
      buffer = appendToLogBuffer(buffer, [entry(i)])
      expect(buffer.length).toBeLessThanOrEqual(DISPLAY_MAX)
    }
    expect(buffer.map((item) => item.entry_id)).toEqual(
      Array.from({ length: DISPLAY_MAX }, (_, i) => 10001 + i),
    )
    const resumed = mergeLogs([entry(0)], buffer)
    expect(resumed).toEqual(buffer)
  })

  it('bounds an oversized pending batch moved into the paused buffer', () => {
    const buffer = [entry(0)]
    const pending = Array.from({ length: 10001 }, (_, i) => entry(i + 1))
    const result = appendToLogBuffer(buffer, pending)
    expect(result).toEqual(pending.slice(-DISPLAY_MAX))
    expect(buffer).toEqual([entry(0)])
  })

  it('shows and exports a paused row only once when SSE replays it on reconnect', () => {
    const displayed = [entry(1)]
    let buffer = appendToLogBuffer([], [entry(2)])
    for (const item of [entry(1), entry(2), entry(3)]) {
      buffer = appendToLogBuffer(buffer, [item])
    }
    const resumed = mergeLogs(displayed, buffer)
    expect(resumed).toEqual([entry(1), entry(2), entry(3)])
    expect(serializeLogs(resumed).match(/message-2/g)).toHaveLength(1)
  })

  it('deduplicates the pending batch before trimming paused history', () => {
    const full = Array.from({ length: DISPLAY_MAX }, (_, i) => entry(i))
    const next = entry(DISPLAY_MAX)
    const buffer = appendToLogBuffer(full, [entry(0), next, next, entry(1)])
    expect(buffer).toEqual([...full.slice(1), next])
    expect(appendToLogBuffer(buffer, [entry(1)])).toBe(buffer)
  })

  it('keeps only the new session when the server restarts during a pause', () => {
    const next = entry(1, 'new-session')
    const buffer = appendToLogBuffer([entry(2)], [entry(3), next, next])
    expect(buffer).toEqual([next])
    expect(mergeLogs([entry(1)], buffer)).toEqual([next])
  })

  it('starts a fresh buffer after clearing paused logs', () => {
    let buffer = appendToLogBuffer([], [entry(1), entry(2)])
    expect(buffer).toHaveLength(2)
    buffer = []
    buffer = appendToLogBuffer(buffer, [entry(3)])
    expect(mergeLogs([], buffer)).toEqual([entry(3)])
  })
})
