import { afterEach, expect, it, vi } from 'vitest'
import { updateGroupStatusPolicy, updatePrivateStatusPolicy } from './client'

afterEach(() => vi.unstubAllGlobals())

it.each([
  ['groups', updateGroupStatusPolicy],
  ['private', updatePrivateStatusPolicy],
] as const)('PATCHes only the changed display field for %s', async (scope, update) => {
  const send = vi.fn().mockResolvedValue(new Response('{}'))
  vi.stubGlobal('fetch', send)
  await update({ display: { show_uptime: false } })
  expect(send).toHaveBeenCalledWith(`/api/v1/${scope}/status-policy`, expect.objectContaining({
    method: 'PATCH',
    body: JSON.stringify({ show_uptime: false }),
  }))
})
