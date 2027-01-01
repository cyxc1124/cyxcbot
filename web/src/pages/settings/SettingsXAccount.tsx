import { PasswordInput } from '../../components/PasswordInput'
import { SaveActions } from '../../components/SaveActions'
import { useState } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import {
  clearXBearer,
  saveXBearer,
  testXBearer,
} from '../../api/client'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { ProxySettingCard } from './ProxySettingCard'
import { useSettingsForm } from './SettingsContext'

export function SettingsXAccountPage() {
  const { showToast } = useToast()
  const { settings, formDisabled, load } = useSettingsForm()
  const [bearerText, setBearerText] = useState('')
  const [savingBearer, setSavingBearer] = useState(false)
  const [clearingBearer, setClearingBearer] = useState(false)
  const [testingBearer, setTestingBearer] = useState(false)
  const [showClearConfirm, setShowClearConfirm] = useState(false)

  const [saveError, setSaveError] = useState('')
  const dirty = bearerText.trim() !== ''
  const discard = () => {
    setBearerText('')
    setSaveError('')
  }

  const configured = Boolean(settings?.x_api_bearer?.configured)
  const unreadable = settings?.x_api_bearer?.unreadable
  const busy = formDisabled || savingBearer || clearingBearer || testingBearer

  const handleSaveBearer = async () => {
    const value = bearerText.trim()
    if (!value) {
      showToast('error', '请粘贴 Bearer Token')
      return
    }
    setSaveError('')
    setSavingBearer(true)
    try {
      const result = await saveXBearer(value)
      setBearerText('')
      showToast('success', result.message || 'Bearer Token 已保存')
      await load()
    } catch (err) {
      setSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSavingBearer(false)
    }
  }

  const handleClearBearer = async () => {
    setClearingBearer(true)
    try {
      const result = await clearXBearer()
      showToast('success', result.message || '已清除 Bearer Token')
      setShowClearConfirm(false)
      await load()
    } catch (err) {
      showToast('error', formatApiError(err, '清除失败'))
    } finally {
      setClearingBearer(false)
    }
  }

  const handleTestBearer = async () => {
    if (!configured || unreadable || busy) return
    setTestingBearer(true)
    try {
      const result = await testXBearer('X')
      showToast(result.success ? 'success' : 'error', result.message)
    } catch (err) {
      showToast('error', formatApiError(err, '测试失败'))
    } finally {
      setTestingBearer(false)
    }
  }

  return (
    <div className="space-y-4">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-border pb-3.5">
          <div>
            <h3 className="section-title">X API Bearer Token</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              用于调用 X API v2 查询用户与拉取推文。请在 X Developer Portal 创建 App 并复制 Bearer Token。
            </p>
          </div>
          <span className={unreadable ? 'badge-warning' : configured ? 'badge-success' : 'badge-neutral'}>
            <span
              aria-hidden="true"
              className={`size-1.5 rounded-full ${configured && !unreadable ? 'bg-[var(--status-success-fg)]' : 'bg-icon-muted'}`}
            />
            {unreadable ? '无法解密' : configured ? '已配置' : '未配置'}
          </span>
        </div>

        <div className="rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs">
          <span className="text-muted-foreground">当前状态：</span>
          {unreadable ? (
            <span className="text-[var(--status-warning-fg)]">已保存但无法解密，请检查加密密钥或重新填写。</span>
          ) : configured ? (
            <span className="font-medium text-[var(--status-success-fg)]">
              已配置
              {settings?.x_api_bearer?.preview
                ? `（${settings.x_api_bearer.preview}）`
                : ''}
            </span>
          ) : (
            <span className="text-muted-foreground">未配置</span>
          )}
        </div>

        <div className="space-y-1.5">
          <label className="label mb-0" htmlFor="x-bearer">
            Bearer Token
          </label>
          <PasswordInput
            id="x-bearer"
            autoComplete="new-password"
            autoCapitalize="none"
            spellCheck={false}
            className="font-mono text-xs"
            secretLabel="Token"
            placeholder="AAAA..."
            value={bearerText}
            disabled={busy}
            onChange={(event) => setBearerText(event.target.value)}
          />
          <p className="text-xs leading-5 text-muted-foreground">
            测试只使用已保存的 Token。要验证新输入的 Token，请先保存。
          </p>
        </div>

        <SaveActions dirty={dirty} busy={busy} error={saveError} onDiscard={discard}>
          <button
            type="button"
            className="btn-primary"
            disabled={busy || !dirty}
            onClick={() => void handleSaveBearer()}
          >
            {savingBearer ? '保存中…' : '保存 Token'}
          </button>
          <button
            type="button"
            className="btn-secondary"
            disabled={busy || !configured || unreadable}
            onClick={() => void handleTestBearer()}
          >
            {testingBearer ? '测试中…' : '测试已保存的 Token'}
          </button>
          {configured && (
            <button
              type="button"
              className="btn-secondary text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
              disabled={busy}
              onClick={() => setShowClearConfirm(true)}
            >
              {clearingBearer ? '清除中…' : '清除 Token'}
            </button>
          )}
        </SaveActions>
      </div>

      <ProxySettingCard
        field="x_proxy_id"
        title="出站代理"
        description="推文订阅、X 链接解析以及在后台添加博主时查询 X 用户，都通过这里选择的代理访问 X API 和推文媒体。国内服务器通常需要选择代理。"
      />

      <ConfirmDialog
        open={showClearConfirm}
        title="清除 Bearer Token"
        message="确定清除 X API Bearer Token？清除后将无法拉取推文，直至重新配置。"
        confirmLabel="清除"
        loading={clearingBearer}
        onConfirm={() => void handleClearBearer()}
        onCancel={() => {
          if (!clearingBearer) setShowClearConfirm(false)
        }}
      />
    </div>
  )
}
