import { decimalInteger } from '../utils/decimalInteger'
import { SaveActions } from './SaveActions'
import { useCallback, useMemo, useState } from 'react'
import { UnsavedChanges } from './UnsavedChanges'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import {
  getGroupSpecialTitlePolicy,
  updateGroupSpecialTitlePolicy,
} from '../api/client'
import type { Group } from '../api/types'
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

export function GroupSpecialTitlePolicyTab() {
  const { showToast } = useToast()
  const [groups, setGroups] = useState<Group[]>([])
  const [restrict, setRestrict] = useState(true)
  const [enabledIds, setEnabledIds] = useState<string[]>([])
  const [dailyLimit, setDailyLimit] = useState(10)
  const [dailyLimitDraft, setDailyLimitDraft] = useState('10')
  const [loading, setLoading] = useLoadingOnKeyChange('special-title-group')
  const [error, setError] = useState('')
  const [togglingId, setTogglingId] = useState<string | null>(null)
  const [savingDailyLimit, setSavingDailyLimit] = useState(false)
  const [groupListAvailable, setGroupListAvailable] = useState(true)

  const items = groups
    .filter((g) => g.source !== 'official')
    .map((g) => ({ id: g.group_id, name: g.group_name, extra: g.member_count }))
  const allIds = items.map((item) => item.id)

  const load = useCallback(async () => {
    try {
      const data = await getGroupSpecialTitlePolicy()
      setGroups(data.groups)
      setRestrict(data.restrict)
      setEnabledIds(data.enabled_group_ids)
      setDailyLimit(data.daily_limit)
      setDailyLimitDraft(String(data.daily_limit))
      setGroupListAvailable(data.group_list_available)
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  useMountAsync(load)

  const applyResponse = (data: Awaited<ReturnType<typeof getGroupSpecialTitlePolicy>>, savedLimit: boolean) => {
    setGroups(data.groups)
    setRestrict(data.restrict)
    setEnabledIds(data.enabled_group_ids)
    setDailyLimit(data.daily_limit)
    if (savedLimit || dailyLimitDraft === String(dailyLimit)) {
      setDailyLimitDraft(String(data.daily_limit))
    }
    setGroupListAvailable(data.group_list_available)
  }

  const savePolicy = async (payload: Parameters<typeof updateGroupSpecialTitlePolicy>[0]) =>
    applyResponse(await updateGroupSpecialTitlePolicy(payload), 'daily_limit' in payload)

  const handleToggle = async (itemId: string, enabled: boolean) => {
    const next = computePolicyAfterToggle(itemId, enabled, allIds, restrict, enabledIds)

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_ids)
    setTogglingId(itemId)

    try {
      await savePolicy({
        restrict: next.restrict,
        enabled_group_ids: next.enabled_ids,
      })
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      showToast('error', err instanceof Error ? err.message : '保存失败')
      return false
    } finally {
      setTogglingId(null)
    }
  }

  const handleToggleAll = async (enabled: boolean) => {
    const next = computeToggleAllPolicy(enabled)

    const prevRestrict = restrict
    const prevEnabledIds = enabledIds
    setRestrict(next.restrict)
    setEnabledIds(next.enabled_ids)
    setTogglingId('__all__')

    try {
      await savePolicy({
        restrict: next.restrict,
        enabled_group_ids: next.enabled_ids,
      })
      showToast('success', enabled ? '已启用全部群组' : '已关闭全部群组')
    } catch (err) {
      setRestrict(prevRestrict)
      setEnabledIds(prevEnabledIds)
      showToast('error', err instanceof Error ? err.message : '保存失败')
    } finally {
      setTogglingId(null)
    }
  }

  const [saveError, setSaveError] = useState('')
  const dirty = dailyLimitDraft !== String(dailyLimit)
  const parsed = decimalInteger(dailyLimitDraft)
  const limitError = !dailyLimitDraft
    ? '请输入每日上限。若不限制次数，请明确填写 0。'
    : !Number.isInteger(parsed) || parsed > 100 ? '每日上限须为 0–100 的整数' : ''
  const discard = () => {
    setDailyLimitDraft(String(dailyLimit))
    setSaveError('')
  }
  const handleSaveDailyLimit = async () => {
    if (limitError || busy) return
    if (parsed === dailyLimit) {
      setDailyLimitDraft(String(dailyLimit))
      return
    }

    setSaveError('')
    setSavingDailyLimit(true)
    try {
      await savePolicy({ daily_limit: parsed })
      showToast('success', '每日上限已保存')
    } catch (err) {
      setSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSavingDailyLimit(false)
    }
  }

  if (loading && items.length === 0 && !error) return <PageLoading />

  const allEnabled = !restrict
  const noneEnabled = restrict && enabledIds.length === 0
  const busy = togglingId !== null || savingDailyLimit
  const policyEditable = groupListAvailable

  return (
    <div className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-4">
        <div className="border-b border-border pb-3">
          <h3 className="section-title">每日使用上限</h3>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            每个群每位成员每天最多可成功设置专属头衔的次数（按北京时间自然日计算，全局统一）。设为{' '}
            <span className="font-medium text-foreground">0</span> 表示不限制。
          </p>
        </div>
        <div className="flex flex-wrap items-end gap-3">
          <div className="max-w-xs flex-1">
            <label className="label" htmlFor="special_title_daily_limit">
              每人每日上限（次）
            </label>
            <input
              id="special_title_daily_limit"
              required
              inputMode="numeric"
              aria-invalid={!!limitError}
              aria-describedby={limitError ? 'daily-limit-error' : undefined}
              type="number"
              min={0}
              max={100}
              className="input tabular-nums"
              value={dailyLimitDraft}
              disabled={busy}
              onChange={(e) => { setDailyLimitDraft(e.target.value); setSaveError('') }}
            />
            {limitError && (
              <p id="daily-limit-error" role="alert" className="mt-1 text-xs leading-5 text-[var(--status-danger-fg)]">
                {limitError}
              </p>
            )}
          </div>
          <SaveActions dirty={dirty} busy={busy} error={saveError} onDiscard={discard}>
            <button type="button" className="btn-primary" disabled={busy || !dirty || !!limitError} onClick={() => void handleSaveDailyLimit()}>
              {savingDailyLimit ? '保存中…' : '保存上限'}
            </button>
          </SaveActions>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs leading-5 text-muted-foreground">
          配置哪些群可使用{' '}
          <code className="rounded bg-muted px-1 py-0.5 text-[11px]">/头衔</code>、
          <code className="rounded bg-muted px-1 py-0.5 text-[11px]">#头衔</code>{' '}
          自助设置 QQ 专属头衔。仅显示已启用「群消息」的 OneBot 群，官方 QQ Bot 不支持群头衔。需机器人为群主且协议端支持设置头衔。成功或失败均不在群内回复。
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
              dialogTitle="关闭全部群头衔权限"
              message="所有 OneBot 群都将无法通过头衔命令自助设置专属头衔。已设置的头衔会保留。"
              confirmLabel="确认关闭"
              onConfirm={() => handleToggleAll(false)}
            >
              全部关闭
            </ConfirmButton>
          </div>
        )}
      </div>

      {!groupListAvailable && items.length > 0 && (
        <p className="rounded-[9px] bg-[var(--status-warning-bg)] px-3.5 py-2.5 text-xs text-[var(--status-warning-fg)]">
          群列表尚未完整同步（例如部分机器人离线），暂不可修改群头衔白名单；可先调整每日上限，待连接恢复后再改群组开关。
        </p>
      )}

      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

      {items.length === 0 ? (
        <div className="card py-10 text-center text-sm text-muted-foreground">
          {error
            ? '数据暂时无法加载'
            : '暂无已启用群消息的 OneBot 群。请先在「群消息」Tab 中启用对应群组，或确保机器人已连接 OneBot。'}
        </div>
      ) : (
        <div className="data-table-wrap">
          <table className="data-table min-w-[480px]">
            <thead className="data-table-head">
              <tr>
                <th className="px-4 py-2.5 font-medium">群名称</th>
                <th className="px-3 py-2.5 font-medium">群号</th>
                <th className="px-3 py-2.5 font-medium">成员数</th>
                <th className="px-4 py-2.5 text-right font-medium">允许群头衔</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {items.map((item) => {
                const enabled = isItemEnabled(item.id, restrict, enabledIds)
                return (
                  <tr key={item.id} className="transition-colors hover:bg-hover">
                    <td className="px-4 py-3 font-medium text-foreground">
                      {item.name ?? '—'}
                    </td>
                    <td className="px-3 py-3 font-mono text-xs text-muted-foreground">{item.id}</td>
                    <td className="px-3 py-3 text-muted-foreground tabular-nums">{item.extra ?? '—'}</td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex items-center justify-end gap-2">
                        <span
                          className={`text-xs font-medium ${enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
                        >
                          {enabled ? '已启用' : '已关闭'}
                        </span>
                        <ToggleSwitch immediate
                          checked={enabled}
                          disabled={busy || !policyEditable}
                          onChange={(checked) => handleToggle(item.id, checked)}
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
