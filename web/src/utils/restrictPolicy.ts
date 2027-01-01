/** restrict + enabled_ids 白名单策略的通用计算（群消息、好友消息、状态查询共用） */

export function isItemEnabled(
  itemId: string,
  restrict: boolean,
  enabledIds: string[],
): boolean {
  if (!restrict) return true
  return enabledIds.includes(itemId)
}

export function computePolicyAfterToggle(
  itemId: string,
  enabled: boolean,
  allIds: string[],
  restrict: boolean,
  enabledIds: string[],
  listComplete = true,
): { restrict: boolean; enabled_ids: string[] } {
  if (enabled) {
    if (!restrict) {
      return { restrict: false, enabled_ids: [] }
    }
    const nextEnabled = new Set(enabledIds).add(itemId)
    // 白名单可能保留已离开群组或已删除好友的 ID。
    if (listComplete && allIds.length > 0 && allIds.every((id) => nextEnabled.has(id))) {
      return { restrict: false, enabled_ids: [] }
    }
    return { restrict: true, enabled_ids: [...nextEnabled] }
  }

  if (!restrict) {
    return {
      restrict: true,
      enabled_ids: allIds.filter((id) => id !== itemId),
    }
  }
  return {
    restrict: true,
    enabled_ids: enabledIds.filter((id) => id !== itemId),
  }
}

export function computeToggleAllPolicy(enabled: boolean): {
  restrict: boolean
  enabled_ids: string[]
} {
  return enabled
    ? { restrict: false, enabled_ids: [] }
    : { restrict: true, enabled_ids: [] }
}

/** 只调整搜索命中的 ID，即使匹配整份名册，也不放开未来的新会话。 */
export function computeFilteredPolicy(
  enabled: boolean,
  matchedIds: string[],
  allIds: string[],
  restrict: boolean,
  enabledIds: string[],
) {
  if (!matchedIds.length || (enabled && !restrict)) return { restrict, enabled_ids: enabledIds }
  const next = new Set(restrict ? enabledIds : allIds)
  for (const id of matchedIds) {
    if (enabled) next.add(id)
    else next.delete(id)
  }
  return { restrict: true, enabled_ids: [...next] }
}
