import { useCallback, useState } from 'react'
import { getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings } from '../../api/types'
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
  const [unverified, setUnverified] = useState<(keyof PushSettings)[]>([])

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
    const values: PushSettings = {
      push_target_interval_seconds: Number(intervalRaw.trim()),
      push_auto_rate_limit_enabled: autoRateLimit,
      dynamic_online_push_timeout_minutes: Number(timeoutRaw.trim()),
    }
    // 写入可能已生效。即使改回原值，也要将上次提交的字段与服务器重新比较。
    const edited = (Object.keys(values) as (keyof PushSettings)[])
      .filter(key => unverified.includes(key) || values[key] !== initial[key])
    if (!edited.length) {
      showToast('info', '推送设置没有变化')
      return
    }
    const adopt = (updated: PushSettings, pending: (keyof PushSettings)[]) => {
      setUnverified(pending)
      setInitial(updated)
      if (!pending.includes('push_target_interval_seconds')) {
        setIntervalRaw(value => value === intervalRaw ? String(updated.push_target_interval_seconds) : value)
      }
      if (!pending.includes('push_auto_rate_limit_enabled')) {
        setAutoRateLimit(value => value === autoRateLimit ? updated.push_auto_rate_limit_enabled : value)
      }
      if (!pending.includes('dynamic_online_push_timeout_minutes')) {
        setTimeoutRaw(value => value === timeoutRaw ? String(updated.dynamic_online_push_timeout_minutes) : value)
      }
    }

    setSaving(true)
    let baseline = initial
    let pending: (keyof PushSettings)[] = []
    try {
      if (unverified.length) baseline = await getPushSettings()
      pending = edited.filter(key => values[key] !== baseline[key])
      const changes = Object.fromEntries(pending.map(key => [key, values[key]]))
      const updated = pending.length ? await updatePushSettings(changes) : baseline
      adopt(updated, [])
      if (pending.length) showToast('success', '推送设置已保存并热生效（不会自动放行待发送消息）')
      else showToast('info', '已核实，推送设置与服务器一致')
    } catch (err) {
      if (pending.length) adopt(baseline, pending)
      showToast('error', formatApiError(err, pending.length ? '保存推送设置失败' : '核实推送设置失败'))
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
            普通动态和新投稿按原始发布时间计算，达到时限时未发送的部分转入「待发送」。放宽或关闭时限不会延长已批准计划的截止时间。
            <strong className="text-foreground"> 设为 0 表示仅关闭在线推送时限，不会影响离线积压规则；机器草或通道离线期间积压的历史消息无论该项设为 0 还是 240 分钟，始终进入待发送队列等待人工决定。</strong>
          </p>
        </div>

        {validationError && (
          <p role="alert" className="text-sm text-red-600 dark:text-red-400">
            {validationError}
          </p>
        )}

        {unverified.length > 0 && (
          <p role="alert" className="text-sm text-amber-700 dark:text-amber-300">
            上次保存结果尚未核实。已保留你的输入，再次保存时会先读取服务器设置，仅提交仍有差异的修改。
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
