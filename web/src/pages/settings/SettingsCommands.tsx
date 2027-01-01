import { SaveActions } from '../../components/SaveActions'
import { useState, type FormEvent } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { Link } from 'react-router-dom'
import { patchSettings } from '../../api/client'
import type { SettingsUpdate } from '../../api/types'
import { ConfirmButton } from '../../components/ConfirmButton'
import { CommandAliasCard } from '../../components/CommandAliasCard'
import {
  COMMAND_FIELDS,
  DEFAULT_EXTRA_PREFIXES,
  type CommandField,
  type CoreCommandId,
} from '../../constants/commandAliases'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import {
  buildExtraPrefixesText,
  commandChanges,
  buildForm,
  parseLines,
  type CommandForm,
  type CommandFormValue,
} from './commandsForm'
import { useSettingsForm } from './SettingsContext'

function ExtraPrefixesCard({
  text,
  disabled,
  onTextChange,
  onReset,
}: {
  text: string
  disabled: boolean
  onTextChange: (text: string) => void
  onReset: () => void
}) {
  return (
    <div className="card space-y-3.5">
      <div className="border-b border-border pb-3">
        <h3 className="section-title">习惯性前缀</h3>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">
          除部署配置的 <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">COMMAND_START</code>{' '}
          外，额外始终生效的命令前缀，留空表示不启用任何习惯性前缀。
        </p>
      </div>
      <div>
        <div className="mb-1.5 flex items-center justify-between gap-2">
          <label className="label mb-0 text-xs text-muted-foreground" htmlFor="command-extra-prefixes">
            前缀（每行一个）
          </label>
          <ConfirmButton
            className="link-inline text-xs disabled:opacity-50"
            disabled={disabled}
            dialogTitle="恢复默认前缀"
            message="将用默认前缀替换当前输入。保存设置后生效。"
            confirmLabel="确认恢复"
            onConfirm={onReset}
          >
            恢复默认
          </ConfirmButton>
        </div>
        <textarea
          id="command-extra-prefixes"
          className="input min-h-20 font-mono text-[13px] leading-6"
          placeholder={DEFAULT_EXTRA_PREFIXES.join('\n')}
          value={text}
          disabled={disabled}
          onChange={(e) => onTextChange(e.target.value)}
        />
      </div>
    </div>
  )
}

export function SettingsCommandsPage() {
  const { showToast } = useToast()
  const { settings, setSettings, formDisabled, load } = useSettingsForm()
  const [saving, setSaving] = useState(false)
  const [syncedSettings, setSyncedSettings] = useState(settings)
  const [form, setForm] = useState<CommandForm>(() => buildForm(settings))
  const [extraPrefixesText, setExtraPrefixesText] = useState(() =>
    buildExtraPrefixesText(settings),
  )

  if (settings !== syncedSettings) {
    setSyncedSettings(settings)
    setForm(buildForm(settings))
    setExtraPrefixesText(buildExtraPrefixesText(settings))
  }

  const updateField = (id: CoreCommandId, patch: Partial<CommandFormValue>) => {
    setForm((current) => ({ ...current, [id]: { ...current[id]!, ...patch } }))
  }

  const handleReset = (field: CommandField) => {
    updateField(field.id as CoreCommandId, {
      enabled: true,
      text: field.defaultTriggers.join('\n'),
    })
  }

  const aliases = commandChanges(form, buildForm(settings))
  const extraPrefixes = parseLines(extraPrefixesText)
  const patch: SettingsUpdate = {}
  if (Object.keys(aliases).length) patch.command_aliases = aliases
  if (extraPrefixes.join('\n') !== buildExtraPrefixesText(settings)) {
    patch.command_extra_prefixes = extraPrefixes
  }
  const dirty = Object.keys(patch).length > 0
  const [saveError, setSaveError] = useState('')
  const discard = () => {
    setForm(buildForm(settings))
    setExtraPrefixesText(buildExtraPrefixesText(settings))
    setSaveError('')
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (formDisabled || saving) return
    if (!dirty) {
      showToast('info', '命令设置没有变化')
      return
    }
    for (const field of COMMAND_FIELDS) {
      const value = form[field.id]
      if (!value) continue
      const triggers = parseLines(value.text)
      if (value.enabled && triggers.length === 0) {
        setSaveError(`「${field.label}」已启用但未填写触发词`)
        showToast('error', `「${field.label}」已启用但未填写触发词`)
        return
      }
    }

    setSaveError('')
    setSaving(true)
    try {
      const updated = await patchSettings(patch)
      setSettings(updated)
      setForm(buildForm(updated))
      setExtraPrefixesText(buildExtraPrefixesText(updated))
      showToast('success', '命令设置已保存')
      await load()
    } catch (err) {
      setSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="space-y-1.5 text-xs leading-5 text-muted-foreground">
        <p>
          自定义每条命令的触发词，保存后立即生效，无需重启。关闭后该命令不再响应；已填写的触发词会保留，方便随时重新启用。Rust 群管相关命令请在{' '}
          <Link to="/rust/remote/commands" className="link-inline">Rust 管理 → 远控与权限 → 群管命令</Link> 中配置，AI 图片检测的触发词请在{' '}
          <Link to="/ai-image/command" className="link-inline">AI 图片检测 → 触发命令</Link> 中配置。
        </p>
        <p>
          启用命令后仍按原有规则检查权限。状态查询的额外用户授权见{' '}
          <Link to="/system/permissions" className="link-inline">系统权限</Link>，会话级授权见{' '}
          <Link to="/groups?tab=status" className="link-inline">群组</Link> /{' '}
          <Link to="/friends?tab=status" className="link-inline">好友</Link>。
        </p>
      </div>

      {settings && settings.command_prefixes.length > 0 && (
        <p className="rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs leading-5 text-muted-foreground">
          当前生效的命令前缀：
          <code className="mx-1 rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
            {settings.command_prefixes.join(' ')}
          </code>
          ，所有命令统一遵循此前缀集合。除「动态图片提取」「群头衔设置」必须带前缀外，其余命令也支持直接发送触发词或 @机器人 触发，无需前缀。前缀来自部署的{' '}
          <code className="font-mono">COMMAND_START</code>{' '}
          环境变量（改需重启）与下方「习惯性前缀」（改后立即生效）。
        </p>
      )}

      <ExtraPrefixesCard
        text={extraPrefixesText}
        disabled={formDisabled || saving}
        onTextChange={setExtraPrefixesText}
        onReset={() => setExtraPrefixesText(DEFAULT_EXTRA_PREFIXES.join('\n'))}
      />

      <div className="space-y-3.5">
        {COMMAND_FIELDS.map((field) => {
          const value = form[field.id]
          if (!value) return null
          return (
            <CommandAliasCard
              key={field.id}
              field={field}
              value={value}
              disabled={formDisabled || saving}
              onToggle={(enabled) => updateField(field.id as CoreCommandId, { enabled })}
              onTextChange={(text) => updateField(field.id as CoreCommandId, { text })}
              onReset={() => handleReset(field)}
            />
          )
        })}
      </div>

      <SaveActions sticky dirty={dirty} busy={saving || formDisabled} error={saveError} onDiscard={discard}>
        <button type="submit" className="settings-save" disabled={saving || formDisabled || !dirty}>
          {saving ? '保存中…' : '保存设置'}
        </button>
      </SaveActions>
    </form>
  )
}
