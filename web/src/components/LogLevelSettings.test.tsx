import { Children, isValidElement, useEffect, useState, type ReactElement, type ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getSettings, patchSettings } from '../api/client'
import type { LogLevel, Settings } from '../api/types'
import { LogLevelSettings } from './LogLevelSettings'

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: vi.fn(),
  useEffect: vi.fn(),
}))
vi.mock('../api/client', async (importOriginal) => ({
  ...await importOriginal<typeof import('../api/client')>(),
  getSettings: vi.fn(),
  patchSettings: vi.fn(),
}))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

let state: unknown[]
let stateIndex: number
let refreshKey: number

function render() {
  stateIndex = 0
  return LogLevelSettings({ refreshKey })
}

function runLoad(key = refreshKey) {
  refreshKey = key
  render()
  return vi.mocked(useEffect).mock.calls.at(-1)![0]()
}

type ElementProps = { children?: ReactNode; name?: string; value?: string; checked?: boolean; onChange?: () => Promise<void> }

function elements(node: ReactNode): ReactElement<ElementProps>[] {
  return Children.toArray(node).flatMap((child) => (
    isValidElement<ElementProps>(child) ? [child, ...elements(child.props.children)] : []
  ))
}

function radio(name: 'log_level' | 'log_file_level', value: LogLevel) {
  return elements(render()).find((child) => child.type === 'input' && child.props.name === name && child.props.value === value)!
}

async function load(settings: Settings) {
  vi.mocked(getSettings).mockResolvedValue(settings)
  await runLoad()
}

describe('log output settings', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    state = []
    refreshKey = 0
    vi.mocked(useState).mockImplementation(((initial: unknown) => {
      const index = stateIndex++
      if (!(index in state)) state[index] = initial
      return [state[index], (next: unknown) => {
        state[index] = typeof next === 'function' ? next(state[index]) : next
      }]
    }) as typeof useState)
  })

  it('saves the clicked level immediately and leaves other settings untouched, without a save button', async () => {
    const settings = { log_level: 'WARNING', log_file_level: 'DEBUG', nonebot_superusers: ['12345'] } as Settings
    await load(settings)
    vi.mocked(patchSettings).mockResolvedValue({ ...settings, log_level: 'TRACE' })
    const html = renderToStaticMarkup(render())
    expect(html).toContain('终端 WARNING · 文件 DEBUG')
    expect(html).toContain('终端日志级别</legend>')
    expect(html).toContain('文件日志级别</legend>')
    expect(html).toMatch(/<input type="radio"[^>]*name="log_level"/)
    expect(html).toMatch(/<input type="radio"[^>]*name="log_file_level"/)
    expect(html).toContain('value="TRACE"')
    expect(html).toContain('value="CRITICAL"')
    expect(html).not.toContain('<form')
    expect(html).not.toContain('<button')
    await radio('log_level', 'TRACE').props.onChange!()
    expect(patchSettings).toHaveBeenCalledExactlyOnceWith({ log_level: 'TRACE' })
    expect(radio('log_level', 'TRACE').props.checked).toBe(true)
    expect(radio('log_file_level', 'DEBUG').props.checked).toBe(true)
    await radio('log_level', 'TRACE').props.onChange!()
    expect(patchSettings).toHaveBeenCalledTimes(1)
  })

  it('lets both outputs save independently and ignores stale other-output values in reversed responses', async () => {
    const settings = { log_level: 'INFO', log_file_level: 'ERROR' } as Settings
    await load(settings)
    let finishTerminal!: (value: Settings) => void
    let finishFile!: (value: Settings) => void
    vi.mocked(patchSettings)
      .mockReturnValueOnce(new Promise((resolve) => { finishTerminal = resolve }))
      .mockReturnValueOnce(new Promise((resolve) => { finishFile = resolve }))
    const terminal = radio('log_level', 'DEBUG').props.onChange!()
    expect(renderToStaticMarkup(render()).match(/ disabled=""/g)).toHaveLength(1)
    const file = radio('log_file_level', 'CRITICAL').props.onChange!()
    expect(patchSettings).toHaveBeenNthCalledWith(1, { log_level: 'DEBUG' })
    expect(patchSettings).toHaveBeenNthCalledWith(2, { log_file_level: 'CRITICAL' })
    expect(radio('log_level', 'DEBUG').props.checked).toBe(true)
    expect(radio('log_file_level', 'CRITICAL').props.checked).toBe(true)
    finishFile({ ...settings, log_file_level: 'CRITICAL' })
    await file
    finishTerminal({ ...settings, log_level: 'DEBUG' })
    await terminal
    expect(renderToStaticMarkup(render())).toContain('终端 DEBUG · 文件 CRITICAL')
    expect(renderToStaticMarkup(render())).not.toContain('disabled=""')
  })

  it('restores a failed choice while preserving the other saved output and allowing retry', async () => {
    const settings = { log_level: 'INFO', log_file_level: 'ERROR' } as Settings
    await load(settings)
    vi.mocked(patchSettings)
      .mockRejectedValueOnce(new Error('终端保存失败，请重试'))
      .mockResolvedValueOnce({ ...settings, log_file_level: 'DEBUG' })
    await Promise.all([
      radio('log_level', 'TRACE').props.onChange!(),
      radio('log_file_level', 'DEBUG').props.onChange!(),
    ])
    const html = renderToStaticMarkup(render())
    expect(html).toContain('终端保存失败，请重试')
    expect(html).toContain('终端 INFO · 文件 DEBUG')
    expect(radio('log_level', 'INFO').props.checked).toBe(true)
    expect(radio('log_file_level', 'DEBUG').props.checked).toBe(true)
    expect(html).not.toContain('disabled=""')
    vi.mocked(patchSettings).mockResolvedValue({ ...settings, log_level: 'TRACE' })
    await radio('log_level', 'TRACE').props.onChange!()
    expect(renderToStaticMarkup(render())).toContain('终端 TRACE · 文件 DEBUG')
    expect(renderToStaticMarkup(render())).not.toContain('终端保存失败，请重试')
  })

  it('clears only the save error resolved by the latest refresh', async () => {
    const original = { log_level: 'INFO', log_file_level: 'WARNING' } as Settings
    await load(original)
    vi.mocked(patchSettings)
      .mockRejectedValueOnce(new Error('终端保存失败，请重试'))
      .mockRejectedValueOnce(new Error('文件保存失败，请重试'))
    await radio('log_level', 'DEBUG').props.onChange!()
    await radio('log_file_level', 'TRACE').props.onChange!()
    vi.mocked(getSettings).mockResolvedValueOnce({ ...original, log_level: 'DEBUG' })
    await runLoad(1)
    const html = renderToStaticMarkup(render())
    expect(html).toContain('终端 DEBUG · 文件 WARNING')
    expect(html).not.toContain('终端保存失败，请重试')
    expect(html).toContain('文件保存失败，请重试')
    expect(patchSettings).toHaveBeenCalledTimes(2)
  })

  it('does not save before settings load and offers retry on load failure', async () => {
    vi.mocked(getSettings).mockRejectedValue(new Error('加载日志设置失败'))
    await radio('log_level', 'DEBUG').props.onChange!()
    expect(patchSettings).not.toHaveBeenCalled()
    await runLoad()
    const html = renderToStaticMarkup(render())
    expect(html).toContain('加载日志设置失败')
    expect(html).toContain('重试')
    expect(html).toContain('disabled=""')
  })

  it('shows the other tab’s saved levels and ignores an older read that finishes last', async () => {
    const original = { log_level: 'INFO', log_file_level: 'WARNING' } as Settings
    await load(original)
    let finishOld!: (value: Settings) => void
    vi.mocked(getSettings).mockReturnValueOnce(new Promise((resolve) => { finishOld = resolve }))
    const cleanup = runLoad(1)
    expect(renderToStaticMarkup(render())).toContain('加载中')
    expect(radio('log_level', 'INFO').props.checked).toBe(false)
    if (typeof cleanup === 'function') cleanup()
    expect(vi.mocked(getSettings).mock.calls.at(-1)![0]?.aborted).toBe(true)
    vi.mocked(getSettings).mockResolvedValueOnce({ ...original, log_level: 'ERROR', log_file_level: 'TRACE' })
    await runLoad(2)
    finishOld(original)
    await Promise.resolve()
    expect(renderToStaticMarkup(render())).toContain('终端 ERROR · 文件 TRACE')
    vi.mocked(patchSettings).mockResolvedValueOnce(original)
    await radio('log_level', 'INFO').props.onChange!()
    expect(patchSettings).toHaveBeenCalledExactlyOnceWith({ log_level: 'INFO' })
  })

  it('defers refresh until both saves finish and reads only the latest requested revision', async () => {
    const original = { log_level: 'INFO', log_file_level: 'WARNING' } as Settings
    await load(original)
    let finish!: (value: Settings) => void
    vi.mocked(patchSettings)
      .mockReturnValueOnce(new Promise((resolve) => { finish = resolve }))
      .mockResolvedValueOnce({ ...original, log_file_level: 'TRACE' })
    const terminal = radio('log_level', 'DEBUG').props.onChange!()
    const file = radio('log_file_level', 'TRACE').props.onChange!()
    runLoad(1)
    await file
    runLoad(2)
    expect(getSettings).toHaveBeenCalledTimes(1)
    finish({ ...original, log_level: 'DEBUG' })
    await terminal
    vi.mocked(getSettings).mockResolvedValueOnce({ ...original, log_level: 'DEBUG', log_file_level: 'TRACE' })
    await runLoad()
    expect(getSettings).toHaveBeenCalledTimes(2)
    expect(renderToStaticMarkup(render())).toContain('终端 DEBUG · 文件 TRACE')
  })

  it('does not present old values as current if a refresh fails', async () => {
    await load({ log_level: 'INFO', log_file_level: 'WARNING' } as Settings)
    vi.mocked(getSettings).mockRejectedValueOnce(new Error('读取失败'))
    await runLoad(1)
    const html = renderToStaticMarkup(render())
    expect(html).not.toContain('终端 INFO')
    expect(html).toContain('重试')
    expect(html).toContain('disabled=""')
    await radio('log_level', 'DEBUG').props.onChange!()
    expect(patchSettings).not.toHaveBeenCalled()
  })
})
