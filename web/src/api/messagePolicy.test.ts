import { afterEach, expect, it, vi } from 'vitest'
import { getMessagePolicy, getPrivateMessagePolicy, updateMessagePolicy, updatePrivateMessagePolicy } from './client'

afterEach(() => vi.unstubAllGlobals())

function delayedResponse() {
  let resolve!: (value: Response) => void
  const promise = new Promise<Response>(done => { resolve = done })
  return { promise, resolve }
}

const groups = { revision: 1, restrict: true, enabled_group_ids: ['101'] }
const friends = { revision: 2, restrict: true, enabled_user_ids: ['201'] }

it.each([200, 503])('waits for the group write (%i) before re-reading and never blocks friends', async status => {
  const pending = delayedResponse()
  const send = vi.fn().mockImplementation((url: string, options: RequestInit) => {
    if (options.method === 'PUT') return pending.promise
    return Response.json(url.includes('/private/') ? friends : groups)
  })
  vi.stubGlobal('fetch', send)
  const write = updateMessagePolicy(groups)
  const returning = getMessagePolicy()
  expect(await getPrivateMessagePolicy()).toEqual(friends)
  expect(send).toHaveBeenCalledTimes(2)
  pending.resolve(Response.json({}, { status }))
  if (status === 503) await expect(write).rejects.toThrow()
  else await write
  expect(await returning).toEqual(groups)
  expect(send).toHaveBeenCalledTimes(3)
  expect(send.mock.calls.filter(([, options]) => options.method === 'PUT')).toHaveLength(1)
})

it('does not share a friends read started before a write', async () => {
  const old = delayedResponse()
  const send = vi.fn().mockReturnValueOnce(old.promise)
    .mockImplementation(() => Response.json(friends))
  vi.stubGlobal('fetch', send)
  const stale = getPrivateMessagePolicy()
  await updatePrivateMessagePolicy(friends)
  const fresh = getPrivateMessagePolicy()
  old.resolve(Response.json({ enabled_user_ids: [] }))
  await stale
  expect(await fresh).toEqual(friends)
  expect(send).toHaveBeenCalledTimes(3)
})
