/** number 输入框也会接受指数形式。只允许完整的十进制非负整数。 */
export function decimalInteger(raw: string): number {
  if (!/^[0-9]+$/.test(raw)) return NaN
  const value = Number(raw)
  return Number.isSafeInteger(value) ? value : NaN
}
