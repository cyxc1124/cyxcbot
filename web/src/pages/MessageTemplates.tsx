import { useCallback, useMemo, useRef, useState } from 'react'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { getSettings, patchSettings } from '../api/client'
import { ConfirmButton } from '../components/ConfirmButton'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { Icon } from '../components/Icon'
import { LoadErrorBanner } from '../components/LoadErrorBanner'
import { PageLoading } from '../components/LoadingSpinner'
import {
  allTemplateFields,
  groupTemplateFields,
  bilibiliTemplateFields,
  douyinTemplateFields,
  xTemplateFields,
  PREVIEW_SAMPLE_VALUES,
  PREVIEW_SEGMENT_LABELS,
  templateCategoryLabels,
  templatesFromSettings,
  type TemplateCategory,
  type TemplateField,
  type TemplateKey,
} from '../constants/messageTemplates'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { insertIntoTextarea, renderStrictTemplatePreview } from '../utils/messageTemplate'

const PLATFORM_FIELDS: Record<TemplateCategory, TemplateField[]> = {
  bilibili: bilibiliTemplateFields,
  x: xTemplateFields,
  douyin: douyinTemplateFields,
}

const PLATFORM_DESCRIPTIONS: Record<TemplateCategory, string> = {
  bilibili: '自定义动态、直播推送与 B 站链接解析文案',
  x: '自定义推文推送与 X 链接解析文案',
  douyin: '自定义抖音链接解析文案',
}

const EXTRACTION_LABELS: Partial<Record<TemplateKey, string>> = {
  dynamic_template_extract: '成功',
  dynamic_template_extract_empty: '无图',
  dynamic_template_extract_failed: '失败',
  dynamic_template_extract_image_label: '单图标签',
}

function TemplateDetailPanel({
  field,
  value,
  savedValue,
  disabled,
  saving,
  onChange,
  onSave,
  onReset,
  onBack,
}: {
  field: TemplateField
  value: string
  savedValue: string
  disabled: boolean
  saving: boolean
  onChange: (value: string) => void
  onSave: () => void
  onReset: () => void
  onBack: () => void
}) {
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const dirty = value !== savedValue
  const previewVariables = (() => {
    const base = { ...PREVIEW_SAMPLE_VALUES }
    if (field.key === 'link_template_video') {
      base.url = 'https://www.bilibili.com/video/BV1xx411c7mD'
    } else if (field.key === 'link_template_douyin') {
      base.url = 'https://www.douyin.com/video/7123456789012345678'
      base.author = '抖音用户'
      base.title = '示例抖音视频'
    } else if (field.key === 'link_template_x') {
      base.name = 'Elon Musk'
      base.username = 'elonmusk'
      base.url = 'https://x.com/elonmusk/status/1234567890'
      base.media = '[推文图片]'
      base.text = 'Hello from X!'
      base.tweet_id = '1234567890'
    } else if (
      field.key === 'live_template_start' ||
      field.key === 'live_template_end' ||
      field.key === 'link_template_live'
    ) {
      base.url = 'https://live.bilibili.com/12345'
    } else if (field.category === 'x') {
      base.name = 'Elon Musk'
      base.url = 'https://x.com/elonmusk/status/1234567890'
      base.media = '[推文图片]'
    }
    return base
  })()
  const preview = renderStrictTemplatePreview(value, previewVariables, PREVIEW_SEGMENT_LABELS)

  const handleInsert = (token: string) => {
    const textarea = textareaRef.current
    if (!textarea) {
      onChange(value + token)
      return
    }
    const { nextValue, cursor } = insertIntoTextarea(textarea, value, token)
    onChange(nextValue)
    requestAnimationFrame(() => {
      textarea.focus()
      textarea.setSelectionRange(cursor, cursor)
    })
  }

  return (
    <div className="flex flex-col gap-5 xl:h-full xl:min-h-0">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-3">
        <div className="min-w-0">
          <button type="button" className="link-inline mb-1 text-xs lg:hidden" onClick={onBack}>
            ← 返回列表
          </button>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-[16px] leading-6 font-semibold text-foreground">{field.label}</h3>
            {dirty && <span className="badge-warning text-[11px]">未保存</span>}
          </div>
          <p className="mt-0.5 text-xs text-muted-foreground">{field.description}</p>
        </div>
        <ConfirmButton
          className="btn-secondary btn-compact"
          disabled={disabled || saving}
          dialogTitle="恢复默认模板"
          message={`将用「${field.label}」的默认模板替换当前草稿。保存模板后生效。`}
          confirmLabel="确认恢复"
          onConfirm={onReset}
        >
          恢复默认
        </ConfirmButton>
      </div>

      {/* 55:45 编辑与预览并排（窄屏上下排列，先编辑后预览） */}
      <div className="grid min-h-0 flex-1 gap-5 xl:grid-cols-[minmax(0,11fr)_minmax(0,9fr)]">
        <div className="flex min-w-0 flex-col gap-4 xl:min-h-0 xl:overflow-y-auto xl:pr-1">
          <div>
            <div className="mb-1.5 flex items-center justify-between gap-2">
              <label className="label mb-0" htmlFor={`template-${field.key}`}>模板内容</label>
              <span className="text-xs text-muted-foreground tabular-nums">{value.length} / 500</span>
            </div>
            <textarea
              id={`template-${field.key}`}
              ref={textareaRef}
              className="input min-h-40 resize-y font-mono text-[13px] leading-6"
              rows={7}
              maxLength={500}
              value={value}
              disabled={disabled || saving}
              onChange={(e) => onChange(e.target.value)}
            />
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h4 className="text-xs font-semibold text-foreground">可用变量</h4>
              <span className="text-[11px] text-muted-foreground">点击插入到光标位置</span>
            </div>
            <ul className="grid gap-1.5 sm:grid-cols-2">
              {field.variables.map((variable) => (
                <li key={variable.key}>
                  <button
                    type="button"
                    disabled={disabled || saving}
                    title={`${variable.label}：${variable.description}`}
                    aria-label={`插入 {${variable.key}}：${variable.label}`}
                    onClick={() => handleInsert(`{${variable.key}}`)}
                    className="w-full rounded-[9px] border border-border bg-background px-2.5 py-2 text-left transition-colors duration-150 hover:border-foreground/30 hover:bg-hover disabled:opacity-50"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <code className="rounded bg-muted px-1.5 py-0.5 text-[11px] font-semibold text-link">
                        {'{'}{variable.key}{'}'}
                      </code>
                      <span className="truncate text-xs font-medium text-foreground">{variable.label}</span>
                    </div>
                    <p className="mt-1 line-clamp-2 text-[11px] leading-4 text-muted-foreground">
                      {variable.description}
                    </p>
                  </button>
                </li>
              ))}
            </ul>
          </div>

          <div className="flex flex-wrap items-center gap-2.5 border-t border-border pt-4">
            <button
              type="button"
              className="btn-primary"
              disabled={disabled || saving || !dirty}
              onClick={onSave}
            >
              {saving ? '保存中…' : '保存模板'}
            </button>
          </div>
        </div>

        <aside aria-label="消息预览" className="flex min-w-0 flex-col gap-3">
          <div className="kanban-column flex-1 p-3.5">
            <div className="mb-3 flex items-center justify-between gap-2">
              <h4 className="text-xs font-semibold text-foreground">消息预览</h4>
              <span className="text-[11px] text-muted-foreground">示例渲染</span>
            </div>
            <div className="record-card space-y-2.5">
              <div className="flex items-center gap-2">
                <img
                  src="/brand-avatar.png"
                  alt=""
                  aria-hidden="true"
                  width={22}
                  height={22}
                  className="size-[22px] rounded-md border border-border bg-background object-contain"
                />
                <span className="text-xs font-semibold text-foreground">机器草</span>
              </div>
              <pre className="whitespace-pre-wrap break-words font-sans text-[13.5px] leading-relaxed text-body">
                {preview}
              </pre>
            </div>
            <p className="mt-3 text-[11px] leading-5 text-muted-foreground">
              预览严格按模板顺序渲染；<code>{'{media}'}</code>、<code>{'{card}'}</code>、<code>{'{cover}'}</code> 在实际推送时替换为图片。
            </p>
          </div>
        </aside>
      </div>
    </div>
  )
}

type UnsavedPrompt =
  | { kind: 'switch'; targetKey: TemplateKey; label: string }
  | { kind: 'back'; label: string }

export function MessageTemplatesPage({ platform }: { platform: TemplateCategory }) {
  const { showToast } = useToast()
  const [form, setForm] = useState(templatesFromSettings(null))
  const [savedForm, setSavedForm] = useState(templatesFromSettings(null))
  const [selectedKey, setSelectedKey] = useState<TemplateKey | null>(null)
  const [draftValues, setDraftValues] = useState<Partial<Record<TemplateKey, string>>>({})
  const [loading, setLoading] = useLoadingOnKeyChange('message-templates')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [unsavedPrompt, setUnsavedPrompt] = useState<UnsavedPrompt | null>(null)
  const [selectionPlatform, setSelectionPlatform] = useState<TemplateCategory | null>(null)

  const platformFields = PLATFORM_FIELDS[platform]
  const templateGroups = groupTemplateFields(platformFields)

  if (platform !== selectionPlatform) {
    setSelectionPlatform(platform)
    setSelectedKey(null)
    setUnsavedPrompt(null)
  }

  const load = useCallback(async () => {
    try {
      const settings = await getSettings()
      const next = templatesFromSettings(settings)
      setForm(next)
      setSavedForm(next)
      setDraftValues({})
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  useMountAsync(load)

  const getCurrentValue = (key: TemplateKey) => draftValues[key] ?? form[key]

  const isDirty = (key: TemplateKey) => getCurrentValue(key) !== savedForm[key]

  const discardDraftForKey = (key: TemplateKey) => {
    setDraftValues((current) => {
      const next = { ...current }
      delete next[key]
      return next
    })
  }

  const selectTemplate = (key: TemplateKey) => {
    if (key === selectedKey) return
    if (selectedKey && isDirty(selectedKey)) {
      const field = allTemplateFields.find((item) => item.key === selectedKey)
      setUnsavedPrompt({
        kind: 'switch',
        targetKey: key,
        label: field?.label ?? '当前模板',
      })
      return
    }
    setSelectedKey(key)
  }

  const clearSelection = () => {
    if (selectedKey && isDirty(selectedKey)) {
      const field = allTemplateFields.find((item) => item.key === selectedKey)
      setUnsavedPrompt({
        kind: 'back',
        label: field?.label ?? '当前模板',
      })
      return
    }
    setSelectedKey(null)
  }

  const handleUnsavedConfirm = () => {
    if (!unsavedPrompt || !selectedKey) {
      setUnsavedPrompt(null)
      return
    }
    discardDraftForKey(selectedKey)
    if (unsavedPrompt.kind === 'switch') {
      setSelectedKey(unsavedPrompt.targetKey)
    } else {
      setSelectedKey(null)
    }
    setUnsavedPrompt(null)
  }

  const updateCurrent = (value: string) => {
    if (!selectedKey) return
    setDraftValues((current) => ({ ...current, [selectedKey]: value }))
  }

  const handleSave = async () => {
    if (!selectedKey) return
    const field = allTemplateFields.find((item) => item.key === selectedKey)
    if (!field) return

    const value = getCurrentValue(selectedKey).trim() || field.defaultValue
    setSaving(true)
    try {
      const updated = await patchSettings({ [selectedKey]: value })
      const next = templatesFromSettings(updated)
      setForm(next)
      setSavedForm(next)
      setDraftValues((current) => {
        const copy = { ...current }
        delete copy[selectedKey]
        return copy
      })
      showToast('success', '模板已保存')
    } catch (err) {
      showToast('error', formatApiError(err, '保存失败'))
    } finally {
      setSaving(false)
    }
  }

  const handleReset = () => {
    if (!selectedKey) return
    const field = getTemplateFieldSafe(selectedKey)
    if (!field) return
    setDraftValues((current) => ({ ...current, [selectedKey]: field.defaultValue }))
  }

  const selectedField = selectedKey
    ? platformFields.find((item) => item.key === selectedKey) ?? null
    : null
  const showSplit = selectedKey !== null
  const listHiddenOnMobile = showSplit && selectedField

  const pageTitle = `${templateCategoryLabels[platform]}消息模板`
  const pageDescription = PLATFORM_DESCRIPTIONS[platform]

  if (loading && !error) {
    return (
      <div className="flex min-h-[32rem] flex-col gap-4 lg:h-[calc(100dvh-9rem)]">
        <div className="shrink-0">
          <h2 className="page-title">{pageTitle}</h2>
          <p className="page-subtitle">{pageDescription}</p>
        </div>
        <PageLoading />
      </div>
    )
  }

  return (
    <div className="flex min-h-[32rem] flex-col gap-4 lg:h-[calc(100dvh-9rem)]">
      <div className="shrink-0">
        <h2 className="page-title">{pageTitle}</h2>
        <p className="page-subtitle">{pageDescription}</p>
      </div>

      {error && (
        <div className="shrink-0">
          <LoadErrorBanner message={error} onRetry={retryLoad} />
        </div>
      )}

      <div className="flex min-h-0 flex-1 overflow-hidden rounded-[14px] border border-border bg-card lg:divide-x lg:divide-border">
        <aside
          className={`flex min-h-0 min-w-0 shrink-0 flex-col bg-surface-subtle ${
            listHiddenOnMobile ? 'hidden lg:flex' : ''
          } w-full lg:w-64 xl:w-68`}
        >
          <div className="flex min-h-0 flex-1 flex-col">
            <div className="flex shrink-0 items-center justify-between border-b border-border px-3.5 py-2.5">
              <p className="text-xs font-medium text-muted-foreground">模板列表</p>
              <span className="count-chip">{platformFields.length}</span>
            </div>
            <nav aria-label="模板列表" className="min-h-0 flex-1 space-y-2 overflow-y-auto p-2">
              {templateGroups.map((group) => {
                const regular = group.fields.filter((field) => !field.key.startsWith('dynamic_template_extract'))
                const extraction = group.fields.filter((field) => field.key.startsWith('dynamic_template_extract'))
                const renderField = (field: TemplateField) => {
                  const isSelected = selectedKey === field.key
                  const dirty = isDirty(field.key)
                  return (
                    <li key={field.key} className="nav-tree-item">
                      <button
                        type="button"
                        aria-label={field.key === 'dynamic_template_extract' ? '动态图片提取（成功）' : field.label}
                        onClick={() => selectTemplate(field.key)}
                        aria-pressed={isSelected}
                        className={`flex min-h-[32px] w-full items-center gap-2 rounded-[7px] px-2.5 py-1.5 text-left transition-colors duration-150 ${
                          isSelected
                            ? 'bg-sidebar-accent font-semibold text-sidebar-primary'
                            : 'font-medium text-body hover:bg-sidebar-hover hover:text-foreground'
                        }`}
                      >
                        <Icon name="document" className="size-3.5 shrink-0 text-icon-muted" />
                        <div className="flex min-w-0 flex-1 items-center justify-between gap-2">
                          <p className="truncate text-[13px]">{EXTRACTION_LABELS[field.key] ?? field.label}</p>
                          {dirty && (
                            <span
                              className="size-1.5 shrink-0 rounded-full bg-[var(--status-warning-fg)]"
                              title="有未保存的修改"
                            />
                          )}
                        </div>
                      </button>
                    </li>
                  )
                }
                return (
                  <details key={group.label} open className="group/templates">
                    <summary className="flex min-h-[32px] cursor-pointer list-none items-center gap-1.5 rounded-[7px] px-2 py-1.5 text-xs font-semibold text-foreground transition-colors hover:bg-sidebar-hover [&::-webkit-details-marker]:hidden">
                      <Icon name="chevron-right" className="size-3 shrink-0 text-icon-muted transition-transform duration-150 group-open/templates:rotate-90" />
                      {group.label}
                    </summary>
                    <ul className="nav-tree ml-3 space-y-0.5 pl-3">
                      {regular.map(renderField)}
                      {extraction.length > 0 && (
                        <li>
                          <details open className="group/extraction">
                            <summary className="flex min-h-[30px] cursor-pointer list-none items-center gap-1.5 rounded-[7px] px-2 py-1 text-[12.5px] font-medium text-muted-foreground transition-colors hover:bg-sidebar-hover hover:text-foreground [&::-webkit-details-marker]:hidden">
                              <Icon name="chevron-right" className="size-3 shrink-0 text-icon-muted transition-transform duration-150 group-open/extraction:rotate-90" />
                              动态图片提取
                            </summary>
                            <ul className="nav-tree ml-3 space-y-0.5 pl-3">{extraction.map(renderField)}</ul>
                          </details>
                        </li>
                      )}
                    </ul>
                  </details>
                )
              })}
            </nav>
          </div>
        </aside>

        {showSplit && selectedField && (
          <section aria-label="模板编辑" className="min-w-0 flex-1 bg-card p-4 lg:min-h-0 lg:overflow-y-auto lg:p-5">
            <TemplateDetailPanel
              field={selectedField}
              value={getCurrentValue(selectedKey)}
              savedValue={savedForm[selectedKey]}
              disabled={Boolean(error)}
              saving={saving}
              onChange={updateCurrent}
              onSave={() => void handleSave()}
              onReset={handleReset}
              onBack={clearSelection}
            />
          </section>
        )}

        {!showSplit && !error && (
          <section className="hidden min-h-0 min-w-0 flex-1 flex-col items-center justify-center gap-1.5 overflow-y-auto bg-card p-6 text-center lg:flex">
            <p className="text-sm font-medium text-foreground">请选择要编辑的消息模板</p>
            <p className="text-xs text-muted-foreground">从左侧列表任选一项即可编辑内容并查看实时预览。</p>
          </section>
        )}
      </div>

      <ConfirmDialog
        open={unsavedPrompt !== null}
        title="未保存的修改"
        message={
          unsavedPrompt ? (
            <>
              「{unsavedPrompt.label}」有未保存的修改，
              {unsavedPrompt.kind === 'switch' ? '切换模板' : '返回列表'}
              后将丢失这些更改。
            </>
          ) : (
            ''
          )
        }
        confirmLabel={unsavedPrompt?.kind === 'switch' ? '仍要切换' : '仍要返回'}
        cancelLabel="继续编辑"
        onCancel={() => setUnsavedPrompt(null)}
        onConfirm={handleUnsavedConfirm}
      />
    </div>
  )
}

function getTemplateFieldSafe(key: TemplateKey): TemplateField | undefined {
  return allTemplateFields.find((item) => item.key === key)
}
