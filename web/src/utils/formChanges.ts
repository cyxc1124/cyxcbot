/** 用于只含标量的表单，比较当前值与保存值，改回原值后不再提示。 */
export function fieldsChanged<T extends object>(draft: T, saved: T): boolean {
  return (Object.keys(draft) as (keyof T)[]).some((key) => draft[key] !== saved[key])
}
