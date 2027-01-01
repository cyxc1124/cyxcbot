import { ConfirmButton } from './ConfirmButton'

interface MessagePolicyActionsProps {
  scope: '群组' | '好友'
  total: number
  matchingIds: string[] | null
  restrict: boolean
  enabledIds: string[]
  disabled: boolean
  onApply: (enabled: boolean) => Promise<void>
  onClearSearch: () => void
}

export function MessagePolicyActions({
  scope, total, matchingIds, restrict, enabledIds, disabled, onApply, onClearSearch,
}: MessagePolicyActionsProps) {
  const allowed = new Set(enabledIds)
  const count = matchingIds?.length ?? total
  const allEnabled = !restrict || matchingIds?.every((id) => allowed.has(id))
  const noneEnabled = restrict && (matchingIds
    ? matchingIds.every((id) => !allowed.has(id))
    : !enabledIds.length)
  const target = matchingIds ? `匹配的 ${count} 个${scope}` : `全部${scope}`
  const modeChange = matchingIds && !restrict
    ? '将切换为白名单模式，当前未匹配的会话继续启用，新增会话需手动启用。'
    : ''

  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="text-xs text-muted-foreground">
        {matchingIds ? `仅操作匹配的 ${count} 个${scope}` : `全部${scope}（${total}）`}
      </span>
      {matchingIds && count > 0 && (
        <button type="button" className="link-inline text-xs" onClick={onClearSearch}>清除搜索</button>
      )}
      <div className="flex gap-2">
        <button
          type="button"
          className="btn-secondary btn-compact"
          disabled={disabled || !count || allEnabled}
          onClick={() => void onApply(true)}
        >
          {matchingIds ? '启用匹配项' : '全部启用'}
        </button>
        <ConfirmButton
          className="btn-secondary btn-compact"
          disabled={disabled || !count || noneEnabled}
          dialogTitle={`关闭${target}的消息`}
          message={`机器人将停止响应${target}的消息。${modeChange}监控主动推送不受影响。`}
          confirmLabel="确认关闭"
          onConfirm={() => onApply(false)}
        >
          {matchingIds ? '关闭匹配项' : '全部关闭'}
        </ConfirmButton>
      </div>
    </div>
  )
}
