import { SaveActions } from '../../components/SaveActions'
import { useState } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { patchSettings } from '../../api/client'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { ChoiceCardGroup } from '../../components/ChoiceCardGroup'
import { Icon } from '../../components/Icon'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { useSettingsForm } from './SettingsContext'

export function SettingsOfficialQQPage() {
  const { showToast } = useToast()
  const { settings, setSettings, formDisabled } = useSettingsForm()
  const [appId, setAppId] = useState('')
  const [secret, setSecret] = useState('')
  const [saving, setSaving] = useState(false)
  const [clearing, setClearing] = useState(false)
  const [showClearConfirm, setShowClearConfirm] = useState(false)
  const [websocketDraft, setWebsocketDraft] = useState<boolean | null>(null)

  const configured = Boolean(settings?.official_qq?.secret.configured)
  const unreadable = settings?.official_qq?.secret.unreadable
  const currentAppId = settings?.official_qq?.app_id ?? ''
  const useWebsocket = websocketDraft ?? settings?.official_qq?.use_websocket ?? false

  const [saveError, setSaveError] = useState('')
  const dirty = (appId.trim() !== '' && appId.trim() !== currentAppId) ||
    secret.trim() !== '' || useWebsocket !== (settings?.official_qq?.use_websocket ?? false)
  const discard = () => {
    setAppId('')
    setSecret('')
    setWebsocketDraft(null)
    setSaveError('')
  }

  const handleSave = async () => {
    const nextAppId = appId.trim() || currentAppId
    if (!nextAppId) {
      setSaveError('请填写 AppID')
      return
    }
    if (!configured && !secret.trim()) {
      setSaveError('请填写 AppSecret')
      return
    }
    setSaveError('')
    setSaving(true)
    try {
      const payload: Parameters<typeof patchSettings>[0] = {
        ...(settings?.official_qq?.is_sandbox && { official_qq_is_sandbox: false }),
        ...((nextAppId !== currentAppId || secret.trim()) && { official_qq_app_id: nextAppId }),
        ...(useWebsocket !== (settings?.official_qq?.use_websocket ?? false) &&
          { official_qq_use_websocket: useWebsocket }),
      }
      if (secret.trim()) {
        payload.official_qq_app_secret = secret.trim()
      }
      const updated = await patchSettings(payload)
      setSettings(updated)
      setAppId('')
      setSecret('')
      setWebsocketDraft(null)
      if (updated.official_qq?.secret.unreadable) {
        showToast('error', '设置已保存，但 AppSecret 无法解密，请重新填写。')
      } else {
        showToast('success', updated.official_qq?.use_websocket ? '设置已保存，将尝试旧版 WebSocket 连接' : '设置已保存，等待官方 Webhook 回调')
      }
    } catch (err) {
      setSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSaving(false)
    }
  }

  const handleClear = async () => {
    setClearing(true)
    try {
      const updated = await patchSettings({
        official_qq_app_id: '',
        official_qq_app_secret: '',
      })
      setSettings(updated)
      setAppId('')
      setSecret('')
      setShowClearConfirm(false)
      showToast('success', '已清除官方 Bot 凭证并断开连接')
    } catch (err) {
      showToast('error', formatApiError(err, '清除失败'))
    } finally {
      setClearing(false)
    }
  }

  return (
    <div className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border pb-3.5">
          <div>
            <h3 className="section-title">官方 QQ 机器人</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              在{' '}
              <a
                href="https://q.qq.com"
                target="_blank"
                rel="noreferrer"
                className="link-inline"
              >
                QQ 开放平台
              </a>{' '}
              创建机器人后填写 AppID 与 AppSecret。凭证加密存库，保存后立即生效，无需重启。与 OneBot 可同时在线：官方 Bot 支持群聊和私聊的命令、链接解析回复。动态、直播和 X 可配置官方目标，主动发送能力以平台策略和回执为准。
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

        <div className="space-y-1.5 rounded-[10px] border border-border bg-surface-subtle px-3.5 py-3 text-xs leading-5 text-muted-foreground">
          <p>
            推荐使用 Webhook：将公网 HTTPS 地址的{' '}
            <code className="rounded bg-muted px-1 py-0.5 font-mono text-foreground">/qq/webhook</code>{' '}
            转发到机器人监听端口（默认 8080），在开放平台完成回调验证、事件订阅和出口 IP 白名单配置。Web Admin 端口 8081 不接收回调。
          </p>
          <p>保存凭证不代表已连接；首次有效事件到达后，可在顶栏或仪表盘查看连接状态。</p>
          <p>官方 QQ 已统一 API，无需切换沙箱环境；测试成员和测试群请在开放平台配置。</p>
          <p>被动回复仍受平台限制：同一条用户消息在群聊最多回复 5 次、私聊最多 4 次，较多图片或视频可能无法一次全部返回。</p>
        </div>

        <div className="rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs">
          <span className="text-muted-foreground">配置状态：</span>
          {unreadable ? (
            <span className="text-[var(--status-warning-fg)]">已保存但无法解密，请检查加密密钥或重新填写。</span>
          ) : configured ? (
            <span className="font-medium text-[var(--status-success-fg)]">
              已配置
              {currentAppId ? `（AppID ${currentAppId}）` : ''}
            </span>
          ) : (
            <span className="text-muted-foreground">未配置</span>
          )}
        </div>

        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <label className="label" htmlFor="official-qq-app-id">
              AppID
            </label>
            <input
              id="official-qq-app-id"
              className="input w-full font-mono text-sm"
              placeholder={currentAppId || '开放平台 AppID'}
              value={appId}
              disabled={formDisabled || saving || clearing}
              onChange={(e) => setAppId(e.target.value)}
              autoComplete="off"
            />
          </div>

          <div>
            <label className="label" htmlFor="official-qq-secret">
              AppSecret
            </label>
            <input
              id="official-qq-secret"
              type="password"
              className="input w-full font-mono text-sm"
              placeholder={unreadable ? '无法解密，留空保留原值' : configured ? '已配置，留空则不修改' : '开放平台 AppSecret'}
              value={secret}
              disabled={formDisabled || saving || clearing}
              onChange={(e) => setSecret(e.target.value)}
              autoComplete="new-password"
            />
          </div>
        </div>

        <ChoiceCardGroup
          label="事件接入方式"
          value={useWebsocket ? 'websocket' : 'webhook'}
          disabled={formDisabled || saving || clearing}
          onChange={(value) => setWebsocketDraft(value === 'websocket')}
          options={[
            { value: 'webhook', label: 'Webhook（推荐）', description: '通过公网 HTTPS 接收事件回调。', icon: <Icon name="cloud" className="size-4" /> },
            { value: 'websocket', label: '旧版 WebSocket', description: '官方已停止维护，仅保留仍可使用旧链路的应用。', icon: <Icon name="desktop" className="size-4" /> },
          ]}
        />

        <SaveActions sticky dirty={dirty} busy={saving || clearing} error={saveError} onDiscard={discard}>
          <button
            type="button"
            className="btn-primary"
            disabled={formDisabled || saving || clearing || !dirty}
            onClick={() => void handleSave()}
          >
            {saving ? '保存中…' : '保存设置'}
          </button>
          {configured && (
            <button
              type="button"
              className="btn-danger"
              disabled={formDisabled || saving || clearing}
              onClick={() => setShowClearConfirm(true)}
            >
              {clearing ? '清除中…' : '清除凭证'}
            </button>
          )}
        </SaveActions>
      </div>

      <section className="card space-y-2">
        <h3 className="section-title">OneBot 连接说明</h3>
        <p className="text-xs leading-5 text-muted-foreground">
          OneBot 由协议端反向连接机器草监听端口（HOST / PORT，默认 8080）。连接参数仍在部署和协议端配置中管理，可在顶栏查看当前连接状态。
        </p>
      </section>

      <ConfirmDialog
        open={showClearConfirm}
        title="清除官方 Bot 凭证"
        message="确定清除 AppID / AppSecret？清除后官方 Bot 将断开，直至重新配置。"
        confirmLabel="清除"
        loading={clearing}
        onConfirm={() => void handleClear()}
        onCancel={() => {
          if (!clearing) setShowClearConfirm(false)
        }}
      />
    </div>
  )
}
