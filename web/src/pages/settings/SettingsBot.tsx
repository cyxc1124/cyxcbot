import { ConfirmButton } from '../../components/ConfirmButton'
import { SaveActions } from '../../components/SaveActions'
import { useState, type FormEvent } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { Link } from 'react-router-dom'
import { ApiClientError, patchSettings } from '../../api/client'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { useSettingsForm } from './SettingsContext'

function parseQqInput(raw: string): string[] {
  return [
    ...new Set(
      raw
        .split(/[\s,，;；]+/)
        .map((item) => item.trim())
        .filter((item) => item.length > 0),
    ),
  ]
}

function formatQqInput(qqList: string[]): string {
  return qqList.join('\n')
}

function isAllowedUserId(value: string): boolean {
  return /^\d+$/.test(value) || /^[A-Za-z0-9_-]{8,64}$/.test(value)
}

function validateQqList(list: string[]): string[] | null {
  const invalid = list.filter((qq) => !isAllowedUserId(qq))
  if (invalid.length > 0) return invalid
  return null
}

export function SettingsBotPage() {
  const { showToast } = useToast()
  const { settings, setSettings, formDisabled, load } = useSettingsForm()
  const [saving, setSaving] = useState(false)
  const [superuserText, setSuperuserText] = useState(() =>
    formatQqInput(settings?.nonebot_superusers ?? []),
  )
  const [statusCheckText, setStatusCheckText] = useState(() =>
    formatQqInput(settings?.status_check_allowed_qq ?? []),
  )
  const [syncedSettings, setSyncedSettings] = useState(settings)
  const [saveError, setSaveError] = useState('')
  const [conflict, setConflict] = useState(false)

  if (settings !== syncedSettings) {
    setSyncedSettings(settings)
    if (settings) {
      setConflict(false)
      setSaveError('')
      setSuperuserText(formatQqInput(settings.nonebot_superusers))
      setStatusCheckText(formatQqInput(settings.status_check_allowed_qq))
    }
  }

  const superusers = parseQqInput(superuserText)
  const statusCheck = parseQqInput(statusCheckText)
  const superusersChanged = formatQqInput(superusers) !== formatQqInput(settings?.nonebot_superusers ?? [])
  const statusChanged = formatQqInput(statusCheck) !== formatQqInput(settings?.status_check_allowed_qq ?? [])
  const dirty = !!settings && (superusersChanged || statusChanged)
  const discard = () => {
    setSuperuserText(formatQqInput(settings?.nonebot_superusers ?? []))
    setStatusCheckText(formatQqInput(settings?.status_check_allowed_qq ?? []))
    setSaveError('')
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (!settings || !dirty || saving || formDisabled || conflict) return
    const invalidSuper = superusersChanged && validateQqList(superusers)
    const invalidStatus = statusChanged && validateQqList(statusCheck)
    if (invalidSuper) {
      setSaveError(`超级用户 QQ 号格式无效：${invalidSuper.join('、')}`)
      return
    }
    if (invalidStatus) {
      setSaveError(`状态查询 QQ 号格式无效：${invalidStatus.join('、')}`)
      return
    }

    setSaveError('')
    setSaving(true)
    try {
      const updated = await patchSettings({
        ...(superusersChanged && {
          nonebot_superusers: superusers,
          nonebot_superusers_revision: settings.nonebot_superusers_revision,
        }),
        ...(statusChanged && {
          status_check_allowed_qq: statusCheck,
          status_check_allowed_qq_revision: settings.status_check_allowed_qq_revision,
        }),
      })
      setSettings(updated)
      setSuperuserText(formatQqInput(updated.nonebot_superusers))
      setStatusCheckText(formatQqInput(updated.status_check_allowed_qq))
      showToast('success', '权限设置已保存')
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 409) {
        setConflict(true)
        setSaveError('权限名单已变化，本次修改未保存。已保留草稿，请先复制需要保留的内容，再重新读取名单。')
      } else {
        setSaveError(formatApiError(err, '保存失败'))
      }
    } finally {
      setSaving(false)
    }
  }

  const superuserCount = superusers.length
  const statusCheckCount = statusCheck.length

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-4">
        <div className="border-b border-border pb-3">
          <div className="flex items-center gap-2">
            <h3 className="section-title">超级用户</h3>
            <span className="count-chip">{superuserCount}</span>
          </div>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            对应 NoneBot 的 <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">SUPERUSER</code>{' '}
            权限。超级用户可查询机器人状态，并在其他插件中享有更高权限。
          </p>
        </div>

        <div>
          <label className="label" htmlFor="nonebot_superusers">
            超级用户 QQ 号
          </label>
          <textarea
            id="nonebot_superusers"
            className="input min-h-24 font-mono text-sm"
            placeholder="每行一个 QQ 号或官方 openid"
            value={superuserText}
            disabled={formDisabled || saving}
            onChange={(e) => setSuperuserText(e.target.value)}
          />
          <p className="mt-1.5 text-xs text-muted-foreground">
            每行一个 QQ 号，或官方 openid（非数字 QQ 号）。保存后同步到运行中的机器人，无需重启。
          </p>
        </div>
      </div>

      <div className="card space-y-4">
        <div className="border-b border-border pb-3">
          <div className="flex items-center gap-2">
            <h3 className="section-title">状态查询额外授权</h3>
            <span className="count-chip">{statusCheckCount}</span>
          </div>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            允许非超级用户使用{' '}
            <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">/status</code>{' '}
            、<code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">/状态</code>{' '}
            查询运行状态（任意群或好友均可触发）。超级用户已默认拥有此权限。按群或好友授权请在对应会话页面中配置。
          </p>
        </div>

        <div>
          <label className="label" htmlFor="status_check_allowed_qq">
            额外允许的 QQ 号
          </label>
          <textarea
            id="status_check_allowed_qq"
            className="input min-h-24 font-mono text-sm"
            placeholder="每行一个 QQ 号或官方 openid"
            value={statusCheckText}
            disabled={formDisabled || saving}
            onChange={(e) => setStatusCheckText(e.target.value)}
          />
          <p className="mt-1.5 text-xs text-muted-foreground">
            也可使用逗号、分号或空格分隔。无权限用户发送命令时机器人不会回复。
          </p>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-4">
        <p className="text-xs text-muted-foreground">
          按会话授权：
          <Link to="/groups?tab=status" className="link-inline mx-1">群组权限</Link>
          /
          <Link to="/friends?tab=status" className="link-inline ml-1">好友权限</Link>
        </p>
      </div>
      <SaveActions sticky dirty={dirty} busy={saving || formDisabled} error={saveError} onDiscard={conflict ? undefined : discard}>
        {conflict && (
          <ConfirmButton
            className="btn-secondary"
            disabled={saving || formDisabled}
            dialogTitle="重新读取权限名单"
            message="读取成功后，两份名单的草稿都会被最新内容替换。"
            confirmLabel="放弃草稿并重新读取"
            onConfirm={async () => {
              setSaving(true)
              try {
                await load()
              } finally {
                setSaving(false)
              }
            }}
          >
            重新读取名单
          </ConfirmButton>
        )}
        <button type="submit" className="settings-save" disabled={saving || formDisabled || !dirty || conflict}>
          {saving ? '保存中…' : '保存权限'}
        </button>
      </SaveActions>

      <details className="rounded-[10px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
        <summary className="cursor-pointer font-medium text-body hover:text-foreground">权限与命令说明</summary>
        <p className="mt-2 border-t border-border pt-2 leading-5">
          全局命令开关与触发词在 <Link to="/system/commands" className="link-inline">命令</Link> 中管理；群组和好友的能力权限仍按会话单独配置。
        </p>
      </details>
    </form>
  )
}
