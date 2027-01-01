import { useCallback, useMemo, useRef, useState } from 'react'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import {
  getGroupStatusPolicy,
  getPrivateStatusPolicy,
  updateGroupStatusPolicy,
  updatePrivateStatusPolicy,
} from '../api/client'
import type { Friend, Group, OneBotListStatus, StatusCheckDisplayOptions } from '../api/types'
import { ConfirmButton } from './ConfirmButton'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import { ToggleSwitch } from './ToggleSwitch'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import {
  computePolicyAfterToggle,
  computeToggleAllPolicy,
  isItemEnabled,
} from '../utils/restrictPolicy'

// A tab remount must wait for the old save before reading its replacement allowlist.
let pendingSave: Promise<unknown> | null = null

async function saveStatusPolicy<T>(request: Promise<T>): Promise<T> {
  pendingSave = request
  try {
    return await request
  } finally {
    pendingSave = null
  }
}

type StatusScope = 'group' | 'friend'

interface StatusCheckPolicyTabProps {
  scope: StatusScope
}

function DisplayOptionsCard({
  display,
  disabled,
  onChange,
}: {
  display: StatusCheckDisplayOptions
  disabled: boolean
  onChange: (next: StatusCheckDisplayOptions) => void
}) {
  return (
    <div className="card space-y-4">
      <div className="border-b border-border pb-3">
        <h3 className="section-title">状态回复内容</h3>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">
          控制 <code className="rounded bg-muted px-1 py-0.5 text-[11px]">/status</code>{' '}
          、<code className="rounded bg-muted px-1 py-0.5 text-[11px]">/状态</code>{' '}
          回复中包含的信息。群组与好友共用此设置。
        </p>
      </div>
      <div className="divide-y divide-border">
        <div className="flex items-center justify-between gap-4 py-2.5 first:pt-0 last:pb-0">
          <span className="text-sm text-foreground">显示详细技术信息</span>
          <ToggleSwitch
            checked={display.show_detailed}
            disabled={disabled}
            onChange={(checked) => onChange({ ...display, show_detailed: checked })}
          />
        </div>
        <div className="flex items-center justify-between gap-4 py-2.5 first:pt-0 last:pb-0">
          <span className="text-sm text-foreground">显示运行时长</span>
          <ToggleSwitch
            checked={display.show_uptime}
            disabled={disabled}
            onChange={(checked) => onChange({ ...display, show_uptime: checked })}
          />
        </div>
        <div className="flex items-center justify-between gap-4 py-2.5 first:pt-0 last:pb-0">
          <span className="text-sm text-foreground">显示内存使用情况</span>
          <ToggleSwitch
            checked={display.show_memory}
            disabled={disabled}
            onChange={(checked) => onChange({ ...display, show_memory: checked })}
          />
        </div>
      </div>
    </div>
  )
}

export function StatusCheckPolicyTab({ scope }: StatusCheckPolicyTabProps) {
  const { showToast } = useToast()
  const isGroup = scope === 'group'
  // 保持以下 useState 调用顺序与初始值，确保 StatusCheckPolicyTab.official.test.tsx 匹配
  const [groups, setGroups] = useState<Group[]>([])
  const [friends, setFriends] = useState<Friend[]>([])
  const [restrict, setRestrict] = useState(true)
  const [enabledIds, setEnabledIds] = useState<string[]>([])
  const [display, setDisplay] = useState<StatusCheckDisplayOptions>({
    show_detailed: true,
    show_uptime: true,
    show_memory: true,
  })
  const [loading, setLoading] = useLoadingOnKeyChange(isGroup ? 'status-group' : 'status-friend')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const savingRef = useRef(false)
  const [listAvailable, setListAvailable] = useState(true)
  const [onebotListStatus, setOnebotListStatus] = useState<OneBotListStatus>('ok')

  const items = isGroup
    ? groups.map((g) => ({ id: g.group_id, name: g.group_name, extra: g.member_count, source: g.source }))
    : friends.map((f) => ({ id: f.user_id, name: f.nickname, extra: null as number | null, source: f.source }))

  const allIds = items.map((item) => item.id)

  const load = useCallback(async () => {
    try {
      await pendingSave?.catch(() => {})
      if (isGroup) {
        const data = await getGroupStatusPolicy()
        setGroups(data.groups)
        setRestrict(data.restrict)
        setEnabledIds(data.enabled_group_ids)
        setDisplay(data.display)
        setListAvailable(data.group_list_available)
        setOnebotListStatus(data.onebot_list_status ?? (data.group_list_available ? 'ok' : 'incomplete'))
      } else {
        const data = await getPrivateStatusPolicy()
        setFriends(data.users)
        setRestrict(data.restrict)
        setEnabledIds(data.enabled_user_ids)
        setDisplay(data.display)
        setListAvailable(data.friend_list_available)
        setOnebotListStatus(data.onebot_list_status ?? (data.friend_list_available ? 'ok' : 'incomplete'))
      }
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [isGroup, setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  useMountAsync(load)

  const applyGroupResponse = (data: Awaited<ReturnType<typeof getGroupStatusPolicy>>) => {
    setGroups(data.groups)
    setRestrict(data.restrict)
    setEnabledIds(data.enabled_group_ids)
    setDisplay(data.display)
    setListAvailable(data.group_list_available)
    setOnebotListStatus(data.onebot_list_status ?? (data.group_list_available ? 'ok' : 'incomplete'))
  }

  const applyFriendResponse = (data: Awaited<ReturnType<typeof getPrivateStatusPolicy>>) => {
    setFriends(data.users)
    setRestrict(data.restrict)
    setEnabledIds(data.enabled_user_ids)
    setDisplay(data.display)
    setListAvailable(data.friend_list_available)
    setOnebotListStatus(data.onebot_list_status ?? (data.friend_list_available ? 'ok' : 'incomplete'))
  }

  const handleToggle = async (itemId: string, enabled: boolean) => {
    const next = computePolicyAfterToggle(itemId, enabled, allIds, restrict, enabledIds, listAvailable)

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    if (savingRef.current || pendingSave) return
    savingRef.current = true

    setRestrict(next.restrict)
    setEnabledIds(next.enabled_ids)
    setBusy(true)

    try {
      if (isGroup) {
        const updated = await saveStatusPolicy(updateGroupStatusPolicy({
          restrict: next.restrict,
          enabled_group_ids: next.enabled_ids,
        }))
        applyGroupResponse(updated)
      } else {
        const updated = await saveStatusPolicy(updatePrivateStatusPolicy({
          restrict: next.restrict,
          enabled_user_ids: next.enabled_ids,
        }))
        applyFriendResponse(updated)
      }
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      showToast('error', err instanceof Error ? err.message : '保存失败')
    } finally {
      savingRef.current = false
      setBusy(false)
    }
  }

  const handleToggleAll = async (enabled: boolean) => {
    if (savingRef.current || pendingSave) return
    savingRef.current = true

    const next = computeToggleAllPolicy(enabled)

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_ids)
    setBusy(true)

    try {
      if (isGroup) {
        const updated = await saveStatusPolicy(updateGroupStatusPolicy({
          restrict: next.restrict,
          enabled_group_ids: next.enabled_ids,
        }))
        applyGroupResponse(updated)
      } else {
        const updated = await saveStatusPolicy(updatePrivateStatusPolicy({
          restrict: next.restrict,
          enabled_user_ids: next.enabled_ids,
        }))
        applyFriendResponse(updated)
      }
      showToast('success', enabled ? `已启用全部${isGroup ? '群组' : '好友'}` : `已关闭全部${isGroup ? '群组' : '好友'}`)
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      showToast('error', err instanceof Error ? err.message : '保存失败')
    } finally {
      savingRef.current = false
      setBusy(false)
    }
  }

  const handleDisplayChange = async (next: StatusCheckDisplayOptions) => {
    if (savingRef.current || pendingSave) return
    savingRef.current = true

    const prev = display
    setDisplay(next)
    setBusy(true)
    try {
      if (isGroup) {
        const updated = await saveStatusPolicy(updateGroupStatusPolicy({
          restrict,
          enabled_group_ids: enabledIds,
          display: next,
        }))
        applyGroupResponse(updated)
      } else {
        const updated = await saveStatusPolicy(updatePrivateStatusPolicy({
          restrict,
          enabled_user_ids: enabledIds,
          display: next,
        }))
        applyFriendResponse(updated)
      }
    } catch (err) {
      setDisplay(prev)
      showToast('error', err instanceof Error ? err.message : '保存失败')
    } finally {
      savingRef.current = false
      setBusy(false)
    }
  }

  if (loading && items.length === 0 && !error) return <PageLoading />

  const allEnabled = !restrict
  const noneEnabled = restrict && enabledIds.length === 0
  const policyEditable = listAvailable

  return (
    <div className="space-y-5">
      <DisplayOptionsCard
        display={display}
        disabled={busy}
        onChange={(next) => void handleDisplayChange(next)}
      />

      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs leading-5 text-muted-foreground">
          {isGroup
            ? '配置哪些群可使用 /status、/状态 查询机器人运行状态。仅显示已启用「群消息」的群；超级用户与系统设置中的额外 QQ 号不受此限制。'
            : '配置哪些好友可使用 /status、/状态 查询机器人运行状态。仅显示已启用「好友消息」的好友；超级用户与系统设置中的额外 QQ 号不受此限制。'}
        </p>
        {items.length > 0 && (
          <div className="flex shrink-0 gap-2">
            <button
              type="button"
              className="btn-secondary btn-compact"
              disabled={busy || !policyEditable || allEnabled}
              onClick={() => void handleToggleAll(true)}
            >
              全部启用
            </button>
            <ConfirmButton
              className="btn-secondary btn-compact"
              disabled={busy || !policyEditable || noneEnabled}
              dialogTitle={isGroup ? '关闭全部群组的状态查询' : '关闭全部好友的状态查询'}
              message={`将关闭所有${isGroup ? '群组' : '好友'}的状态查询权限。超级用户和系统设置中额外允许的 QQ 号不受影响。`}
              confirmLabel="确认关闭"
              onConfirm={() => handleToggleAll(false)}
            >
              全部关闭
            </ConfirmButton>
          </div>
        )}
      </div>

      {!listAvailable && (items.length > 0 || onebotListStatus === 'incomplete') && (
        <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs text-[var(--status-warning-fg)]">
          {onebotListStatus === 'offline'
            ? '当前未连接 OneBot，官方会话可独立配置。'
            : '会话列表不完整，暂不可批量调整或修改 OneBot 会话。请稍后刷新。'}
          {restrict
            ? '白名单模式下可单独调整列表中已启用消息的官方会话，其他会话的白名单保持不变。'
            : '当前为全部启用模式，请等待列表恢复后再调整白名单。'}
          回复内容仍可调整。
        </p>
      )}

      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

      {items.length === 0 ? (
        <div className="card py-10 text-center text-sm text-muted-foreground">
          {error
            ? '数据暂时无法加载'
            : listAvailable
              ? isGroup
                ? '暂无已启用群消息的群组。请先在「群消息」Tab 中启用对应群组，或确保 OneBot / 官方 Bot 已连接。'
                : '暂无已启用好友消息的好友。请先在「好友消息」Tab 中启用对应好友，或确保 OneBot / 官方 Bot 已连接。'
              : isGroup
                ? '暂无群组数据。请确保 OneBot / 官方 Bot 已连接，或等待群列表同步完成。'
                : '暂无好友数据。请确保 OneBot / 官方 Bot 已连接，或等待好友列表同步完成。'}
        </div>
      ) : (
        <div className="data-table-wrap">
          <table className="data-table min-w-[480px]">
            <thead className="data-table-head">
              <tr>
                <th className="px-4 py-2.5 font-medium">{isGroup ? '群名称' : '昵称'}</th>
                <th className="px-3 py-2.5 font-medium">{isGroup ? '群号 / OpenID' : 'QQ 号 / OpenID'}</th>
                {isGroup && <th className="px-3 py-2.5 font-medium">成员数</th>}
                <th className="px-4 py-2.5 text-right font-medium">允许状态查询</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => {
                const rowEditable = listAvailable || (restrict && item.source === 'official')
                const enabled = isItemEnabled(item.id, restrict, enabledIds)
                return (
                  <tr key={item.id} className="transition-colors hover:bg-hover">
                    <td className="px-4 py-3 font-medium text-foreground">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span>{item.name ?? '—'}</span>
                        {item.source === 'official' && (
                          <span className="badge-neutral text-[10px]">官方</span>
                        )}
                      </div>
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-muted-foreground">{item.id}</td>
                    {isGroup && (
                      <td className="px-3 py-3 text-muted-foreground tabular-nums">
                        {item.extra ?? '—'}
                      </td>
                    )}
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center justify-end gap-2">
                        <span
                          className={`text-xs font-medium ${enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
                        >
                          {enabled ? '已启用' : '已关闭'}
                        </span>
                        <ToggleSwitch
                          checked={enabled}
                          disabled={busy || !rowEditable}
                          onChange={(checked) => void handleToggle(item.id, checked)}
                        />
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
