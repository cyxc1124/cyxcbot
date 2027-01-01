import { applyCardResult } from '../../utils/listRefresh'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import type { ProxiesResult } from '../../api/types'
import { ProxyCard } from './ProxyCard'
import { newProxyDraft, proxyAddress, proxyUsages, type ProxyDraft } from './proxyForm'
import { useSettingsForm } from './SettingsContext'

export function SettingsProxiesPage() {
  const { settings, setSettings, formDisabled } = useSettingsForm()
  const [newDrafts, setNewDrafts] = useState<ProxyDraft[]>([])
  const proxies = settings?.proxies ?? []
  const usages = proxyUsages(settings)

  const apply = (result: ProxiesResult, originalId?: string) => {
    setSettings(current => current ? {
      ...current,
      proxies: applyCardResult(current.proxies ?? [], result.proxies, result.id, originalId),
      x_monitor_session_pending: originalId && current.x_proxy_id === originalId && result.x_monitor_session_pending !== undefined
        ? result.x_monitor_session_pending
        : current.x_monitor_session_pending,
    } : current)
  }
  const dropNew = (key: string) => setNewDrafts((current) => current.filter((draft) => draft.key !== key))

  return (
    <div className="space-y-5">
      <p className="text-xs leading-5 text-muted-foreground">
        在这里集中添加出站代理，可以添加多个。代理本身不会自动生效：需要访问境外接口的功能在各自的设置页选择使用哪个代理，
        也可以选择直接连接。QQ 图片下载、B 站与抖音请求不经过这些代理。
      </p>

      <div className="card space-y-3.5">
        <div className="border-b border-border pb-3">
          <h3 className="section-title">各功能使用的代理</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            服务器无法直接访问对应服务时，在对应功能的设置页选择可用代理。
          </p>
        </div>
        <ul className="divide-y divide-border text-sm">
          {usages.map((usage) => {
            const selected = proxies.find((proxy) => proxy.id === usage.proxyId)
            return (
              <li key={usage.label} className="flex flex-wrap items-center justify-between gap-2 py-2.5 first:pt-0 last:pb-0">
                <span className="font-medium text-foreground">{usage.label}</span>
                <span className="flex flex-wrap items-center gap-3 text-xs">
                  {selected ? (
                    <span className="font-mono font-medium text-[var(--status-success-fg)]">
                      「{selected.name}」{proxyAddress(selected)}
                    </span>
                  ) : usage.proxyId ? (
                    <span className="font-medium text-[var(--status-warning-fg)]">
                      所选代理已删除，当前直接连接
                    </span>
                  ) : (
                    <span className="text-muted-foreground">直接连接</span>
                  )}
                  <Link to={usage.to} className="link-inline text-xs">去设置</Link>
                </span>
              </li>
            )
          })}
        </ul>
        {settings?.x_monitor_session_pending && (
          <p role="alert" className="text-xs text-[var(--status-warning-fg)]">
            X 监控设置已保存，会话尚未生效。请检查代理后到
            <Link to="/x/account" className="link-inline">X 账号与代理</Link>
            重新应用。
          </p>
        )}
      </div>

      {proxies.length === 0 && newDrafts.length === 0 ? (
        <div className="card py-8 text-center text-sm text-muted-foreground">
          还没有添加代理，所有功能都直接连接。点击下方「添加代理」填写代理地址，测试可用后再到对应功能中选择它。
        </div>
      ) : (
        <div className="space-y-3">
          {proxies.map((proxy, index) => (
            <ProxyCard
              key={proxy.id}
              proxy={proxy}
              index={index}
              disabled={formDisabled}
              usages={usages.filter((usage) => usage.proxyId === proxy.id)}
              onProxiesChange={(result) => apply(result, proxy.id)}
            />
          ))}
          {newDrafts.map((draft, offset) => (
            <ProxyCard
              key={draft.key}
              initialDraft={draft}
              index={proxies.length + offset}
              usages={[]}
              disabled={formDisabled}
              onProxiesChange={(result) => { dropNew(draft.key); apply(result) }}
              onDiscardNew={() => dropNew(draft.key)}
            />
          ))}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className="btn-primary"
          disabled={formDisabled}
          onClick={() => setNewDrafts([...newDrafts, newProxyDraft()])}
        >
          添加代理
        </button>
        <span className="text-xs text-muted-foreground tabular-nums">
          已保存 {proxies.length} 个代理；每个代理单独保存，点击标题展开或收起。
        </span>
      </div>
    </div>
  )
}
