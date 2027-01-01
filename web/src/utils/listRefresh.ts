/** 列表刷新可能延迟或失败，先用写入回执替换该行（包括服务器返回的版本）。 */
export function applySavedRow<T extends { id: number | string }>(rows: T[], saved: T): T[] {
  return rows.some((row) => row.id === saved.id)
    ? rows.map((row) => row.id === saved.id ? saved : row)
    : [...rows, saved]
}

/** 卡片可并行提交。每个回执只对自己操作的 ID 有效，删除回执不带 ID。 */
export function applyCardResult<T extends { id: string }>(
  rows: T[], snapshot: T[], savedId: string | null, originalId?: string,
): T[] {
  if (savedId === null) return rows.filter(row => row.id !== originalId)
  const saved = snapshot.find(row => row.id === savedId)
  return saved ? applySavedRow(rows, saved) : rows
}
