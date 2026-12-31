export function fieldErrorMessage(field: HTMLInputElement | HTMLTextAreaElement): string {
  const { validity } = field
  if (validity.valid) return ''
  if (validity.valueMissing) {
    const label = field.labels?.[0]?.textContent?.trim()
    if (!label) return '请填写此项'
    return /^[A-Za-z]/.test(label) ? `请填写 ${label}` : `请填写${label}`
  }
  if (validity.tooShort) return `请至少输入 ${field.minLength} 个字符`
  if (validity.tooLong) return `最多可输入 ${field.maxLength} 个字符`
  if (field.type === 'datetime-local') return '请输入完整的日期和时间'
  if (field.type === 'number' && 'min' in field) {
    if (validity.badInput) return '请输入有效数字'
    if (validity.rangeUnderflow || validity.rangeOverflow) {
      if (field.min && field.max) return `请输入 ${field.min} 到 ${field.max} 之间的整数`
      return validity.rangeUnderflow ? `不能小于 ${field.min}` : `不能大于 ${field.max}`
    }
    if (validity.stepMismatch) return '请输入整数'
  }
  return '请检查输入格式'
}
