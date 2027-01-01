import { useId, type ReactNode } from 'react'
import type { Friend, Group, XTarget } from '../api/types'
import { formatDateTime } from '../utils/format'
import { ToggleSwitch } from './ToggleSwitch'
import {
  getTargetDisplayName,
  getTargetId,
  type SubscriptionTarget,
  type TargetType,
} from './targetMapping/types'

interface TargetDetailProps {
  target: SubscriptionTarget
  type: TargetType
  targetLabel: string
  groups: Group[]
  friends: Friend[]
  rowBusy: boolean
  refreshing?: boolean
  subscriptionStatus?: ReactNode
  onClearSelection: () => void
  onToggleEnabled: (target: SubscriptionTarget, enabled: boolean) => void
  onToggleAtAll: (target: SubscriptionTarget, atAll: boolean) => void
  onEdit: (target: SubscriptionTarget) => void
  onDelete: (target: SubscriptionTarget) => void
  onRefreshProfile?: (target: SubscriptionTarget) => void
}

export function TargetDetail({
  target,
  type,
  targetLabel,
  groups,
  friends,
  rowBusy,
  refreshing = false,
  subscriptionStatus,
  onClearSelection,
  onToggleEnabled,
  onToggleAtAll,
  onEdit,
  onDelete,
  onRefreshProfile,
}: TargetDetailProps) {
  const toggleId = useId()
  const targetId = getTargetId(target, type)
  const displayName = getTargetDisplayName(target, type, targetLabel)
  const xUserId = type === 'x' ? (target as XTarget).x_user_id : null
  const busy = rowBusy || refreshing

  return (
    <div className="flex h-full flex-col">
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-border pb-4">
        <div className="min-w-0 grow basis-60">
          <button
            type="button"
            className="link-inline mb-2 text-xs"
            onClick={onClearSelection}
          >
            ← 返回列表
          </button>
          <h3 className="truncate text-[18px] leading-6 font-semibold text-foreground">{displayName}</h3>
          <div className="mt-2 flex flex-wrap items-center gap-1.5">
            <span className="badge-neutral font-mono text-xs">{targetId}</span>
            {type === 'x' && (
              <span className="badge-neutral font-mono text-xs">
                ID {xUserId || '未缓存'}
              </span>
            )}
          </div>
          <p className="mt-2 text-xs text-muted-foreground tabular-nums">
            创建于 {formatDateTime(target.created_at)}
          </p>
        </div>

        <div className="flex max-w-full flex-wrap items-center gap-3">
          <div className="inline-flex items-center gap-2">
            <span
              id={`${toggleId}-enabled`}
              className={`text-xs font-medium ${target.enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
            >
              {target.enabled ? '已启用' : '已禁用'}
            </span>
            <ToggleSwitch immediate
              ariaLabelledBy={`${toggleId}-enabled`}
              checked={target.enabled}
              disabled={busy}
              onChange={(checked) => onToggleEnabled(target, checked)}
            />
          </div>
          <div className="inline-flex items-center gap-2">
            <span
              id={`${toggleId}-at-all`}
              className={`text-xs font-medium ${target.at_all ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
            >
              {target.at_all ? '@全体' : '不@全体'}
            </span>
            <ToggleSwitch immediate
              ariaLabelledBy={`${toggleId}-at-all`}
              checked={target.at_all}
              disabled={busy}
              onChange={(checked) => onToggleAtAll(target, checked)}
            />
          </div>
          <div className="flex max-w-full flex-wrap items-center gap-2">
            {type === 'x' && onRefreshProfile ? (
              <button
                type="button"
                className="btn-secondary btn-compact"
                disabled={busy}
                onClick={() => void onRefreshProfile(target)}
              >
                {refreshing ? '更新中…' : '更新用户信息'}
              </button>
            ) : null}
            <button
              type="button"
              className="btn-secondary btn-compact"
              disabled={busy}
              onClick={() => onEdit(target)}
            >
              编辑
            </button>
            <button
              type="button"
              className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
              disabled={busy}
              onClick={() => void onDelete(target)}
            >
              删除
            </button>
          </div>
        </div>
      </div>

      {subscriptionStatus && <div className="mt-4">{subscriptionStatus}</div>}

      <div className="flex-1 space-y-5 pt-5">
        <div>
          <div className="mb-2.5 flex items-center gap-2">
            <h4 className="text-sm font-semibold text-foreground">推送群组</h4>
            <span className="count-chip">{target.group_ids.length}</span>
          </div>
          {target.group_ids.length === 0 ? (
            <p className="rounded-[10px] border border-dashed border-border px-4 py-4 text-xs text-muted-foreground">
              尚未配置推送群组
            </p>
          ) : (
            <ul className="space-y-1.5">
              {target.group_ids.map((groupId) => {
                const group = groups.find((g) => g.group_id === groupId)
                const name = group?.group_name ?? groupId
                const hasName = group?.group_name
                return (
                  <li
                    key={groupId}
                    className="record-card flex items-center justify-between gap-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-foreground">
                        {hasName ? name : `群 ${groupId}`}
                      </p>
                      {hasName && (
                        <p className="mt-0.5 break-all font-mono text-xs text-muted-foreground">{groupId}</p>
                      )}
                    </div>
                    {group?.member_count != null && (
                      <span className="shrink-0 text-xs text-muted-foreground tabular-nums">
                        {group.member_count} 人
                      </span>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
        </div>

        <div>
          <div className="mb-2.5 flex items-center gap-2">
            <h4 className="text-sm font-semibold text-foreground">推送好友</h4>
            <span className="count-chip">{target.user_ids.length}</span>
          </div>
          {target.user_ids.length === 0 ? (
            <p className="rounded-[10px] border border-dashed border-border px-4 py-4 text-xs text-muted-foreground">
              尚未配置推送好友
            </p>
          ) : (
            <ul className="space-y-1.5">
              {target.user_ids.map((userId) => {
                const friend = friends.find((f) => f.user_id === userId)
                const name = friend?.nickname ?? userId
                const hasName = friend?.nickname
                return (
                  <li
                    key={userId}
                    className="record-card flex items-center justify-between gap-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-foreground">
                        {hasName ? name : `QQ ${userId}`}
                      </p>
                      {hasName && (
                        <p className="mt-0.5 break-all font-mono text-xs text-muted-foreground">{userId}</p>
                      )}
                    </div>
                  </li>
                )
              })}
            </ul>
          )}
        </div>
      </div>
    </div>
  )
}
