import { useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getBotConnectionsStatus } from '../api/client'
import type { BotConnectionsStatus } from '../api/types'
import { Icon } from './Icon'

function StatusDot({ label }: { label: string }) {
  const color = label === '已连接'
    ? 'bg-[var(--status-success-fg)]'
    : label === '未连接' || label === '等待连接' || label === '凭据不可用' || label === '状态未知'
      ? 'bg-[var(--status-warning-fg)]'
      : 'bg-icon-muted'
  return <span aria-hidden="true" className={`size-1.5 shrink-0 rounded-full ${color}`} />
}

export function BotConnectionStatus() {
  const [status, setStatus] = useState<BotConnectionsStatus | null>(null)
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  const detailsRef = useRef<HTMLDetailsElement>(null)
  const panelId = useId()

  useEffect(() => {
    let cancelled = false
    let pending = false
    let request: AbortController | undefined
    let requestTimeout: number | undefined
    const load = async () => {
      if (pending) return
      pending = true
      request = new AbortController()
      requestTimeout = window.setTimeout(() => request?.abort(), 10000)
      try {
        const data = await getBotConnectionsStatus(request.signal)
        if (!cancelled) {
          setStatus(data)
          setFailed(false)
        }
      } catch {
        if (!cancelled) {
          setStatus(null)
          setFailed(true)
        }
      } finally {
        window.clearTimeout(requestTimeout)
        request = undefined
        pending = false
      }
    }
    void load()
    const timer = window.setInterval(() => {
      if (document.visibilityState !== 'hidden') void load()
    }, 30000)
    const onVisibility = () => {
      if (document.visibilityState === 'visible') void load()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      cancelled = true
      request?.abort()
      window.clearTimeout(requestTimeout)
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [retry])

  useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      const details = detailsRef.current
      if (details?.open && !details.contains(event.target as Node)) details.open = false
    }
    const onKeyDown = (event: KeyboardEvent) => {
      const details = detailsRef.current
      if (event.key === 'Escape' && details?.open) {
        details.open = false
        details.querySelector('summary')?.focus()
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [])

  const unknown = failed ? '状态未知' : '检查中'
  const onebot = status ? status.qq.connected ? '已连接' : '未连接' : unknown
  const official = status
    ? status.official_qq.secret_unreadable ? '凭据不可用' : status.official_qq.connected ? '已连接' : status.official_qq.configured ? '等待连接' : '未配置'
    : unknown

  return (
    <details ref={detailsRef} className="group shrink-0 sm:relative">
      <summary
        aria-label={`Bot 连接：OneBot ${onebot}，官方 Bot ${official}`}
        aria-controls={panelId}
        className="inline-flex h-8 cursor-pointer list-none items-center gap-1.5 rounded-lg border border-input bg-background px-2 text-xs font-medium text-foreground shadow-[var(--control-shadow)] transition-colors duration-150 hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-9 sm:gap-2.5 sm:px-3 [&::-webkit-details-marker]:hidden"
      >
        <span className="inline-flex items-center gap-1 sm:gap-1.5">
          <StatusDot label={onebot} />
          <span className="hidden whitespace-nowrap md:inline">OneBot {onebot}</span>
        </span>
        <span aria-hidden="true" className="hidden h-3.5 w-px shrink-0 bg-border md:block" />
        <span className="inline-flex items-center gap-1 sm:gap-1.5">
          <StatusDot label={official} />
          <span className="hidden whitespace-nowrap md:inline">官方 Bot {official}</span>
        </span>
        <span className="whitespace-nowrap md:hidden">连接</span>
        <Icon name="chevron-down" className="hidden size-3 text-icon-muted transition-transform duration-150 group-open:rotate-180 sm:block" />
      </summary>
      <div
        id={panelId}
        role="region"
        aria-label="Bot 连接详情"
        className="absolute right-3 top-full z-40 mt-2 max-h-[calc(100dvh-5.5rem)] w-80 max-w-[calc(100vw-1.5rem)] overflow-y-auto overscroll-contain rounded-[13px] border border-border bg-popover p-4 text-popover-foreground shadow-[var(--popover-shadow)] sm:right-0"
      >
        <h2 className="mb-3.5 text-sm font-semibold text-foreground">Bot 连接</h2>
        {failed && (
          <p role="alert" className="mb-3.5 rounded-lg bg-[var(--status-warning-bg)] px-2.5 py-2 text-xs text-[var(--status-warning-fg)]">
            无法获取连接状态，稍后自动重试。
            <button type="button" className="link-inline ml-1" onClick={() => {
              setFailed(false)
              setRetry(retry + 1)
            }}>
              立即重试
            </button>
          </p>
        )}
        <div className="space-y-3.5 text-sm">
          <div>
            <div className="flex items-center justify-between gap-3">
              <span className="font-medium text-foreground">OneBot</span>
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-body">
                <StatusDot label={onebot} />
                {onebot}
              </span>
            </div>
            <p className="mt-1 break-words text-xs leading-5 text-muted-foreground">
              {status?.qq.message ?? '等待获取 OneBot 连接状态'}
            </p>
          </div>
          <div className="border-t border-border pt-3.5">
            <div className="flex items-center justify-between gap-3">
              <span className="font-medium text-foreground">官方 Bot</span>
              <span className="inline-flex items-center gap-1.5 text-xs font-medium text-body">
                <StatusDot label={official} />
                {official}
              </span>
            </div>
            <p className="mt-1 break-words text-xs leading-5 text-muted-foreground">
              {status?.official_qq.message ?? '等待获取官方 Bot 连接状态'}
            </p>
            {status?.official_qq.configured && !status.official_qq.secret_unreadable && !status.official_qq.use_websocket && (
              <p className="mt-1 text-xs leading-5 text-muted-foreground">
                Webhook 按有效事件识别接入，不代表长连接在线检测。
              </p>
            )}
          </div>
        </div>
        <div className="mt-4 flex items-center justify-between gap-3 border-t border-border pt-3 text-xs">
          <span className="text-muted-foreground">每 30 秒更新</span>
          <Link
            to="/system/connections"
            onClick={() => { if (detailsRef.current) detailsRef.current.open = false }}
            className="link-inline inline-flex min-h-8 items-center gap-1"
          >
            官方 Bot 设置 <Icon name="arrow-right" className="size-3.5" />
          </Link>
        </div>
      </div>
    </details>
  )
}
