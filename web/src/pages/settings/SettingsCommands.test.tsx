import { Children, isValidElement, useState, type ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { patchSettings } from '../../api/client'
import type { Settings } from '../../api/types'
import { SettingsCommandsPage } from './SettingsCommands'
import { useSettingsForm } from './SettingsContext'

vi.mock('react', async (original) => ({
  ...await original<typeof import('react')>(), useState: vi.fn(),
}))
vi.mock('../../api/client', () => ({ patchSettings: vi.fn() }))
vi.mock('./SettingsContext', () => ({ useSettingsForm: vi.fn() }))
vi.mock('../../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

function elements(node: ReactNode): Record<string, unknown>[] {
  return Children.toArray(node).flatMap((child) => isValidElement<Record<string, unknown>>(child)
    ? [child.props, ...elements(child.props.children as ReactNode)] : [])
}

const defaults = {
  command_aliases: {
    status: { enabled: true, triggers: ['状态'] },
    video_query_latest: { enabled: true, triggers: ['投稿'] },
  },
  command_extra_prefixes: ['!'],
  command_prefixes: ['/', '!'],
}

function openTab() {
  const settings = structuredClone(defaults)
  const state: unknown[] = []
  function render() {
    let index = 0
    vi.mocked(useSettingsForm).mockReturnValue({
      settings, formDisabled: false, setSettings: vi.fn(), load: vi.fn(),
    } as unknown as ReturnType<typeof useSettingsForm>)
    vi.mocked(useState).mockImplementation(((initial: unknown) => {
      const i = index++
      if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial
      return [state[i], (next: unknown) => {
        state[i] = typeof next === 'function' ? next(state[i]) : next
      }]
    }) as typeof useState)
    return elements(SettingsCommandsPage())
  }
  render()
  return {
    card(id?: string) {
      return render().find((props) =>
        Boolean(props.onTextChange) && (props.field as { id: string } | undefined)?.id === id,
      ) as { onTextChange: (text: string) => void; onToggle: (enabled: boolean) => void }
    },
    dirty: () => render().find((props) => 'when' in props)?.when,
    submit() {
      const submit = render().find((props) => props.onSubmit)!.onSubmit as (event: unknown) => Promise<void>
      return submit({ preventDefault: vi.fn() })
    },
  }
}

describe('core command edits', () => {
  beforeEach(() => {
    vi.mocked(patchSettings).mockReset().mockResolvedValue(defaults as unknown as Settings)
  })

  it.each(['status', 'video_query_latest'])('keeps independent edits from a stale tab (%s)', async (id) => {
    const first = openTab()
    const second = openTab()
    first.card('status').onToggle(false)
    first.card().onTextChange('~')
    await first.submit()
    expect(patchSettings).toHaveBeenNthCalledWith(1, {
      command_aliases: { status: { enabled: false } },
      command_extra_prefixes: ['~'],
    })

    second.card(id).onTextChange('  新触发词\n')
    expect(second.dirty()).toBe(true)
    await second.submit()
    expect(patchSettings).toHaveBeenNthCalledWith(2, {
      command_aliases: { [id]: { triggers: ['新触发词'] } },
    })
  })

  it('ignores formatting but sends explicitly cleared prefixes alone', async () => {
    const tab = openTab()
    tab.card('status').onTextChange(' 状态 \n')
    tab.card().onTextChange(' ! \n')
    expect(tab.dirty()).toBe(false)
    await tab.submit()
    expect(patchSettings).not.toHaveBeenCalled()
    tab.card().onTextChange('')
    expect(tab.dirty()).toBe(true)
    await tab.submit()
    expect(patchSettings).toHaveBeenCalledWith({ command_extra_prefixes: [] })
  })
})
