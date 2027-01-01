import { expect, it } from 'vitest'
import { decimalInteger } from './decimalInteger'

it.each(['', ' ', '12.9', '1.0', '1e3', '-3', '+1', '1x', '9007199254740992'])('rejects %j without truncating', value => {
  expect(decimalInteger(value)).toBeNaN()
})

it.each(['0', '01', '100', '65535', '1000000'])('accepts all digits of %s', value => {
  expect(decimalInteger(value)).toBe(Number(value))
})
