import { useCallback, useState } from 'react'
import {
  getLinkParserGroupPolicies,
  getLinkParserUserPolicies,
  resetLinkParserGroupPolicy,
  resetLinkParserUserPolicy,
  updateLinkParserGroupPolicy,
  updateLinkParserUserPolicy,
} from '../api/client'
import type {
  LinkParserGroupPolicyItem,
  LinkParserUserPolicyItem,
  OneBotListStatus,
} from '../api/types'
import { useLinkParserPolicies } from '../hooks/useLinkParserPolicies'
import { resolveOneBotListStatus } from '../utils/rosterStatus'
import { ConfirmButton } from './ConfirmButton'
import { LoadErrorBanner } from './LoadErrorBanner'
import { GlobalPolicyHint, LinkParserPolicyTable } from './LinkParserPolicyTable'
import { PageLoading } from './LoadingSpinner'

function mergeGroupItem(
  existing: LinkParserGroupPolicyItem,
  incoming: LinkParserGroupPolicyItem,
): LinkParserGroupPolicyItem {
  return {
    ...incoming,
    group_name: incoming.group_name ?? existing.group_name,
    member_count: incoming.member_count ?? existing.member_count,
  }
}

function mergeUserItem(
  existing: LinkParserUserPolicyItem,
  incoming: LinkParserUserPolicyItem,
): LinkParserUserPolicyItem {
  return {
    ...incoming,
    nickname: incoming.nickname ?? existing.nickname,
    name: incoming.name ?? existing.name,
  }
}

function BulkToggleButtons({
  label,
  disableMessage,
  enableLabel = '启用可编辑项',
  disableLabel = '关闭可编辑项',
  busy,
  editable,
  allEnabled,
  noneEnabled,
  onEnable,
  onDisable,
}: {
  label: string
  disableMessage: string
  enableLabel?: string
  disableLabel?: string
  busy: boolean
  editable: boolean
  allEnabled: boolean
  noneEnabled: boolean
  onEnable: () => void
  onDisable: () => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="mr-0.5 text-xs font-medium text-muted-foreground">{label}</span>
      <button
        type="button"
        className={`btn-secondary btn-compact${editable && !allEnabled ? ' disabled:opacity-100' : ''}`}
        aria-busy={busy || undefined}
        disabled={busy || !editable || allEnabled}
        onClick={onEnable}
      >
        {enableLabel}
      </button>
      <ConfirmButton
        className={`btn-secondary btn-compact${editable && !noneEnabled ? ' disabled:opacity-100' : ''}`}
        aria-busy={busy || undefined}
        disabled={busy || !editable || noneEnabled}
        dialogTitle={`批量关闭 B 站${label}`}
        message={disableMessage}
        confirmLabel="确认关闭"
        onConfirm={onDisable}
      >
        {disableLabel}
      </ConfirmButton>
    </div>
  )
}

export function LinkParserGroupPolicyTab() {
  const [groupListAvailable, setGroupListAvailable] = useState(true)
  const [groupListStatus, setGroupListStatus] = useState<OneBotListStatus>('ok')

  const loadGroups = useCallback(async () => {
    const data = await getLinkParserGroupPolicies()
    setGroupListAvailable(data.group_list_available)
    setGroupListStatus(resolveOneBotListStatus(data.onebot_list_status, data.group_list_available))
    return data.groups
  }, [])

  const {
    items: groups,
    loading,
    error,
    retryLoad,
    savingIds,
    togglingAll,
    patchItem,
    handleReset,
    handleToggleAll,
    handleToggleAllSendVideo,
    allEnabled,
    noneEnabled,
    allSendVideoEnabled,
    noneSendVideoEnabled,
    busy,
  } = useLinkParserPolicies({
    loadingKey: 'link-parser-groups',
    editable: groupListAvailable,
    loadItems: loadGroups,
    getItemId: (item) => item.group_id,
    mergeItem: mergeGroupItem,
    updateItem: (id, payload) => updateLinkParserGroupPolicy(id, payload),
    resetItem: resetLinkParserGroupPolicy,
    toggleAllSuccessMessage: (enabled) =>
      enabled ? '已为可编辑群组启用 B 站链接解析' : '已为可编辑群组关闭 B 站链接解析',
    toggleAllSendVideoSuccessMessage: (enabled) =>
      enabled ? '已为可编辑群组启用发送视频' : '已为可编辑群组关闭发送视频',
  })

  const editableCount = groups.filter((group) => group.editable ?? groupListAvailable).length

  if (loading && groups.length === 0 && !error) return <PageLoading />
  if (error && groups.length === 0) return <LoadErrorBanner message={error} onRetry={retryLoad} />

  return (
    <div className="space-y-4">
      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1fr)_auto]">
        <div className="min-w-0">
          <GlobalPolicyHint scope="group" />
        </div>
        {groups.length > 0 && (
          <div className="flex min-w-0 flex-col items-start gap-2 xl:items-end">
            <BulkToggleButtons
              label="链接解析"
              disableMessage={`将关闭 ${editableCount} 个可编辑群组的视频、直播和动态链接解析，同时关闭发送视频。只读群组不受影响。`}
              busy={busy}
              editable={editableCount > 0}
              allEnabled={allEnabled}
              noneEnabled={noneEnabled}
              onEnable={() => void handleToggleAll(true)}
              onDisable={() => handleToggleAll(false)}
            />
            <BulkToggleButtons
              label="发送视频"
              disableMessage={`将关闭 ${editableCount} 个可编辑群组的发送视频功能。保留各群的链接解析设置。`}
              busy={busy}
              editable={editableCount > 0}
              allEnabled={allSendVideoEnabled}
              noneEnabled={noneSendVideoEnabled}
              onEnable={() => void handleToggleAllSendVideo(true)}
              onDisable={() => handleToggleAllSendVideo(false)}
            />
          </div>
        )}
      </div>
      {!groupListAvailable && groups.length > 0 && (
        <p className={`rounded-[9px] px-3 py-2 text-xs ${groupListStatus === 'offline' ? 'bg-surface-subtle text-muted-foreground' : 'bg-[var(--status-warning-bg)] text-[var(--status-warning-fg)]'}`}>
          {groupListStatus === 'offline'
            ? '使用官方 Bot 无需连接 OneBot。当前仅展示已缓存的官方 QQ 群，可单独修改其解析策略。'
            : 'OneBot 群列表尚未完整同步，数字 QQ 群暂为只读；已缓存的官方 QQ 群可编辑。'}
        </p>
      )}
      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

      {groups.length === 0 ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          {groupListAvailable
            ? '暂无已启用群消息的群组。请先在「群消息」Tab 中启用对应群组，或确保 OneBot / 官方 Bot 已连接。'
            : groupListStatus === 'offline'
              ? '暂无已启用群消息的官方 QQ 群。请先在官方群 @ 机器人发送消息，再到「群消息」中启用对应群组。'
              : '暂无群组数据。请确保 OneBot / 官方 Bot 已连接，或等待群列表同步完成。'}
        </p>
      ) : (
        <LinkParserPolicyTable
          items={groups}
          getItemId={(group) => group.group_id}
          getDisplayName={(group) => group.group_name}
          idColumnLabel="群号 / OpenID"
          nameColumnLabel="群名称"
          savingIds={savingIds}
          togglingAll={togglingAll}
          editable={groupListAvailable}
          onPatch={patchItem}
          onReset={handleReset}
        />
      )}
    </div>
  )
}

export function LinkParserUserPolicyTab() {
  const [friendListAvailable, setFriendListAvailable] = useState(true)
  const [friendListStatus, setFriendListStatus] = useState<OneBotListStatus>('ok')

  const loadUsers = useCallback(async () => {
    const data = await getLinkParserUserPolicies()
    setFriendListAvailable(data.friend_list_available)
    setFriendListStatus(resolveOneBotListStatus(data.onebot_list_status, data.friend_list_available))
    return data.users
  }, [])

  const {
    items: users,
    loading,
    error,
    retryLoad,
    savingIds,
    togglingAll,
    patchItem,
    handleReset,
    handleToggleAll,
    handleToggleAllSendVideo,
    allEnabled,
    noneEnabled,
    allSendVideoEnabled,
    noneSendVideoEnabled,
    busy,
  } = useLinkParserPolicies({
    loadingKey: 'link-parser-users',
    editable: friendListAvailable,
    loadItems: loadUsers,
    getItemId: (item) => item.user_id,
    mergeItem: mergeUserItem,
    updateItem: (id, payload, row) =>
      updateLinkParserUserPolicy(id, {
        name: row.name ?? undefined,
        video_enabled: payload.video_enabled,
        live_enabled: payload.live_enabled,
        dynamic_enabled: payload.dynamic_enabled,
        send_video_enabled: payload.send_video_enabled,
      }),
    resetItem: resetLinkParserUserPolicy,
    toggleAllSuccessMessage: (enabled) =>
      enabled ? '已为可编辑好友启用 B 站链接解析' : '已为可编辑好友关闭 B 站链接解析',
    toggleAllSendVideoSuccessMessage: (enabled) =>
      enabled ? '已为可编辑好友启用发送视频' : '已为可编辑好友关闭发送视频',
  })

  const editableCount = users.filter((user) => user.editable ?? friendListAvailable).length

  if (loading && users.length === 0 && !error) return <PageLoading />
  if (error && users.length === 0) return <LoadErrorBanner message={error} onRetry={retryLoad} />

  return (
    <div className="space-y-4">
      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1fr)_auto]">
        <div className="min-w-0">
          <GlobalPolicyHint scope="user" />
        </div>
        {users.length > 0 && (
          <div className="flex min-w-0 flex-col items-start gap-2 xl:items-end">
            <BulkToggleButtons
              label="链接解析"
              disableMessage={`将关闭 ${editableCount} 个可编辑好友的视频、直播和动态链接解析，同时关闭发送视频。只读好友不受影响。`}
              busy={busy}
              editable={editableCount > 0}
              allEnabled={allEnabled}
              noneEnabled={noneEnabled}
              onEnable={() => void handleToggleAll(true)}
              onDisable={() => handleToggleAll(false)}
            />
            <BulkToggleButtons
              label="发送视频"
              disableMessage={`将关闭 ${editableCount} 个可编辑好友的发送视频功能。保留各好友的链接解析设置。`}
              busy={busy}
              editable={editableCount > 0}
              allEnabled={allSendVideoEnabled}
              noneEnabled={noneSendVideoEnabled}
              onEnable={() => void handleToggleAllSendVideo(true)}
              onDisable={() => handleToggleAllSendVideo(false)}
            />
          </div>
        )}
      </div>
      {!friendListAvailable && users.length > 0 && (
        <p className={`rounded-[9px] px-3 py-2 text-xs ${friendListStatus === 'offline' ? 'bg-surface-subtle text-muted-foreground' : 'bg-[var(--status-warning-bg)] text-[var(--status-warning-fg)]'}`}>
          {friendListStatus === 'offline'
            ? '使用官方 Bot 无需连接 OneBot。当前仅展示已缓存的官方 QQ 用户，可单独修改其解析策略。'
            : 'OneBot 好友列表尚未完整同步，数字 QQ 用户暂为只读；已缓存的官方 QQ 用户可编辑。'}
        </p>
      )}
      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

      {users.length === 0 ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          {friendListAvailable
            ? '暂无已启用好友消息的好友。请先在「好友消息」Tab 中启用对应好友，或确保 OneBot / 官方 Bot 已连接。'
            : friendListStatus === 'offline'
              ? '暂无已启用好友消息的官方 QQ 用户。请先私聊机器人，再到「好友消息」中启用对应用户。'
              : '暂无好友数据。请确保 OneBot / 官方 Bot 已连接，或等待好友列表同步完成。'}
        </p>
      ) : (
        <LinkParserPolicyTable
          items={users}
          getItemId={(user) => user.user_id}
          getDisplayName={(user) => user.nickname ?? user.name}
          idColumnLabel="QQ 号 / OpenID"
          nameColumnLabel="昵称"
          savingIds={savingIds}
          togglingAll={togglingAll}
          editable={friendListAvailable}
          onPatch={patchItem}
          onReset={handleReset}
        />
      )}
    </div>
  )
}
