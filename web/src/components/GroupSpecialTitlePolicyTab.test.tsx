import { useState } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import type { Group } from '../api/types'
import { GroupSpecialTitlePolicyTab } from './GroupSpecialTitlePolicyTab'

vi.mock('react', async (importOriginal) => ({
  ...await importOriginal<typeof import('react')>(),
  useState: vi.fn(),
}))
vi.mock('../hooks/useLoadingOnKeyChange', () => ({
  useLoadingOnKeyChange: () => [false, vi.fn()],
}))
vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))

const official: Group = { group_id: 'OFFICIAL_GROUP', group_name: '官方群', source: 'official' }
const onebot: Group = { group_id: '123', group_name: '测试群', source: 'onebot' }

function renderPolicy(groups: Group[]) {
  // 旧版接口可能同时返回两种来源，并在白名单内保留官方 ID。
  const arrays = [groups, ['OFFICIAL_GROUP', '123']]
  vi.mocked(useState).mockImplementation((initial?: unknown) => [
    Array.isArray(initial) ? arrays.shift() : initial,
    vi.fn(),
  ])
  return renderToStaticMarkup(<GroupSpecialTitlePolicyTab />)
}

it('only shows the OneBot row and its switch on a mixed roster', () => {
  const html = renderPolicy([onebot, official])
  expect(html).toContain('官方 QQ Bot 不支持群头衔')
  expect(html).toContain('测试群')
  expect(html).not.toContain('OFFICIAL_GROUP')
  expect(html.match(/role="switch"/g)).toHaveLength(1)
  expect(html).toContain('aria-checked="true"')
})

it('keeps the daily limit available without offering bulk enable for official groups', () => {
  const html = renderPolicy([official])
  expect(html).not.toContain('role="switch"')
  expect(html).not.toContain('全部启用')
  expect(html).toContain('暂无已启用群消息的 OneBot 群')
  expect(html).toContain('保存上限')
})
