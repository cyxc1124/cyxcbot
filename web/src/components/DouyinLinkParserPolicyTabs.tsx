import { useCallback, useState } from 'react'
import {
  getDouyinLinkParserGroupPolicies,
  getDouyinLinkParserUserPolicies,
  resetDouyinLinkParserGroupPolicy,
  resetDouyinLinkParserUserPolicy,
  updateDouyinLinkParserGroupPolicy,
  updateDouyinLinkParserUserPolicy,
} from '../api/client'
import type {
  DouyinLinkParserGroupPolicyItem,
  DouyinLinkParserUserPolicyItem,
  OneBotListStatus,
} from '../api/types'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { formatApiError } from '../utils/apiError'
import { resolveOneBotListStatus } from '../utils/rosterStatus'
import { useToast } from '../contexts/ToastContext'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import { ToggleSwitch } from './ToggleSwitch'

function Hint({ scope }: { scope: 'group' | 'user' }) {
  return (
    <div className="space-y-1 text-xs leading-5 text-muted-foreground">
      <p>
        在下方为每个{scope === 'group' ? '群' : '好友'}单独开启抖音链接解析；关闭时不解析。
        未配置 Cookie 时仍会尝试游客态解析；建议在「抖音 → 账号」配置以提高成功率。
      </p>
      {scope === 'group' && (
        <p>仅显示已启用「群消息」的群；关闭群消息的群不会响应任何消息，也无法配置。</p>
      )}
      {scope === 'user' && (
        <p>仅显示已启用「好友消息」的好友；关闭好友消息的用户不会响应任何指令，也无法配置。</p>
      )}
    </div>
  )
}

export function DouyinLinkParserGroupPolicyTab() {
  const { showToast } = useToast()
  const [items, setItems] = useState<DouyinLinkParserGroupPolicyItem[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange('douyin-link-groups')
  const [error, setError] = useState('')
  const [savingIds, setSavingIds] = useState<Set<string>>(new Set())
  const [listAvailable, setListAvailable] = useState(true)
  const [listStatus, setListStatus] = useState<OneBotListStatus>('ok')

  const load = useCallback(async () => {
    try {
      const data = await getDouyinLinkParserGroupPolicies()
      setItems(data.groups)
      setListAvailable(data.group_list_available)
      setListStatus(resolveOneBotListStatus(data.onebot_list_status, data.group_list_available))
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [setLoading])

  useMountAsync(load)
  const retryLoad = createRetryHandler(load, setLoading)

  const handleToggle = async (groupId: string, enabled: boolean) => {
    const prev = items.find((row) => row.group_id === groupId)
    if (!prev) return
    setItems((current) =>
      current.map((row) =>
        row.group_id === groupId ? { ...row, enabled, customized: enabled } : row,
      ),
    )
    setSavingIds((s) => new Set(s).add(groupId))
    try {
      const data = enabled
        ? await updateDouyinLinkParserGroupPolicy(groupId, { enabled: true })
        : await resetDouyinLinkParserGroupPolicy(groupId)
      setItems((current) =>
        current.map((row) => (row.group_id === groupId ? data.item : row)),
      )
    } catch (err) {
      setItems((current) => current.map((row) => row.group_id === groupId ? prev : row))
      showToast('error', formatApiError(err, '保存失败'))
      return false
    } finally {
      setSavingIds((s) => {
        const next = new Set(s)
        next.delete(groupId)
        return next
      })
    }
  }

  if (loading && items.length === 0 && !error) return <PageLoading />

  return (
    <div className="space-y-4">
      <Hint scope="group" />
      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}
      {listStatus !== 'ok' && !error && (
        <p className={`rounded-[9px] px-3 py-2 text-xs ${listStatus === 'offline' ? 'bg-surface-subtle text-muted-foreground' : 'bg-[var(--status-warning-bg)] text-[var(--status-warning-fg)]'}`}>
          {listStatus === 'offline'
            ? '当前未连接 OneBot；已缓存的官方群可直接配置，官方 QQ 无需连接 OneBot。'
            : '群列表不完整，数字 QQ 群暂为只读。可单独配置列表中的官方群。'}
        </p>
      )}
      {items.length === 0 && !error ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          暂无可配置的群
        </p>
      ) : (
        <div className="data-table-wrap">
          <table className="data-table min-w-[480px]">
            <thead className="data-table-head">
              <tr>
                <th className="px-4 py-2.5 font-medium">群名称</th>
                <th className="px-3 py-2.5 font-medium">群号 / OpenID</th>
                <th className="px-3 py-2.5 font-medium">来源</th>
                <th className="px-4 py-2.5 text-right font-medium">抖音链接</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => {
                const saving = savingIds.has(item.group_id)
                return (
                  <tr key={item.group_id} className="transition-colors hover:bg-hover">
                    <td className="px-4 py-3 font-medium text-foreground">
                      {item.group_name ?? '—'}
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                      {item.group_id}
                    </td>
                    <td className="px-3 py-3">
                      <span className="badge-neutral text-[10px]">
                        {item.source === 'official' ? '官方 QQ' : 'OneBot'}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center gap-2">
                        <span
                          className={`text-xs font-medium ${item.enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
                        >
                          {item.enabled ? '已启用' : '已关闭'}
                        </span>
                        <ToggleSwitch immediate
                          checked={item.enabled}
                          disabled={!(item.editable ?? listAvailable)}
                          busy={saving}
                          onChange={(checked) => handleToggle(item.group_id, checked)}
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

export function DouyinLinkParserUserPolicyTab() {
  const { showToast } = useToast()
  const [items, setItems] = useState<DouyinLinkParserUserPolicyItem[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange('douyin-link-users')
  const [error, setError] = useState('')
  const [savingIds, setSavingIds] = useState<Set<string>>(new Set())
  const [listAvailable, setListAvailable] = useState(true)
  const [listStatus, setListStatus] = useState<OneBotListStatus>('ok')

  const load = useCallback(async () => {
    try {
      const data = await getDouyinLinkParserUserPolicies()
      setItems(data.users)
      setListAvailable(data.friend_list_available)
      setListStatus(resolveOneBotListStatus(data.onebot_list_status, data.friend_list_available))
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [setLoading])

  useMountAsync(load)
  const retryLoad = createRetryHandler(load, setLoading)

  const handleToggle = async (userId: string, enabled: boolean) => {
    const prev = items.find((row) => row.user_id === userId)
    if (!prev) return
    setItems((current) =>
      current.map((row) =>
        row.user_id === userId ? { ...row, enabled, customized: enabled } : row,
      ),
    )
    setSavingIds((s) => new Set(s).add(userId))
    try {
      const data = enabled
        ? await updateDouyinLinkParserUserPolicy(userId, { enabled: true })
        : await resetDouyinLinkParserUserPolicy(userId)
      setItems((current) =>
        current.map((row) => (row.user_id === userId ? data.item : row)),
      )
    } catch (err) {
      setItems((current) => current.map((row) => row.user_id === userId ? prev : row))
      showToast('error', formatApiError(err, '保存失败'))
      return false
    } finally {
      setSavingIds((s) => {
        const next = new Set(s)
        next.delete(userId)
        return next
      })
    }
  }

  if (loading && items.length === 0 && !error) return <PageLoading />

  return (
    <div className="space-y-4">
      <Hint scope="user" />
      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}
      {listStatus !== 'ok' && !error && (
        <p className={`rounded-[9px] px-3 py-2 text-xs ${listStatus === 'offline' ? 'bg-surface-subtle text-muted-foreground' : 'bg-[var(--status-warning-bg)] text-[var(--status-warning-fg)]'}`}>
          {listStatus === 'offline'
            ? '当前未连接 OneBot；已缓存的官方用户可直接配置，官方 QQ 无需连接 OneBot。'
            : '好友列表不完整，数字 QQ 用户暂为只读。可单独配置列表中的官方好友。'}
        </p>
      )}
      {items.length === 0 && !error ? (
        <p className="rounded-[10px] border border-dashed border-border py-8 text-center text-sm text-muted-foreground">
          暂无可配置的好友
        </p>
      ) : (
        <div className="data-table-wrap">
          <table className="data-table min-w-[480px]">
            <thead className="data-table-head">
              <tr>
                <th className="px-4 py-2.5 font-medium">昵称</th>
                <th className="px-3 py-2.5 font-medium">QQ / OpenID</th>
                <th className="px-3 py-2.5 font-medium">来源</th>
                <th className="px-4 py-2.5 text-right font-medium">抖音链接</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => {
                const saving = savingIds.has(item.user_id)
                return (
                  <tr key={item.user_id} className="transition-colors hover:bg-hover">
                    <td className="px-4 py-3 font-medium text-foreground">
                      {item.nickname ?? item.name ?? '—'}
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-muted-foreground">
                      {item.user_id}
                    </td>
                    <td className="px-3 py-3">
                      <span className="badge-neutral text-[10px]">
                        {item.source === 'official' ? '官方 QQ' : 'OneBot'}
                      </span>
                    </td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center gap-2">
                        <span
                          className={`text-xs font-medium ${item.enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
                        >
                          {item.enabled ? '已启用' : '已关闭'}
                        </span>
                        <ToggleSwitch immediate
                          checked={item.enabled}
                          disabled={!(item.editable ?? listAvailable)}
                          busy={saving}
                          onChange={(checked) => handleToggle(item.user_id, checked)}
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
