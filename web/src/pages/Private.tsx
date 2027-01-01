import { useListState, useListScroll } from '../hooks/useListState'
import { useCallback, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { ApiClientError, getPrivateMessagePolicy, updatePrivateMessagePolicy } from '../api/client'
import type { Friend, OneBotListStatus } from '../api/types'
import { resolveOneBotListStatus } from '../utils/rosterStatus'
import { MessagePolicyActions } from '../components/MessagePolicyActions'
import { DouyinLinkParserUserPolicyTab } from '../components/DouyinLinkParserPolicyTabs'
import { LinkParserUserPolicyTab } from '../components/LinkParserPolicyTabs'
import { XLinkParserUserPolicyTab } from '../components/XLinkParserPolicyTabs'
import { Icon } from '../components/Icon'
import { LoadErrorBanner } from '../components/LoadErrorBanner'
import { PageLoading } from '../components/LoadingSpinner'
import { SubPageTabs } from '../components/SubPageTabs'
import { StatusCheckPolicyTab } from '../components/StatusCheckPolicyTab'
import { ToggleSwitch } from '../components/ToggleSwitch'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import {
  computeFilteredPolicy,
  computePolicyAfterToggle,
  computeToggleAllPolicy,
  isItemEnabled,
} from '../utils/restrictPolicy'

type PrivateTab =
  | 'message'
  | 'link-users'
  | 'douyin-link-users'
  | 'x-link-users'
  | 'status'

const tabLabels: Record<PrivateTab, string> = {
  message: '好友消息', status: '状态查询', 'link-users': 'B 站链接',
  'douyin-link-users': '抖音链接', 'x-link-users': 'X 链接',
}

export function PrivatePage() {
  const { showToast } = useToast()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedTab = searchParams.get('tab') ?? 'message'
  const tab = Object.hasOwn(tabLabels, requestedTab) ? requestedTab as PrivateTab : 'message'
  const [users, setUsers] = useState<Friend[]>([])
  const [revision, setRevision] = useState(0)
  const [restrict, setRestrict] = useState(true)
  const [enabledIds, setEnabledIds] = useState<string[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange(tab)
  const [error, setError] = useState('')
  const [togglingId, setTogglingId] = useState<string | null>(null)
  const [friendListAvailable, setFriendListAvailable] = useState(true)
  const [onebotListStatus, setOnebotListStatus] = useState<OneBotListStatus>('ok')
  const [query, setQuery] = useListState('friends:query', '')
  useListScroll(`friends:${tab}`)

  const load = useCallback(async () => {
    if (tab !== 'message') return
    try {
      const data = await getPrivateMessagePolicy()
      setUsers(data.users)
      setRevision(data.revision)
      setRestrict(data.restrict)
      setEnabledIds(data.enabled_user_ids)
      setFriendListAvailable(data.friend_list_available)
      setOnebotListStatus(resolveOneBotListStatus(data.onebot_list_status, data.friend_list_available))
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [tab, setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  useMountAsync(load)

  const allUserIds = useMemo(() => users.map((u) => u.user_id), [users])

  const filteredUsers = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return users
    return users.filter((u) =>
      (u.nickname ?? '').toLowerCase().includes(keyword) || u.user_id.toLowerCase().includes(keyword),
    )
  }, [users, query])

  const reportWriteError = (err: unknown) => {
    const message = formatApiError(err, '保存失败')
    if (err instanceof ApiClientError && err.status === 409) setError(message)
    showToast('error', message)
  }

  const handleToggle = async (userId: string, enabled: boolean) => {
    const nextPolicy = computePolicyAfterToggle(
      userId,
      enabled,
      allUserIds,
      restrict,
      enabledIds,
      friendListAvailable,
    )
    const next = {
      restrict: nextPolicy.restrict,
      enabled_user_ids: nextPolicy.enabled_ids,
    }

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_user_ids)
    setTogglingId(userId)

    try {
      const updated = await updatePrivateMessagePolicy({ ...next, revision })
      setRevision(updated.revision)
      setUsers(updated.users)
      setRestrict(updated.restrict)
      setEnabledIds(updated.enabled_user_ids)
      setFriendListAvailable(updated.friend_list_available)
      setOnebotListStatus(resolveOneBotListStatus(updated.onebot_list_status, updated.friend_list_available))
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      reportWriteError(err)
      return false
    } finally {
      setTogglingId(null)
    }
  }

  const matchingIds = query.trim() ? filteredUsers.map((row) => row.user_id) : null
  const handleToggleAll = async (enabled: boolean) => {
    if (!friendListAvailable || togglingId !== null || matchingIds?.length === 0) return
    const nextPolicy = matchingIds
      ? computeFilteredPolicy(enabled, matchingIds, allUserIds, restrict, enabledIds)
      : computeToggleAllPolicy(enabled)
    const next = {
      restrict: nextPolicy.restrict,
      enabled_user_ids: nextPolicy.enabled_ids,
    }

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_user_ids)
    setTogglingId('__all__')

    try {
      const updated = await updatePrivateMessagePolicy({ ...next, revision })
      setRevision(updated.revision)
      setUsers(updated.users)
      setRestrict(updated.restrict)
      setEnabledIds(updated.enabled_user_ids)
      setFriendListAvailable(updated.friend_list_available)
      setOnebotListStatus(resolveOneBotListStatus(updated.onebot_list_status, updated.friend_list_available))
      const scope = matchingIds ? `匹配的 ${matchingIds.length} 个好友` : '全部好友'
      showToast('success', `${enabled ? '已启用' : '已关闭'}${scope}`)
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      reportWriteError(err)
    } finally {
      setTogglingId(null)
    }
  }

  if (tab === 'message' && loading && users.length === 0 && !error) return <PageLoading />

  const busy = loading || !!error || togglingId !== null
  const policyEditable = friendListAvailable

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="page-title">好友</h2>
          <p className="page-subtitle">
            管理好友消息响应范围、状态查询权限，以及链接解析的用户级开关
          </p>
        </div>
        {tab === 'message' && users.length > 0 && (
          <MessagePolicyActions
            scope="好友"
            total={allUserIds.length}
            matchingIds={matchingIds}
            restrict={restrict}
            enabledIds={enabledIds}
            disabled={busy || !policyEditable}
            onApply={handleToggleAll}
            onClearSearch={() => setQuery('')}
          />
        )}
      </div>

      <SubPageTabs
        tabs={tabLabels}
        value={tab}
        onChange={(value) => setSearchParams((current) => { current.set('tab', value); return current })}
      />

      {tab === 'message' && (
        <div className="space-y-4">
          {onebotListStatus === 'incomplete' && (
            <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs text-[var(--status-warning-fg)]">
              好友列表不完整，暂不可批量调整或修改 OneBot 会话。白名单模式下仍可单独调整列表中的官方好友。
            </p>
          )}
          {onebotListStatus === 'offline' && (
            <p className="rounded-[9px] bg-surface-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
              使用官方 Bot 无需连接 OneBot。官方好友通过收到私聊事件发现；
              {restrict ? '可单独调整下方已发现的官方好友，允许名单中其他会话保持不变。' : '当前为全部启用模式，官方消息已允许处理。'}
            </p>
          )}
          {error && <LoadErrorBanner message={error} onRetry={loading ? undefined : retryLoad} />}

          {users.length > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <h3 className="section-title">{matchingIds ? '匹配好友' : '好友列表'}</h3>
                <span className="count-chip">
                  {filteredUsers.length === users.length
                    ? users.length
                    : `${filteredUsers.length} / ${users.length}`}
                </span>
                <span className="badge-neutral text-[11px]">
                  {restrict ? '白名单模式' : '全部允许'}
                </span>
              </div>
              <div className="relative w-full sm:w-64">
                <Icon name="search" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-icon-muted" />
                <input
                  type="search"
                  className="input min-h-8 py-1.5 pl-8 text-xs"
                  placeholder="搜索昵称或 QQ 号"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
            </div>
          )}

          {users.length === 0 ? (
            <div className="card py-10 text-center text-sm text-muted-foreground">
              {error
                ? '数据暂时无法加载'
                : onebotListStatus === 'offline'
                  ? '尚未发现官方会话，请先向官方 Bot 发一条私聊消息后刷新。使用 OneBot 时请检查协议端连接。'
                  : friendListAvailable
                    ? '暂无好友数据。OneBot 需在线且支持好友列表；官方 Bot 收到私聊后会显示对应用户。'
                    : '暂无好友数据。请连接 OneBot，或先向官方 Bot 发一条私聊消息后刷新。'}
            </div>
          ) : filteredUsers.length === 0 ? (
            <div className="card flex flex-col items-center gap-2 py-10 text-center">
              <p className="text-sm text-muted-foreground">没有匹配的好友</p>
              <button type="button" className="btn-secondary btn-compact" onClick={() => setQuery('')}>
                清除搜索
              </button>
            </div>
          ) : (
            <div className="data-table-wrap">
              <table className="data-table min-w-[480px]">
                <thead className="data-table-head">
                  <tr>
                    <th className="px-4 py-2.5 font-medium">昵称</th>
                    <th className="px-3 py-2.5 font-medium">QQ 号 / OpenID</th>
                    <th id="private-message-heading" className="px-4 py-2.5 text-right font-medium">处理好友消息</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {filteredUsers.map((user) => {
                    const enabled = isItemEnabled(user.user_id, restrict, enabledIds)
                    const rowEditable = policyEditable || (restrict && user.source === 'official')
                    return (
                      <tr key={user.user_id} className="transition-colors hover:bg-hover">
                        <td id={`friend-name-${user.user_id}`} className="px-4 py-3 font-medium text-foreground">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span>{user.nickname ?? '—'}</span>
                            {user.source === 'official' && (
                              <span className="badge-neutral text-[10px]">官方</span>
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                          {user.user_id}
                        </td>
                        <td className="px-4 py-3 text-right">
                          <div className="inline-flex items-center justify-end gap-2">
                            <span
                              className={`text-xs font-medium ${enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
                            >
                              {enabled ? '已启用' : '已关闭'}
                            </span>
                            <ToggleSwitch immediate
                              checked={enabled}
                              disabled={busy || !rowEditable}
                              ariaLabelledBy={`private-message-heading friend-name-${user.user_id}`}
                              onChange={(checked) => handleToggle(user.user_id, checked)}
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
      )}

      {tab === 'link-users' && (
        <div className="card">
          <LinkParserUserPolicyTab />
        </div>
      )}

      {tab === 'douyin-link-users' && (
        <div className="card">
          <DouyinLinkParserUserPolicyTab />
        </div>
      )}

      {tab === 'x-link-users' && (
        <div className="card">
          <XLinkParserUserPolicyTab />
        </div>
      )}

      {tab === 'status' && <StatusCheckPolicyTab scope="friend" />}
    </div>
  )
}
