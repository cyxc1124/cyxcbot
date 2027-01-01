import { SaveActions } from '../../components/SaveActions'
import { useCallback, useId, useMemo, useState, type FormEvent } from 'react'
import { changedFields } from '../../utils/formChanges'
import type { Settings, SettingsUpdate } from '../../api/types'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { ChoiceCardGroup } from '../../components/ChoiceCardGroup'
import { Icon } from '../../components/Icon'
import { MonitorPollScheduleCard } from '../../components/MonitorPollScheduleCard'
import { ToggleSwitch } from '../../components/ToggleSwitch'
import { ValidatedForm, ValidatedInput } from '../../components/ValidatedForm'
import { useMountAsync } from '../../hooks/useMountAsync'
import {
  getDynamicMonitorStatus,
  getLiveMonitorStatus,
  getXMonitorStatus,
} from '../../api/client'
import {
  computeDynamicPollSchedule,
  computeLivePollSchedule,
} from '../../utils/monitorPollSchedule'
import { useSettingsForm } from './SettingsContext'

function SettingToggleRow({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: string
  checked: boolean
  disabled: boolean
  onChange: (checked: boolean) => void
}) {
  const id = useId()
  return (
    <div className="flex items-center justify-between gap-4 py-3 first:pt-0 last:pb-0 sm:grid sm:grid-cols-[10rem_minmax(0,1fr)] sm:items-center sm:gap-5">
      <span id={id} className="text-sm font-medium text-foreground">{label}</span>
      <div>
        <ToggleSwitch checked={checked} disabled={disabled} onChange={onChange} ariaLabelledBy={id} />
      </div>
    </div>
  )
}

// 两个平台共用设置上下文，但编辑中的参数只属于当前页面。
function useMonitorDraft<T extends SettingsUpdate>(select: (settings: Settings) => T) {
  const { settings: saved, formDisabled, saving, savePartial, saveError, setSaveError } = useSettingsForm()
  const [draft, setDraft] = useState<Partial<T>>({})
  const original = saved && select(saved)
  const settings = original && { ...original, ...draft }
  const patch = original && changedFields(draft, original)
  const dirty = !!patch && Object.keys(patch).length > 0
  const update = (patch: Partial<T>) => setDraft((current) => ({ ...current, ...patch }))
  const discard = () => {
    setDraft({})
    setSaveError('')
  }
  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault()
    if (patch && dirty && !saving && !formDisabled && await savePartial(patch)) setDraft({})
  }
  return { settings, update, dirty, formDisabled, saving, handleSubmit, saveError, discard }
}

export function SettingsBilibiliMonitorPage() {
  const { settings, update, dirty, formDisabled, saving, handleSubmit, saveError, discard } = useMonitorDraft((s) => ({
    dynamic_monitor_interval: s.dynamic_monitor_interval,
    dynamic_monitor_use_stagger: s.dynamic_monitor_use_stagger,
    dynamic_enable_screenshot: s.dynamic_enable_screenshot,
    dynamic_image_mode: s.dynamic_image_mode ?? 'screenshot',
    dynamic_card_color_source: s.dynamic_card_color_source ?? 'avatar',
    live_monitor_interval: s.live_monitor_interval,
    live_monitor_use_websocket: s.live_monitor_use_websocket,
    live_monitor_include_info: s.live_monitor_include_info,
  }))
  const [dynamicTargetCount, setDynamicTargetCount] = useState(0)
  const [liveTargetCount, setLiveTargetCount] = useState(0)

  const loadTargetCounts = useCallback(async () => {
    const [dynamicStatus, liveStatus] = await Promise.all([
      getDynamicMonitorStatus(),
      getLiveMonitorStatus(),
    ])
    setDynamicTargetCount(dynamicStatus.target_count)
    setLiveTargetCount(liveStatus.target_count)
  }, [])

  useMountAsync(loadTargetCounts)

  const dynamicSchedule = useMemo(() => {
    const interval = settings?.dynamic_monitor_interval
    if (!interval || interval < 10) return null
    return computeDynamicPollSchedule(
      dynamicTargetCount,
      interval,
      settings?.dynamic_monitor_use_stagger ?? true,
    )
  }, [
    dynamicTargetCount,
    settings?.dynamic_monitor_interval,
    settings?.dynamic_monitor_use_stagger,
  ])

  const liveSchedule = useMemo(() => {
    const interval = settings?.live_monitor_interval
    if (!interval || interval < 30) return null
    return computeLivePollSchedule(
      liveTargetCount,
      interval,
      settings?.live_monitor_use_websocket ?? true,
    )
  }, [
    liveTargetCount,
    settings?.live_monitor_interval,
    settings?.live_monitor_use_websocket,
  ])

  return (
    <ValidatedForm id="monitor-settings" onSubmit={handleSubmit} className="space-y-5">
      <UnsavedChanges when={dirty} />
      <section className="card space-y-5" aria-labelledby="dynamic-heading">
        <div className="flex items-start gap-2.5 border-b border-border pb-3.5">
          <Icon name="rss" className="mt-0.5 size-4 shrink-0 text-[var(--chart-orange)]" />
          <div>
            <h3 id="dynamic-heading" className="section-title">动态监控</h3>
            <p className="mt-0.5 text-xs text-muted-foreground">监控 B 站用户动态，自动获取并推送新内容。</p>
          </div>
        </div>

        <div className="setting-row">
          <label className="label pt-2" htmlFor="dynamic_interval">检查间隔（秒）</label>
          <div>
            <ValidatedInput
              id="dynamic_interval"
              type="number"
              min={10}
              max={3600}
              className="setting-input tabular-nums"
              value={settings?.dynamic_monitor_interval ?? ''}
              disabled={formDisabled || saving}
              onChange={(e) => update({ dynamic_monitor_interval: Number(e.target.value) })}
            />
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              {settings?.dynamic_monitor_use_stagger ?? true
                ? '期望每个 UP 主约每 N 秒检查一次，分散检查的单次间隔不低于 3 秒。'
                : '每 N 秒检查全部 UP 主（最多同时检查 3 个）；订阅较多时可能短时集中请求 API。'}
            </p>
          </div>
        </div>

        <div className="divide-y divide-border border-t border-border pt-2">
          <SettingToggleRow
            label="启用分散检查（推荐）"
            checked={settings?.dynamic_monitor_use_stagger ?? true}
            disabled={formDisabled || saving}
            onChange={(checked) => update({ dynamic_monitor_use_stagger: checked })}
          />
          <SettingToggleRow
            label="启用动态图片"
            checked={settings?.dynamic_enable_screenshot ?? false}
            disabled={formDisabled || saving}
            onChange={(checked) => update({ dynamic_enable_screenshot: checked })}
          />
        </div>

        {settings?.dynamic_enable_screenshot ? (
          <div className="border-t border-border pt-4">
            <ChoiceCardGroup
              label="动态图片模式"
              value={settings?.dynamic_image_mode ?? 'screenshot'}
              disabled={formDisabled || saving}
              onChange={(value) => update({ dynamic_image_mode: value })}
              options={[
                { value: 'screenshot', label: '网页截图', description: '保留动态网页原貌，通过浏览器截图。', icon: <Icon name="desktop" className="size-4" /> },
                { value: 'card', label: '莫奈卡片', description: '直接绘制动态内容，无需访问网页。', icon: <Icon name="paint" className="size-4" /> },
              ]}
            />
          </div>
        ) : null}

        {settings?.dynamic_enable_screenshot && (settings.dynamic_image_mode ?? 'screenshot') === 'card' ? (
          <div>
            <ChoiceCardGroup
              label="卡片取色来源"
              value={settings?.dynamic_card_color_source ?? 'avatar'}
              disabled={formDisabled || saving}
              onChange={(value) => update({ dynamic_card_color_source: value })}
              options={[
                { value: 'avatar', label: '作者头像', description: '始终使用作者头像生成配色。', icon: <Icon name="user" className="size-4" /> },
                { value: 'image', label: '动态配图', description: '优先第一张配图，无配图时使用头像。', icon: <Icon name="photo" className="size-4" /> },
              ]}
            />
            <p className="mt-2 text-xs text-muted-foreground">所选取色素材不可用时使用默认紫色；图片生成失败时发送文字与原图。</p>
          </div>
        ) : null}

        {dynamicSchedule && <MonitorPollScheduleCard compact title="API 请求频率预估（动态）" schedule={dynamicSchedule} />}
      </section>

      <section className="card space-y-5" aria-labelledby="live-heading">
        <div className="flex items-start gap-2.5 border-b border-border pb-3.5">
          <Icon name="signal" className="mt-0.5 size-4 shrink-0 text-[var(--chart-blue)]" />
          <div>
            <h3 id="live-heading" className="section-title">直播监控</h3>
            <p className="mt-0.5 text-xs text-muted-foreground">监控 B 站直播开播状态，并推送实时通知。</p>
          </div>
        </div>

        <div className="setting-row">
          <label className="label pt-2" htmlFor="live_interval">检查间隔（秒）</label>
          <div>
            <ValidatedInput
              id="live_interval"
              type="number"
              min={30}
              max={3600}
              className="setting-input tabular-nums"
              value={settings?.live_monitor_interval ?? ''}
              disabled={formDisabled || saving}
              onChange={(e) => update({ live_monitor_interval: Number(e.target.value) })}
            />
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              启用 WebSocket 时此间隔影响 API 备用轮询；未启用时为批量轮询周期。
            </p>
          </div>
        </div>

        <div className="divide-y divide-border border-t border-border pt-2">
          <SettingToggleRow
            label="WebSocket 实时监控"
            checked={settings?.live_monitor_use_websocket ?? false}
            disabled={formDisabled || saving}
            onChange={(checked) => update({ live_monitor_use_websocket: checked })}
          />
          <SettingToggleRow
            label="通知包含房间信息"
            checked={settings?.live_monitor_include_info ?? false}
            disabled={formDisabled || saving}
            onChange={(checked) => update({ live_monitor_include_info: checked })}
          />
        </div>

        {liveSchedule && <MonitorPollScheduleCard compact title="API 请求频率预估（直播）" schedule={liveSchedule} />}
      </section>

      <SaveActions sticky dirty={dirty} busy={saving || formDisabled} error={saveError} onDiscard={discard}>
        <button type="submit" className="settings-save" disabled={saving || formDisabled || !dirty}>
          {saving ? '保存中…' : '保存设置'}
        </button>
      </SaveActions>
    </ValidatedForm>
  )
}

export function SettingsXMonitorPage() {
  const { settings, update, dirty, formDisabled, saving, handleSubmit, saveError, discard } = useMonitorDraft((s) => ({
    x_monitor_interval: s.x_monitor_interval,
    x_monitor_use_stagger: s.x_monitor_use_stagger,
  }))
  const [xTargetCount, setXTargetCount] = useState(0)

  const loadTargetCounts = useCallback(async () => {
    const xStatus = await getXMonitorStatus()
    setXTargetCount(xStatus.target_count)
  }, [])

  useMountAsync(loadTargetCounts)

  const xSchedule = useMemo(() => {
    const interval = settings?.x_monitor_interval
    if (!interval || interval < 10) return null
    return computeDynamicPollSchedule(
      xTargetCount,
      interval,
      settings?.x_monitor_use_stagger ?? true,
    )
  }, [xTargetCount, settings?.x_monitor_interval, settings?.x_monitor_use_stagger])

  return (
    <ValidatedForm id="monitor-settings" onSubmit={handleSubmit} className="space-y-5">
      <UnsavedChanges when={dirty} />
      <div className="card space-y-5">
        <div className="flex items-start gap-2.5 border-b border-border pb-3.5">
          <Icon name="at-symbol" className="mt-0.5 size-4 shrink-0 text-foreground" />
          <div>
            <h3 className="section-title">X 监控</h3>
            <p className="mt-0.5 text-xs text-muted-foreground">设置推文检查间隔与分散检查策略。</p>
          </div>
        </div>

        <div className="setting-row">
          <label className="label pt-2" htmlFor="x_interval">检查间隔（秒）</label>
          <div>
            <ValidatedInput
              id="x_interval"
              type="number"
              min={10}
              max={3600}
              className="setting-input tabular-nums"
              value={settings?.x_monitor_interval ?? ''}
              disabled={formDisabled || saving}
              onChange={(e) => update({ x_monitor_interval: Number(e.target.value) })}
            />
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              {settings?.x_monitor_use_stagger ?? true
                ? '期望每个博主约每 N 秒检查一次；目标较多时会自动分散请求，且单次间隔不低于 3 秒。'
                : '每 N 秒检查全部博主（最多同时检查 3 个）；订阅较多时可能短时集中请求 API。'}
            </p>
          </div>
        </div>

        {xSchedule ? (
          <MonitorPollScheduleCard title="API 请求频率预估（X）" schedule={xSchedule} />
        ) : null}

        <div className="divide-y divide-border border-t border-border pt-2">
          <SettingToggleRow
            label="启用分散检查（推荐）"
            checked={settings?.x_monitor_use_stagger ?? true}
            disabled={formDisabled || saving}
            onChange={(checked) => update({ x_monitor_use_stagger: checked })}
          />
        </div>
      </div>

      <SaveActions sticky dirty={dirty} busy={saving || formDisabled} error={saveError} onDiscard={discard}>
        <button type="submit" className="settings-save" disabled={saving || formDisabled || !dirty}>
          {saving ? '保存中…' : '保存设置'}
        </button>
      </SaveActions>
    </ValidatedForm>
  )
}
