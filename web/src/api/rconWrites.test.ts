import { afterEach, expect, it, vi } from 'vitest'
import {
  deleteRustRconBinding,
  deleteRustRconCustomCommand,
  getRustRconBindings,
  getRustRconCustomCommands,
  updateRustRconBinding,
  updateRustRconCustomCommand,
} from './client'

afterEach(() => vi.unstubAllGlobals())

const resources = [
  {
    label: 'bindings', list: getRustRconBindings, remove: deleteRustRconBinding,
    update: updateRustRconBinding, fresh: [{ id: 2, enabled: false }], stale: [],
  },
  {
    label: 'custom commands', list: getRustRconCustomCommands, remove: deleteRustRconCustomCommand,
    update: updateRustRconCustomCommand, fresh: { items: [{ id: 2, enabled: false }] }, stale: { items: [] },
  },
]

it.each(resources)('waits for outstanding $label writes and ignores earlier shared reads', async resource => {
  const replies: ((response: Response) => void)[] = []
  const send = vi.fn(() => new Promise<Response>(resolve => replies.push(resolve)))
  vi.stubGlobal('fetch', send)

  const oldRead = resource.list()
  const removal = resource.remove(1)
  const toggle = resource.update(2, { enabled: false })
  const returning = resource.list()
  expect(replies).toHaveLength(3)
  replies[2](Response.json(resource.fresh))
  await toggle
  expect(replies).toHaveLength(3)
  replies[1](new Response(null, { status: 204 }))
  await removal

  await vi.waitFor(() => expect(replies).toHaveLength(4))
  replies[3](Response.json(resource.fresh))
  expect(await returning).toEqual(resource.fresh)
  replies[0](Response.json(resource.stale))
  expect(await oldRead).toEqual(resource.stale)
})

it('a failed command write releases waiting reads without blocking the bindings list', async () => {
  let finish!: (response: Response) => void
  const pending = new Promise<Response>(resolve => { finish = resolve })
  const send = vi.fn().mockReturnValueOnce(pending).mockImplementation((url: string) =>
    Response.json(url.endsWith('/bindings') ? [] : { items: [] }))
  vi.stubGlobal('fetch', send)
  const write = updateRustRconCustomCommand(1, { name: '改名' })
  const commands = getRustRconCustomCommands()
  expect(await getRustRconBindings()).toEqual([])
  expect(send).toHaveBeenCalledTimes(2)
  finish(Response.json({}, { status: 503 }))
  await expect(write).rejects.toThrow()
  expect(await commands).toEqual({ items: [] })
  expect(send).toHaveBeenCalledTimes(3)
})
