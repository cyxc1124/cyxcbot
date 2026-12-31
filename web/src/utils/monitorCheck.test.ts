import { describe, expect, it } from 'vitest'
import { monitorCheckToastType } from './monitorCheck'

describe('立即检查提示', () => {
  const accepted = { success: true, message: '检查请求已受理' }

  it('动态和推文检查只要有待补查目标就显示信息提示', () => {
    expect(monitorCheckToastType({ success: false, message: '1 个目标已合并，待补查', result: { deferred_uids: ['123'] } })).toBe('info')
    expect(monitorCheckToastType({ ...accepted, result: { deferred_usernames: ['alice'] } })).toBe('info')
  })

  it('没有待补查目标时沿用服务端的成功或失败状态', () => {
    expect(monitorCheckToastType(accepted)).toBe('success')
    expect(monitorCheckToastType({ ...accepted, result: { deferred_uids: [] } })).toBe('success')
    expect(monitorCheckToastType({ success: false, message: '检查失败', result: null })).toBe('error')
  })
})
