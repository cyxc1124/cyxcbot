import { useListScroll } from '../hooks/useListState'
import { useCallback, useState } from 'react'
import {
  getRustRconGroupPolicies,
  getRustRconUserPolicies,
  resetRustRconGroupPolicy,
  resetRustRconUserPolicy,
  updateRustRconGroupPolicy,
  updateRustRconUserPolicy,
} from '../api/client'
import type { RustRconGroupPolicyItem, RustRconUserPolicyItem } from '../api/types'
import { useRustRconPolicies, type RustBatchResult } from '../hooks/useRustRconPolicies'
import { ConfirmButton } from './ConfirmButton'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import { RustRconPolicyHint, RustRconPolicyTable } from './RustRconPolicyTable'

function BatchResult({ batch, count, disabled, onRetry }: {
  batch: RustBatchResult
  count: number
  disabled: boolean
  onRetry: () => Promise<void> | undefined
}) {
  return (
    <div role="status" className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] border border-border bg-surface-subtle px-3 py-2 text-sm">
      <span>
        批量{batch.enabled ? '启用' : '关闭'}成功 {batch.succeeded} 项，失败 {batch.failed} 项。
        {!disabled && !count && '当前列表中没有需要重试的项目。'}
      </span>
      {count > 0 && (batch.enabled ? (
        <button type="button" className="btn-secondary btn-compact" disabled={disabled} onClick={() => void onRetry()}>
          仅重试失败项（{count}）
        </button>
      ) : (
        <ConfirmButton
          className="btn-secondary btn-compact"
          disabled={disabled}
          dialogTitle="重试关闭 Rust 远控"
          message={`仅重试上次失败且仍需关闭的 ${count} 项，不会修改其他会话。`}
          confirmLabel="确认关闭"
          onConfirm={onRetry}
        >
          仅重试失败项（{count}）
        </ConfirmButton>
      ))}
    </div>
  )
}

function mergeGroupItem(
  existing: RustRconGroupPolicyItem,
  incoming: RustRconGroupPolicyItem,
): RustRconGroupPolicyItem {
  return {
    ...incoming,
    group_name: incoming.group_name ?? existing.group_name,
    member_count: incoming.member_count ?? existing.member_count,
  }
}

function mergeUserItem(
  existing: RustRconUserPolicyItem,
  incoming: RustRconUserPolicyItem,
): RustRconUserPolicyItem {
  return {
    ...incoming,
    nickname: incoming.nickname ?? existing.nickname,
    name: incoming.name ?? existing.name,
  }
}

export function RustRconGroupPolicyTab() {
  useListScroll('rust-groups')
  const [groupListAvailable, setGroupListAvailable] = useState(true)

  const loadGroups = useCallback(async () => {
    const data = await getRustRconGroupPolicies()
    setGroupListAvailable(data.group_list_available)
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
    batch,
    retryCount,
    retryFailed,
    allEnabled,
    noneEnabled,
    busy,
  } = useRustRconPolicies({
    loadingKey: 'rust-rcon-groups',
    loadItems: loadGroups,
    getItemId: (item) => item.group_id,
    mergeItem: mergeGroupItem,
    updateItem: (id, enabled) => updateRustRconGroupPolicy(id, enabled),
    resetItem: resetRustRconGroupPolicy,
    toggleAllSuccessMessage: (enabled) =>
      enabled ? '已为全部群组启用 Rust 远控' : '已为全部群组关闭 Rust 远控',
  })

  const policyEditable = groupListAvailable && !error

  if (loading && groups.length === 0 && !error) return <PageLoading />
  if (error && groups.length === 0) return <LoadErrorBanner message={error} onRetry={retryLoad} />

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 basis-full sm:flex-1">
          <RustRconPolicyHint scope="group" />
        </div>
        {groups.length > 0 && (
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
              dialogTitle="关闭全部群组的 Rust 远控"
              message={`将移除列表中全部 ${groups.length} 个群组的自定义远控权限，恢复为默认关闭。服务器绑定会保留。`}
              confirmLabel="确认关闭"
              onConfirm={() => handleToggleAll(false)}
            >
              全部关闭
            </ConfirmButton>
          </div>
        )}
      </div>
      {!groupListAvailable && groups.length > 0 && (
        <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3.5 py-2 text-xs text-[var(--status-warning-fg)]">
          群列表尚未完整同步（例如部分机器人离线），当前展示可能不完整，暂不可修改远控开关；待连接恢复后再调整。
        </p>
      )}
      {error && <LoadErrorBanner message={error} onRetry={busy ? undefined : retryLoad} />}
      {batch && (
        <BatchResult
          batch={batch}
          count={retryCount}
          disabled={busy || !policyEditable}
          onRetry={retryFailed}
        />
      )}

      {groups.length === 0 ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          {groupListAvailable
            ? '暂无已启用群消息的群组。请先在「群消息」Tab 中启用对应群组，或确保机器人已连接 OneBot。'
            : '暂无群组数据。请确保机器人已连接 OneBot，或等待群列表同步完成。'}
        </p>
      ) : (
        <RustRconPolicyTable
          items={groups}
          getItemId={(group) => group.group_id}
          getDisplayName={(group) => group.group_name}
          idColumnLabel="群号"
          nameColumnLabel="群名称"
          savingIds={savingIds}
          togglingAll={togglingAll}
          editable={policyEditable && !loading}
          onPatch={patchItem}
          onReset={handleReset}
        />
      )}
    </div>
  )
}

export function RustRconUserPolicyTab() {
  useListScroll('rust-friends')
  const [friendListAvailable, setFriendListAvailable] = useState(true)

  const loadUsers = useCallback(async () => {
    const data = await getRustRconUserPolicies()
    setFriendListAvailable(data.friend_list_available)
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
    batch,
    retryCount,
    retryFailed,
    allEnabled,
    noneEnabled,
    busy,
  } = useRustRconPolicies({
    loadingKey: 'rust-rcon-users',
    loadItems: loadUsers,
    getItemId: (item) => item.user_id,
    mergeItem: mergeUserItem,
    updateItem: (id, enabled, row) =>
      updateRustRconUserPolicy(id, {
        enabled,
        name: row.name ?? undefined,
      }),
    resetItem: resetRustRconUserPolicy,
    toggleAllSuccessMessage: (enabled) =>
      enabled ? '已为全部好友启用 Rust 远控' : '已为全部好友关闭 Rust 远控',
  })

  const policyEditable = friendListAvailable && !error

  if (loading && users.length === 0 && !error) return <PageLoading />
  if (error && users.length === 0) return <LoadErrorBanner message={error} onRetry={retryLoad} />

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 basis-full sm:flex-1">
          <RustRconPolicyHint scope="user" />
        </div>
        {users.length > 0 && (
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
              dialogTitle="关闭全部好友的 Rust 远控"
              message={`将移除列表中全部 ${users.length} 个好友的自定义远控权限，恢复为默认关闭。服务器绑定会保留。`}
              confirmLabel="确认关闭"
              onConfirm={() => handleToggleAll(false)}
            >
              全部关闭
            </ConfirmButton>
          </div>
        )}
      </div>
      {!friendListAvailable && users.length > 0 && (
        <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3.5 py-2 text-xs text-[var(--status-warning-fg)]">
          好友列表尚未完整同步（例如部分机器人离线），当前展示可能不完整，暂不可修改远控开关；待连接恢复后再调整。
        </p>
      )}
      {error && <LoadErrorBanner message={error} onRetry={busy ? undefined : retryLoad} />}
      {batch && (
        <BatchResult
          batch={batch}
          count={retryCount}
          disabled={busy || !policyEditable}
          onRetry={retryFailed}
        />
      )}

      {users.length === 0 ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          {friendListAvailable
            ? '暂无已启用好友消息的好友。请先在「好友消息」Tab 中启用对应好友，或确保机器人已连接 OneBot。'
            : '暂无好友数据。请确保机器人已连接 OneBot，或等待好友列表同步完成。'}
        </p>
      ) : (
        <RustRconPolicyTable
          items={users}
          getItemId={(user) => user.user_id}
          getDisplayName={(user) => user.nickname ?? user.name}
          idColumnLabel="QQ 号"
          nameColumnLabel="昵称"
          savingIds={savingIds}
          togglingAll={togglingAll}
          editable={policyEditable && !loading}
          onPatch={patchItem}
          onReset={handleReset}
        />
      )}
    </div>
  )
}
