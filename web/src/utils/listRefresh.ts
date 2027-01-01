/** 列表刷新可能延迟或失败，先用写入回执替换该行（包括服务器返回的版本）。 */
export function applySavedRow<T extends { id: number }>(rows: T[], saved: T): T[] {
  return rows.some((row) => row.id === saved.id)
    ? rows.map((row) => row.id === saved.id ? saved : row)
    : [...rows, saved]
}
