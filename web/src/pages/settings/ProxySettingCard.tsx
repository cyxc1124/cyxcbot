import { ProxyPicker } from '../../components/ProxyPicker'
import { proxyAddress } from './proxyForm'
import { useSettingsForm } from './SettingsContext'

type ProxyField = 'x_proxy_id' | 'ai_image_openai_proxy_id'

/**
 * 某个功能选用哪个代理。默认选择后立即保存；传入 value/onChange 时随所在表单一起保存，
 * 避免立即保存刷新设置时冲掉同页其他未保存的修改。
 */
export function ProxySettingCard({ field, title, description, value, onChange }: {
  field: ProxyField
  title: string
  description: string
  value?: string
  onChange?: (proxyId: string) => void
}) {
  const { settings, formDisabled, saving, savePartial, saveError, retryXMonitor } = useSettingsForm()
  const proxies = settings?.proxies ?? []
  const saved = settings?.[field] ?? ''
  const current = proxies.find((proxy) => proxy.id === saved)
  const selected = value ?? saved
  const pending = field === 'x_proxy_id' && settings?.x_monitor_session_pending

  return (
    <div className="card space-y-4">
      <div className="border-b border-border pb-3">
        <h3 className="section-title">{title}</h3>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">{description}</p>
      </div>
      <div className="rounded-[9px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs">
        <span className="text-muted-foreground">{pending ? '已保存：' : '当前：'}</span>
        {current?.password_unreadable ? (
          <span className="font-medium text-[var(--status-warning-fg)]">
            代理「{current.name}」的密码无法解密，请检查 WEB_SECRET_KEY 或重新填写代理密码。
          </span>
        ) : current ? (
          <span className={pending ? 'font-medium' : 'font-medium text-[var(--status-success-fg)]'}>
            经代理「{current.name}」（{proxyAddress(current)}）连接
          </span>
        ) : (
          <span className="font-medium text-foreground">直接连接，未使用代理</span>
        )}
        {selected !== saved && (
          <span className="ml-2 font-medium text-[var(--status-warning-fg)]">（修改尚未保存）</span>
        )}
        {pending && (
          <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 text-[var(--status-warning-fg)]">
            X 监控设置已保存，会话尚未生效。请检查代理后重试。
            <button
              type="button"
              className="btn-secondary btn-compact"
              disabled={formDisabled || saving}
              onClick={() => void retryXMonitor()}
            >
              重新应用
            </button>
          </div>
        )}
      </div>
      <div>
        <label className="label" htmlFor={`proxy-${field}`}>使用的代理</label>
        <ProxyPicker
          id={`proxy-${field}`}
          value={selected}
          proxies={proxies}
          disabled={formDisabled || saving}
          onChange={onChange ?? ((proxyId) => { void savePartial({ [field]: proxyId }) })}
        />
        {!onChange && saveError && (
          <p className="mt-2 text-sm text-[var(--status-danger-fg)]" role="alert">{saveError}</p>
        )}
      </div>
    </div>
  )
}
