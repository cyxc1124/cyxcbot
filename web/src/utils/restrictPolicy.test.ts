import { describe, expect, it } from 'vitest'
import { computeFilteredPolicy, computePolicyAfterToggle, computeToggleAllPolicy, isItemEnabled } from './restrictPolicy'

describe.each([
  { scope: 'group', selected: '1001', other: '1002', stale: '1003' },
  { scope: 'friend', selected: 'OFFICIAL_A', other: 'OFFICIAL_B', stale: '2003' },
])('$scope message allowlist', ({ selected, other, stale }) => {
  it('changes only search matches and preserves hidden or stale IDs', () => {
    const all = [selected, other]
    const enabled = computeFilteredPolicy(true, [selected], all, true, [stale, other])
    expect(enabled).toEqual({ restrict: true, enabled_ids: [stale, other, selected] })
    expect(computeFilteredPolicy(false, [selected], all, true, enabled.enabled_ids))
      .toEqual({ restrict: true, enabled_ids: [stale, other] })
  })

  it('keeps unmatched sessions enabled when switching from unrestricted mode', () => {
    const all = [selected, other]
    expect(computeFilteredPolicy(false, [selected], all, false, []))
      .toEqual({ restrict: true, enabled_ids: [other] })
    expect(computeFilteredPolicy(false, [], all, false, []))
      .toEqual({ restrict: false, enabled_ids: [] })
  })

  it('does not enable future sessions even when the search matches every row', () => {
    expect(computeFilteredPolicy(true, [selected, other], [selected, other], true, []))
      .toEqual({ restrict: true, enabled_ids: [selected, other] })
  })

  it.each([true, false])('does not count a stale ID towards full coverage (complete=%s)', (complete) => {
    const next = computePolicyAfterToggle(selected, true, [selected, other], true, [stale], complete)
    expect(next).toEqual({ restrict: true, enabled_ids: [stale, selected] })
    expect(isItemEnabled(other, next.restrict, next.enabled_ids)).toBe(false)
    expect(isItemEnabled('newcomer', next.restrict, next.enabled_ids)).toBe(false)
  })

  it('allows all when every current ID is enabled on a complete roster', () => {
    expect(computePolicyAfterToggle(selected, true, [selected, other], true, [stale, other]))
      .toEqual({ restrict: false, enabled_ids: [] })
  })
})

it('keeps the allowlist if the roster is empty', () => {
  expect(computePolicyAfterToggle('1001', true, [], true, []))
    .toEqual({ restrict: true, enabled_ids: ['1001'] })
})

it('allows all sessions when explicitly requested', () => {
  expect(computeToggleAllPolicy(true)).toEqual({ restrict: false, enabled_ids: [] })
})

describe('message policy with an incomplete roster', () => {
  it('keeps the allowlist when enabling the last observed official session', () => {
    expect(computePolicyAfterToggle('official', true, ['official'], true, [], false))
      .toEqual({ restrict: true, enabled_ids: ['official'] })
  })

  it('preserves IDs outside the observed list', () => {
    expect(computePolicyAfterToggle('official', true, ['official'], true, ['1001', 'unseen'], false))
      .toEqual({ restrict: true, enabled_ids: ['1001', 'unseen', 'official'] })
    expect(computePolicyAfterToggle('official', false, ['official'], true, ['1001', 'official'], false))
      .toEqual({ restrict: true, enabled_ids: ['1001'] })
  })

  it('retains complete-roster behavior for existing callers', () => {
    expect(computePolicyAfterToggle('1001', true, ['1001'], true, []))
      .toEqual({ restrict: false, enabled_ids: [] })
  })
})
