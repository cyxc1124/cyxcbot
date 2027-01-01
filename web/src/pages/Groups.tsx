import { useListState, useListScroll } from '../hooks/useListState'
import { useCallback, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { ApiClientError, getMessagePolicy, updateMessagePolicy } from '../api/client'
import type { Group, OneBotListStatus } from '../api/types'
import { resolveOneBotListStatus } from '../utils/rosterStatus'
import { MessagePolicyActions } from '../components/MessagePolicyActions'
import { GroupSpecialTitlePolicyTab } from '../components/GroupSpecialTitlePolicyTab'
import { DouyinLinkParserGroupPolicyTab } from '../components/DouyinLinkParserPolicyTabs'
import { LinkParserGroupPolicyTab } from '../components/LinkParserPolicyTabs'
import { XLinkParserGroupPolicyTab } from '../components/XLinkParserPolicyTabs'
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

type GroupsTab =
  | 'message'
  | 'link-groups'
  | 'douyin-link-groups'
  | 'x-link-groups'
  | 'status'
  | 'special-title'

const tabLabels: Record<GroupsTab, string> = {
  message: '群消息', status: '状态查询', 'special-title': '群头衔',
  'link-groups': 'B 站链接', 'douyin-link-groups': '抖音链接', 'x-link-groups': 'X 链接',
}

export function GroupsPage() {
  const { showToast } = useToast()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedTab = searchParams.get('tab') ?? 'message'
  const tab = Object.hasOwn(tabLabels, requestedTab) ? requestedTab as GroupsTab : 'message'
  const [groups, setGroups] = useState<Group[]>([])
  const [revision, setRevision] = useState(0)
  const [restrict, setRestrict] = useState(true)
  const [enabledIds, setEnabledIds] = useState<string[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange(tab)
  const [error, setError] = useState('')
  const [togglingId, setTogglingId] = useState<string | null>(null)
  const [groupListAvailable, setGroupListAvailable] = useState(true)
  const [onebotListStatus, setOnebotListStatus] = useState<OneBotListStatus>('ok')
  const [query, setQuery] = useListState('groups:query', '')
  useListScroll(`groups:${tab}`)

  const load = useCallback(async () => {
    if (tab !== 'message') return
    try {
      const data = await getMessagePolicy()
      setGroups(data.groups)
      setRevision(data.revision)
      setRestrict(data.restrict)
      setEnabledIds(data.enabled_group_ids)
      setGroupListAvailable(data.group_list_available)
      setOnebotListStatus(resolveOneBotListStatus(data.onebot_list_status, data.group_list_available))
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [tab, setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  useMountAsync(load)

  const allGroupIds = useMemo(() => groups.map((g) => g.group_id), [groups])

  const filteredGroups = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return groups
    return groups.filter((g) =>
      (g.group_name ?? '').toLowerCase().includes(keyword) || g.group_id.toLowerCase().includes(keyword),
    )
  }, [groups, query])

  const reportWriteError = (err: unknown) => {
    const message = formatApiError(err, '保存失败')
    if (err instanceof ApiClientError && err.status === 409) setError(message)
    showToast('error', message)
  }

  const handleToggle = async (groupId: string, enabled: boolean) => {
    const nextPolicy = computePolicyAfterToggle(
      groupId,
      enabled,
      allGroupIds,
      restrict,
      enabledIds,
      groupListAvailable,
    )
    const next = {
      restrict: nextPolicy.restrict,
      enabled_group_ids: nextPolicy.enabled_ids,
    }

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_group_ids)
    setTogglingId(groupId)

    try {
      const updated = await updateMessagePolicy({ ...next, revision })
      setRevision(updated.revision)
      setGroups(updated.groups)
      setRestrict(updated.restrict)
      setEnabledIds(updated.enabled_group_ids)
      setGroupListAvailable(updated.group_list_available)
      setOnebotListStatus(resolveOneBotListStatus(updated.onebot_list_status, updated.group_list_available))
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      reportWriteError(err)
      return false
    } finally {
      setTogglingId(null)
    }
  }

  const matchingIds = query.trim() ? filteredGroups.map((row) => row.group_id) : null
  const handleToggleAll = async (enabled: boolean) => {
    if (!groupListAvailable || togglingId !== null || matchingIds?.length === 0) return
    const nextPolicy = matchingIds
      ? computeFilteredPolicy(enabled, matchingIds, allGroupIds, restrict, enabledIds)
      : computeToggleAllPolicy(enabled)
    const next = {
      restrict: nextPolicy.restrict,
      enabled_group_ids: nextPolicy.enabled_ids,
    }

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_group_ids)
    setTogglingId('__all__')

    try {
      const updated = await updateMessagePolicy({ ...next, revision })
      setRevision(updated.revision)
      setGroups(updated.groups)
      setRestrict(updated.restrict)
      setEnabledIds(updated.enabled_group_ids)
      setGroupListAvailable(updated.group_list_available)
      setOnebotListStatus(resolveOneBotListStatus(updated.onebot_list_status, updated.group_list_available))
      const scope = matchingIds ? `匹配的 ${matchingIds.length} 个群组` : '全部群组'
      showToast('success', `${enabled ? '已启用' : '已关闭'}${scope}`)
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      reportWriteError(err)
    } finally {
      setTogglingId(null)
    }
  }

  if (tab === 'message' && loading && groups.length === 0 && !error) return <PageLoading />

  const busy = loading || !!error || togglingId !== null
  const policyEditable = groupListAvailable

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="page-title">群组</h2>
          <p className="page-subtitle">
            管理群消息响应范围、状态查询与群头衔权限，以及链接解析的群级开关
          </p>
        </div>
        {tab === 'message' && groups.length > 0 && (
          <MessagePolicyActions
            scope="群组"
            total={allGroupIds.length}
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
              群列表不完整，暂不可批量调整或修改 OneBot 会话。白名单模式下仍可单独调整列表中的官方群。
            </p>
          )}
          {onebotListStatus === 'offline' && (
            <p className="rounded-[9px] bg-surface-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
              使用官方 Bot 无需连接 OneBot。官方群通过收到群事件发现；
              {restrict ? '可单独调整下方已发现的官方群，允许名单中其他会话保持不变。' : '当前为全部启用模式，官方消息已允许处理。'}
            </p>
          )}
          {error && <LoadErrorBanner message={error} onRetry={loading ? undefined : retryLoad} />}

          {groups.length > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <h3 className="section-title">{matchingIds ? '匹配群组' : '全部群组'}</h3>
                <span className="count-chip">
                  {filteredGroups.length === groups.length
                    ? groups.length
                    : `${filteredGroups.length} / ${groups.length}`}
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
                  placeholder="搜索群名或群号"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
            </div>
          )}

          {groups.length === 0 ? (
            <div className="card py-10 text-center text-sm text-muted-foreground">
              {error
                ? '数据暂时无法加载'
                : onebotListStatus === 'offline'
                  ? '尚未发现官方会话，请先在官方群中 @机器人后刷新。使用 OneBot 时请检查协议端连接。'
                  : groupListAvailable
                    ? '暂无群组数据。请连接 OneBot，或在官方群中 @机器人后刷新。'
                    : '暂无群组数据。请连接 OneBot，或先在官方群中 @机器人后刷新。'}
            </div>
          ) : filteredGroups.length === 0 ? (
            <div className="card flex flex-col items-center gap-2 py-10 text-center">
              <p className="text-sm text-muted-foreground">没有匹配的群组</p>
              <button type="button" className="btn-secondary btn-compact" onClick={() => setQuery('')}>
                清除搜索
              </button>
            </div>
          ) : (
            <div className="data-table-wrap">
              <table className="data-table min-w-[560px]">
                <thead className="data-table-head">
                  <tr>
                    <th className="px-4 py-2.5 font-medium">群名称</th>
                    <th className="px-3 py-2.5 font-medium">群号 / OpenID</th>
                    <th className="px-3 py-2.5 font-medium">成员数</th>
                    <th id="group-message-heading" className="px-4 py-2.5 text-right font-medium">处理群消息</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {filteredGroups.map((group) => {
                    const enabled = isItemEnabled(group.group_id, restrict, enabledIds)
                    const rowEditable = policyEditable || (restrict && group.source === 'official')
                    return (
                      <tr key={group.group_id} className="transition-colors hover:bg-hover">
                        <td id={`group-name-${group.group_id}`} className="px-4 py-3 font-medium text-foreground">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span>{group.group_name ?? '—'}</span>
                            {group.source === 'official' && (
                              <span className="badge-neutral text-[10px]">官方</span>
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                          {group.group_id}
                        </td>
                        <td className="px-3 py-3 text-muted-foreground tabular-nums">
                          {group.member_count ?? '—'}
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
                              ariaLabelledBy={`group-message-heading group-name-${group.group_id}`}
                              onChange={(checked) => handleToggle(group.group_id, checked)}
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

      {tab === 'link-groups' && (
        <div className="card">
          <LinkParserGroupPolicyTab />
        </div>
      )}

      {tab === 'douyin-link-groups' && (
        <div className="card">
          <DouyinLinkParserGroupPolicyTab />
        </div>
      )}

      {tab === 'x-link-groups' && (
        <div className="card">
          <XLinkParserGroupPolicyTab />
        </div>
      )}

      {tab === 'status' && <StatusCheckPolicyTab scope="group" />}

      {tab === 'special-title' && <GroupSpecialTitlePolicyTab />}
    </div>
  )
}
