import { SaveActions } from '../../components/SaveActions'
import { useState, type FormEvent } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { useHasDraft } from '../../hooks/useConfirmDiscard'
import { getAiImageCache } from '../../api/client'
import type { Settings } from '../../api/types'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { ToggleSwitch } from '../../components/ToggleSwitch'
import { ValidatedForm, ValidatedInput } from '../../components/ValidatedForm'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { useSettingsForm } from './SettingsContext'

/** 需与 shared/config/ai_image.py 的 CACHE_MAX_ENTRIES_* 保持一致 */
const DEFAULT_MAX_ENTRIES = 500
const MAX_ENTRIES_LIMIT = 10000

type CacheSettings = Partial<Pick<Settings, 'ai_image_cache_enabled' | 'ai_image_cache_max_entries'>>

function formFrom(settings: Settings | null) {
  return {
    enabled: settings?.ai_image_cache_enabled ?? true,
    maxEntries: String(settings?.ai_image_cache_max_entries ?? DEFAULT_MAX_ENTRIES),
  }
}

/** 缓存开关与条数上限；保存后通知页面刷新列表（调低上限会立即清理）。 */
export function AiImageCacheSettingsCard({ onSaved, onTrimming }: {
  onSaved: () => void | Promise<void>
  onTrimming?: (busy: boolean) => void
}) {
  const hasDraftReplies = useHasDraft('cache-entry')
  const { showToast } = useToast()
  const { settings, formDisabled, saving, savePartial, saveError, setSaveError } = useSettingsForm()
  const [form, setForm] = useState(() => formFrom(settings))
  const [syncedSettings, setSyncedSettings] = useState(settings)
  const [checking, setChecking] = useState(false)
  const [pending, setPending] = useState<{ payload: CacheSettings; excess?: number } | null>(null)
  const savedLimit = settings?.ai_image_cache_max_entries ?? DEFAULT_MAX_ENTRIES
  const disabled = formDisabled || saving || checking

  if (settings !== syncedSettings) {
    setSyncedSettings(settings)
    setForm(formFrom(settings))
    setPending(null)
  }

  const maxEntries = Number(form.maxEntries)
  const enabledChanged = form.enabled !== formFrom(settings).enabled
  const dirty = enabledChanged || maxEntries !== savedLimit
  const discard = () => {
    setForm(formFrom(settings))
    setSaveError('')
  }

  const blockCleanup = () => {
    if (!hasDraftReplies()) return false
    setSaveError('清理可能删除正在编辑的记录。请先保存或放弃下方未保存的检测回复，再调低上限。')
    setPending(null)
    return true
  }

  const save = async (payload: CacheSettings) => {
    const lowering = payload.ai_image_cache_max_entries !== undefined && payload.ai_image_cache_max_entries < savedLimit
    if (pending && blockCleanup()) return
    if (lowering) onTrimming?.(true)
    try {
      if (await savePartial(payload)) await onSaved()
    } finally {
      if (lowering) onTrimming?.(false)
      setPending(null)
    }
  }

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!dirty || disabled || pending) return
    const element = event.currentTarget
    if (!Number.isInteger(maxEntries) || maxEntries < 1 || maxEntries > MAX_ENTRIES_LIMIT) {
      showToast('error', `最多保留条数须为 1–${MAX_ENTRIES_LIMIT} 的整数`)
      return
    }
    const payload: CacheSettings = {
      ...(enabledChanged && { ai_image_cache_enabled: form.enabled }),
      ...(maxEntries !== savedLimit && { ai_image_cache_max_entries: maxEntries }),
    }
    if (maxEntries < savedLimit) {
      setChecking(true)
      try {
        // 保存前重新统计，当前页可能只有部分记录，且用户可能刚刚复核过回复。
        const { total, unedited_total: unedited } = await getAiImageCache(1, 1)
        if (!element.isConnected) return
        if ((unedited ?? total) > maxEntries) {
          if (blockCleanup()) return
          setPending({ payload, excess: unedited == null ? undefined : unedited - maxEntries })
          return
        }
      } catch (err) {
        const message = formatApiError(err, '无法核对缓存数量，请重试')
        setSaveError(message)
        showToast('error', message)
        return
      } finally {
        setChecking(false)
      }
    }
    await save(payload)
  }

  return (
    <ValidatedForm className="card space-y-4" onSubmit={(event) => void handleSubmit(event)}>
      <UnsavedChanges when={dirty} />
      <div className="border-b border-border pb-3">
        <h3 className="section-title">缓存设置</h3>
        <p className="mt-0.5 text-xs text-muted-foreground">保存后立即生效。</p>
      </div>
      <div className="flex items-center justify-between gap-4 rounded-[10px] border border-border bg-surface-subtle px-3.5 py-3">
        <div className="min-w-0 flex-1">
          <div id="ai-image-cache-enabled" className="text-sm font-medium text-foreground">启用检测缓存</div>
          <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
            关闭后每次都重新检测，也不再保存新结果；已保存的记录保留，仍可在下方查看、修改或删除。
          </p>
        </div>
        <ToggleSwitch
          checked={form.enabled}
          disabled={disabled}
          ariaLabelledBy="ai-image-cache-enabled"
          onChange={(enabled) => setForm({ ...form, enabled })}
        />
      </div>
      <div className="setting-row">
        <label className="label pt-2" htmlFor="ai-image-cache-max-entries">未修改记录上限</label>
        <div>
          <ValidatedInput
            id="ai-image-cache-max-entries"
            type="number"
            min={1}
            max={MAX_ENTRIES_LIMIT}
            className="input w-40 tabular-nums"
            value={form.maxEntries}
            disabled={disabled}
            onChange={(event) => setForm({ ...form, maxEntries: event.target.value })}
          />
          <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
            1–{MAX_ENTRIES_LIMIT} 条，默认 {DEFAULT_MAX_ENTRIES}。调低上限需要清理时，会先请你确认，再删除最久未被询问的记录。修改过的回复不计入上限。每条记录含一张预览图，通常几十 KB。
          </p>
        </div>
      </div>
      <SaveActions dirty={dirty} busy={disabled} error={saveError} onDiscard={discard}>
        {/* 核对数量期间保留触发按钮的焦点，取消弹框时可自动返回。 */}
        <button
          type="submit"
          className="settings-save aria-disabled:cursor-wait"
          disabled={formDisabled || saving || !dirty}
          aria-disabled={checking || undefined}
          aria-busy={checking || undefined}
        >
          {checking ? '核对中…' : saving ? '保存中…' : '保存设置'}
        </button>
      </SaveActions>
      {pending && (
        <ConfirmDialog
          open
          title="调低缓存上限并清理记录"
          message={
            <div className="space-y-2">
              <p>
                未修改记录上限将从 {savedLimit} 条调低到{' '}
                {pending.payload.ai_image_cache_max_entries} 条。
                {pending.excess == null
                  ? '当前服务未提供未修改记录数，保存后可能会清理超出上限的记录。'
                  : `按当前数量，预计立即清理 ${pending.excess} 条记录。`}
              </p>
              <p>优先删除最久未被询问的记录及其预览图，无法撤销。已保存的人工回复会保留。</p>
            </div>
          }
          confirmLabel="确认保存并清理"
          loading={saving}
          confirmDisabled={formDisabled}
          onConfirm={() => void save(pending.payload)}
          onCancel={() => setPending(null)}
        />
      )}
    </ValidatedForm>
  )
}
