import { useCallback, useState } from 'react'
import { getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings, PushSettingsUpdate } from '../../api/types'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { ToggleSwitch } from '../../components/ToggleSwitch'
import { useToast } from '../../contexts/ToastContext'
import { useMountAsync } from '../../hooks/useMountAsync'
import { formatApiError } from '../../utils/apiError'
import { validatePushSettingsInput } from './pushHelpers'

export function PushSettingsPage() {
  const { showToast } = useToast()

  const [initial, setInitial] = useState<PushSettings | null>(null)
  const [intervalRaw, setIntervalRaw] = useState('15')
  const [autoRateLimit, setAutoRateLimit] = useState(false)
  const [timeoutRaw, setTimeoutRaw] = useState('0')
  const [error, setError] = useState('')
  const [validationError, setValidationError] = useState('')
  const [saving, setSaving] = useState(false)

  const load = useCallback(async () => {
    try {
      const res = await getPushSettings()
      setInitial(res)
      setIntervalRaw(String(res.push_target_interval_seconds))
      setAutoRateLimit(res.push_auto_rate_limit_enabled)
      setTimeoutRaw(String(res.dynamic_online_push_timeout_minutes))
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载推送设置失败'))
    }
  }, [])

  useMountAsync(load)

  const formDisabled = !initial

  const handleSave = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!initial || saving) return
    const invalid = validatePushSettingsInput(intervalRaw, timeoutRaw)
    if (invalid) {
      setValidationError(invalid)
      return
    }
    setValidationError('')
    const interval = Number(intervalRaw.trim())
    const timeout = Number(timeoutRaw.trim())
    const changes: PushSettingsUpdate = {}
    if (interval !== initial.push_target_interval_seconds) {
      changes.push_target_interval_seconds = interval
    }
    if (autoRateLimit !== initial.push_auto_rate_limit_enabled) {
      changes.push_auto_rate_limit_enabled = autoRateLimit
    }
    if (timeout !== initial.dynamic_online_push_timeout_minutes) {
      changes.dynamic_online_push_timeout_minutes = timeout
    }
    if (!Object.keys(changes).length) {
      showToast('info', '推送设置没有变化')
      return
    }
    setSaving(true)
    try {
      const updated = await updatePushSettings(changes)
      setInitial(updated)
      setIntervalRaw(value => value === intervalRaw ? String(updated.push_target_interval_seconds) : value)
      setAutoRateLimit(value => value === autoRateLimit ? updated.push_auto_rate_limit_enabled : value)
      setTimeoutRaw(value => value === timeoutRaw ? String(updated.dynamic_online_push_timeout_minutes) : value)
      setError('')
      showToast('success', '推送设置已保存并热生效（不会自动放行待发送消息）')
    } catch (err) {
      showToast('error', formatApiError(err, '保存推送设置失败'))
    } finally {
      setSaving(false)
    }
  }

  if (!initial && !error) return <PageLoading />

  return (
    <div className="space-y-6">
      <div>
        <h2 className="text-2xl font-bold text-foreground">推送设置</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          统一控制跨插件发送限速与在线推送时限。修改设置保存后立即生效，不会绕过人工决策放行历史待发送消息。
        </p>
      </div>

      {error && <LoadErrorBanner message={error} onRetry={() => void load()} />}

      <form noValidate onSubmit={(e) => void handleSave(e)} className="card max-w-2xl space-y-6">
        <div className="space-y-2">
          <label htmlFor="push-interval-seconds" className="label">
            同一接收目标发送间隔（秒）
          </label>
          <input
            id="push-interval-seconds"
            type="number"
            min={1}
            max={3600}
            step={1}
            className="input max-w-xs"
            value={intervalRaw}
            disabled={formDisabled || saving}
            onChange={(e) => setIntervalRaw(e.target.value)}
          />
          <p className="text-xs leading-5 text-muted-foreground">
            同一通道内，每个群或好友在 B 站动态、直播和 X 推文之间共用发送间隔（默认 15 秒，范围 1–3600 秒）。人工补发始终限速，每段消息和重试都从上一次消息请求完成后计时，重启后继续等待剩余时间。命令回复不使用人工补发间隔。官方 QQ 同一会话仍有 3 秒协议保护。
          </p>
        </div>

        <div className="flex items-start justify-between gap-4 border-t border-border pt-5">
          <div className="space-y-1">
            <span id="push-auto-rate-limit-label" className="block text-sm font-medium text-foreground">
              自动推送启用同一目标限速
            </span>
            <p className="text-xs leading-5 text-muted-foreground">
              开启后，日常自动推送也按上方间隔顺序发送到同一目标；关闭时，日常自动推送不额外等待，但在与人工补发交错发送时仍会遵守补发间隔。
            </p>
          </div>
          <ToggleSwitch
            checked={autoRateLimit}
            onChange={setAutoRateLimit}
            disabled={formDisabled || saving}
            ariaLabelledBy="push-auto-rate-limit-label"
          />
        </div>

        <div className="space-y-2 border-t border-border pt-5">
          <label htmlFor="dynamic-online-timeout" className="label">
            B 站动态在线自动推送时限（分钟）
          </label>
          <input
            id="dynamic-online-timeout"
            type="number"
            min={0}
            max={10080}
            step={1}
            className="input max-w-xs"
            value={timeoutRaw}
            disabled={formDisabled || saving}
            onChange={(e) => setTimeoutRaw(e.target.value)}
          />
          <p className="text-xs leading-5 text-muted-foreground">
            仅作用于机器人持续在线时的延迟投递（按动态原始发布时间计算），超时未送达的部分转入「待发送」。
            <strong className="text-foreground"> 设为 0 表示仅关闭在线推送时限，不会影响离线积压规则；机器草或通道离线期间积压的历史消息无论该项设为 0 还是 240 分钟，始终进入待发送队列等待人工决定。</strong>
          </p>
        </div>

        {validationError && (
          <p role="alert" className="text-sm text-red-600 dark:text-red-400">
            {validationError}
          </p>
        )}

        <div className="flex justify-end border-t border-border pt-4">
          <button type="submit" className="btn-primary" disabled={formDisabled || saving}>
            {saving ? '保存中…' : '保存设置'}
          </button>
        </div>
      </form>
    </div>
  )
}
