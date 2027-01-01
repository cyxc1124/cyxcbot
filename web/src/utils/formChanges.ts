/** 只对比本次编辑的标量字段，保留 false、0 和显式清空的值。 */
export function changedFields<T extends object>(draft: Partial<T>, saved: T): Partial<T> {
  const changes: Partial<T> = {}
  for (const key of Object.keys(draft) as (keyof T)[]) {
    if (draft[key] !== saved[key]) changes[key] = draft[key]
  }
  return changes
}

/** 用于只含标量的表单，比较当前值与保存值，改回原值后不再提示。 */
export function fieldsChanged<T extends object>(draft: T, saved: T): boolean {
  return (Object.keys(draft) as (keyof T)[]).some((key) => draft[key] !== saved[key])
}
