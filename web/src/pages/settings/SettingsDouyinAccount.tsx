import { PasswordInput } from '../../components/PasswordInput'
import { SaveActions } from '../../components/SaveActions'
import { useState } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { DouyinQrLogin } from '../../components/DouyinQrLogin'
import { clearDouyinCookie, logoutDouyin, saveDouyinCookie } from '../../api/client'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { useSettingsForm } from './SettingsContext'

export function SettingsDouyinAccountPage() {
  const { showToast } = useToast()
  const { settings, formDisabled, load } = useSettingsForm()
  const [cookieText, setCookieText] = useState('')
  const [saving, setSaving] = useState(false)
  const [clearing, setClearing] = useState(false)
  const [showLogoutConfirm, setShowLogoutConfirm] = useState(false)

  const [saveError, setSaveError] = useState('')
  const dirty = cookieText.trim() !== ''
  const discard = () => {
    setCookieText('')
    setSaveError('')
  }

  const configured = Boolean(settings?.douyin_cookie?.configured)
  const unreadable = settings?.douyin_cookie?.unreadable

  const handleSave = async () => {
    const value = cookieText.trim()
    if (!value) {
      showToast('error', '请粘贴 Cookie 字符串')
      return
    }
    setSaveError('')
    setSaving(true)
    try {
      const result = await saveDouyinCookie(value)
      setCookieText('')
      showToast('success', result.message || '抖音 Cookie 已保存')
      await load()
    } catch (err) {
      setSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSaving(false)
    }
  }

  const handleClear = async () => {
    setClearing(true)
    try {
      await logoutDouyin().catch(async () => {
        await clearDouyinCookie()
      })
      showToast('success', '已退出抖音登录')
      setShowLogoutConfirm(false)
      await load()
    } catch (err) {
      showToast('error', formatApiError(err, '退出失败'))
    } finally {
      setClearing(false)
    }
  }

  return (
    <div className="space-y-4">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-border pb-3.5">
          <div>
            <h3 className="section-title">抖音账号</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              用于解析抖音分享链接并下载视频。未配置时仍会尝试游客态解析；建议扫码登录或粘贴完整 Cookie（需含 UIFID）以提高成功率。详情接口缺 UIFID 会被拦截。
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

        <div className="flex flex-wrap items-center justify-between gap-3 rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs">
          <div>
            <span className="text-muted-foreground">当前状态：</span>
            {unreadable ? (
              <span className="text-[var(--status-warning-fg)]">已保存但无法解密，请检查加密密钥或重新填写。</span>
            ) : configured ? (
              <span className="font-medium text-[var(--status-success-fg)]">
                已配置
                {settings?.douyin_cookie?.preview
                  ? `（${settings.douyin_cookie.preview}）`
                  : ''}
              </span>
            ) : (
              <span className="text-muted-foreground">未配置（当前回退游客态）</span>
            )}
          </div>
          {configured && (
            <button
              type="button"
              className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
              disabled={formDisabled || clearing}
              onClick={() => setShowLogoutConfirm(true)}
            >
              {clearing ? '退出中…' : '退出抖音登录'}
            </button>
          )}
        </div>
      </div>

      {!formDisabled && (
        <DouyinQrLogin
          onSuccess={() => {
            showToast('success', '抖音扫码登录成功')
            void load()
          }}
          onError={(msg) => showToast('error', msg)}
        />
      )}

      <div className="card space-y-4">
        <div className="border-b border-border pb-3">
          <h3 className="section-title">手动粘贴 Cookie</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            扫码失败时可从浏览器开发者工具复制 Cookie 字符串作为兜底，保存后不回显明文。
          </p>
        </div>
        <div className="space-y-1.5">
          <label className="label mb-0" htmlFor="douyin-cookie">
            Cookie
          </label>
          <PasswordInput
            id="douyin-cookie"
            autoComplete="new-password"
            autoCapitalize="none"
            spellCheck={false}
            className="font-mono text-xs"
            secretLabel="Cookie"
            placeholder="ttwid=...; odin_tt=...; passport_csrf_token=...; sessionid=..."
            value={cookieText}
            disabled={formDisabled || saving || clearing}
            onChange={(event) => setCookieText(event.target.value)}
          />
          <p className="text-xs text-muted-foreground">
            建议字段：ttwid、odin_tt、passport_csrf_token、sessionid；可选 sid_guard。msToken 可缺，将自动生成。
          </p>
        </div>
        <SaveActions dirty={dirty} busy={formDisabled || saving || clearing} error={saveError} onDiscard={discard}>
          <button
            type="button"
            className="btn-primary"
            disabled={formDisabled || saving || clearing || !dirty}
            onClick={() => void handleSave()}
          >
            {saving ? '保存中…' : '保存 Cookie'}
          </button>
        </SaveActions>
      </div>

      <ConfirmDialog
        open={showLogoutConfirm}
        title="退出抖音登录"
        message="确定退出抖音登录？登录状态将被清除，链接解析将回退到游客态。"
        confirmLabel="退出登录"
        loading={clearing}
        onConfirm={() => void handleClear()}
        onCancel={() => {
          if (!clearing) setShowLogoutConfirm(false)
        }}
      />
    </div>
  )
}
