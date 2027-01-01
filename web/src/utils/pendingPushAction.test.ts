import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { PushCommand } from './pendingPushAction'

const user = { id: 1, username: 'admin', is_admin: true }
const target = { id: 1, channel: 'onebot', target_type: 'group', target_id: '123', status: 'uncertain' }

function command(): PushCommand {
  return {
    id: 'c'.repeat(32), kind: 'release', intervalSeconds: 15, allowUncertain: true,
    items: [7, 2].map(id => ({
      id, version: id + 1, media_status: 'available', media_note: 'private-note',
      source_name: 'private-name', summary: 'private-summary',
      targets: [target, { ...target, target_id: 'private-sent', status: 'sent' }],
    })),
  }
}

let stored: string | null
beforeEach(() => {
  vi.resetModules()
  stored = null
  vi.stubGlobal('sessionStorage', {
    getItem: () => stored,
    setItem: (_: string, value: string) => { stored = value },
    removeItem: () => { stored = null },
  })
})
afterEach(() => vi.unstubAllGlobals())

async function reload() {
  vi.resetModules()
  return (await import('./pendingPushAction')).pushActionsFor(user)
}

it('keeps the in-flight request across navigation and restores only confirmation data on reload', async () => {
  const { pushActionsFor } = await import('./pendingPushAction')
  const actions = pushActionsFor(user)
  const attempt = { command: command() }
  expect(actions.replace(null, attempt)).toBe(true)
  const returned = pushActionsFor({ ...user })
  expect(returned.read()).toBe(attempt)
  expect(returned.replace(null, { command: command() })).toBe(false)
  expect(actions.replace(attempt, { ...attempt, error: 'private-error' })).toBe(true)
  expect(returned.read()?.error).toBe('private-error')
  expect(stored).not.toContain('private')
  const refreshed = await reload()
  const restored = refreshed.read()
  expect(restored?.error).toContain('未确认')
  expect(restored?.command).toEqual({
    ...attempt.command,
    items: [7, 2].map(id => ({
      id, version: id + 1, media_status: 'available', media_note: null, targets: [target],
    })),
  })
  expect(refreshed.replace(restored, null)).toBe(true)
  expect(stored).toBeNull()
  expect((await reload()).read()).toBeNull()
})

it('never lets stale responses overwrite a later attempt or persist after logout', async () => {
  const { pushActionsFor, clearPendingPushAction } = await import('./pendingPushAction')
  const actions = pushActionsFor(user)
  const first = { command: command() }
  actions.replace(null, first)
  const second = { ...first }
  expect(actions.replace(first, second)).toBe(true)
  expect(actions.replace(first, null)).toBe(false)
  expect(actions.read()).toBe(second)
  clearPendingPushAction()
  expect(actions.read()).toBeNull()
  expect(actions.replace(second, { ...second, error: 'late' })).toBe(false)
  expect(stored).toBeNull()
  expect(pushActionsFor(user).read()).toBeNull()
})

it.each([{ id: 2 }, { username: 'other' }])('requires the same account after a reload (%j)', async change => {
  const actions = await reload()
  actions.replace(null, { command: command() })
  vi.resetModules()
  const { pushActionsFor } = await import('./pendingPushAction')
  expect(pushActionsFor({ ...user, ...change }).read()).toBeNull()
})

it('refreshes only the page that inherits an in-flight request, once', async () => {
  const { pushActionsFor, clearPendingPushAction } = await import('./pendingPushAction')
  const actions = pushActionsFor(user)
  const attempt = { command: command() }
  const first = vi.fn()
  const latest = vi.fn()
  actions.replace(null, attempt)
  const detach = pushActionsFor(user).watchInFlight(first)
  detach?.()
  pushActionsFor(user).watchInFlight(latest)
  const uncertain = { ...attempt, error: 'timeout' }
  actions.replace(attempt, uncertain)
  expect(first).not.toHaveBeenCalled()
  expect(latest).toHaveBeenCalledOnce()
  expect(actions.watchInFlight(first)).toBeUndefined()
  actions.replace(uncertain, attempt)
  actions.watchInFlight(first)
  clearPendingPushAction()
  expect(first).not.toHaveBeenCalled()
  expect(latest).toHaveBeenCalledOnce()
})

it.each([{ id: 2 }, { username: 'other' }, { is_admin: false }])('discards saved commands after confirming a different identity (%j)', async change => {
  const actions = await reload()
  actions.replace(null, { command: command() })
  vi.resetModules()
  const { reconcilePushActionOwner, pushActionsFor } = await import('./pendingPushAction')
  reconcilePushActionOwner(user)
  expect(pushActionsFor(user).read()?.command.id).toBe(command().id)
  reconcilePushActionOwner({ ...user, ...change })
  expect(stored).toBeNull()
  expect(pushActionsFor(user).read()).toBeNull()
})

it('preserves the in-memory request if session storage is unavailable', async () => {
  vi.stubGlobal('sessionStorage', undefined)
  const { pushActionsFor } = await import('./pendingPushAction')
  const actions = pushActionsFor(user)
  const attempt = { command: command(), error: 'timeout' }
  expect(actions.replace(null, attempt)).toBe(true)
  expect(pushActionsFor(user).read()).toMatchObject({ ...attempt, memoryOnly: true })
  expect(actions.replace(attempt, null)).toBe(true)
})

it('ignores malformed or incomplete commands', async () => {
  const actions = await reload()
  actions.replace(null, { command: command() })
  const original = JSON.parse(stored!)
  const item = original.command.items[0]
  for (const update of [
    { id: null }, { kind: 'other' }, { items: [] }, { items: [item, item] },
    { intervalSeconds: 0 }, { intervalSeconds: 3601 }, { kind: 'ignore' },
    { items: [{ ...item, version: 0 }] }, { items: [{ ...item, targets: [null] }] },
  ]) {
    stored = JSON.stringify({ ...original, command: { ...original.command, ...update } })
    expect((await reload()).read()).toBeNull()
  }
  stored = '{'
  expect((await reload()).read()).toBeNull()
})
