import { useCallback, useEffect, useMemo, useState } from 'react'
import { useLoadingOnKeyChange } from '../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../hooks/useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { getAbout } from '../api/client'
import type { AboutInfo } from '../api/types'
import { Icon } from '../components/Icon'
import { LoadErrorBanner } from '../components/LoadErrorBanner'
import { PageLoading } from '../components/LoadingSpinner'
import { formatApiError } from '../utils/apiError'

const WEB_BUILD_TIME = import.meta.env.VITE_BUILD_TIME

const PROJECT_LINKS = [
  { label: 'GitHub 仓库', href: 'https://github.com/cyxc1124/cyxcbot', icon: 'globe' as const },
  { label: '使用文档', href: 'https://cyxc1124.github.io/cyxcbot/', icon: 'document' as const },
  { label: '反馈问题', href: 'https://github.com/cyxc1124/cyxcbot/issues', icon: 'messages' as const },
]

type BadgeTone = 'warning' | 'success' | 'neutral'

const BADGE_CLASS: Record<BadgeTone, string> = {
  warning: 'badge-warning',
  success: 'badge-success',
  neutral: 'badge-neutral',
}

function InfoRow({
  label,
  value,
  hint,
  badge,
}: {
  label: string
  value: string
  hint?: string
  badge?: { label: string; tone: BadgeTone }
}) {
  return (
    <div className="flex flex-col gap-1 border-b border-border py-3 last:border-0 sm:flex-row sm:items-baseline sm:justify-between sm:gap-4">
      <dt className="shrink-0 text-xs font-medium text-muted-foreground">{label}</dt>
      <dd className="min-w-0 text-left sm:text-right">
        <div className="flex flex-wrap items-center gap-1.5 sm:justify-end">
          <span className="break-words text-sm font-medium text-foreground">{value}</span>
          {badge && (
            <span className={`${BADGE_CLASS[badge.tone]} text-[11px]`}>
              {badge.label}
            </span>
          )}
        </div>
        {hint && <p className="mt-0.5 break-all font-mono text-[11px] text-muted-foreground">{hint}</p>}
      </dd>
    </div>
  )
}

function formatBuildTime(iso: string | null | undefined): string | null {
  if (!iso) return null
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai' })
}

function getVersionBadge(about: AboutInfo | null): { label: string; tone: BadgeTone } | undefined {
  if (!about) return undefined
  if (about.git_branch === 'develop') return { label: '开发版', tone: 'warning' }
  if (about.git_tag) return { label: '正式版', tone: 'success' }
  if (about.build_version === 'dev') return { label: '本地开发', tone: 'neutral' }
  return undefined
}

export function AboutPage() {
  const [loading, setLoading] = useLoadingOnKeyChange('about')
  const [error, setError] = useState('')
  const [about, setAbout] = useState<AboutInfo | null>(null)

  const load = useCallback(async () => {
    try {
      setAbout(await getAbout())
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  const backendBuildTime = useMemo(
    () => formatBuildTime(about?.build_time),
    [about?.build_time],
  )
  const webBuildTime = useMemo(() => formatBuildTime(WEB_BUILD_TIME), [])

  useMountAsync(load)

  // refetch once after 3s to pick up async update check result
  useEffect(() => {
    const timer = setTimeout(() => {
      getAbout().then(setAbout).catch(() => {})
    }, 3000)
    return () => clearTimeout(timer)
  }, [])

  if (loading && !about && !error) return <PageLoading />

  const frontendLabel = (() => {
    const parts: string[] = []
    if (about?.react_version) parts.push(`React ${about.react_version}`)
    else parts.push('React')
    if (about?.tailwindcss_version) parts.push(`Tailwind CSS ${about.tailwindcss_version}`)
    else parts.push('Tailwind CSS')
    return parts.join(' + ')
  })()

  const versionHint = (() => {
    const parts: string[] = []
    if (about?.git_commit) parts.push(`提交 ${about.git_commit}`)
    if (about?.build_number) parts.push(`构建号 #${about.build_number}`)
    const bt = backendBuildTime
    if (bt) parts.push(`构建时间 ${bt}`)
    return parts.join(' · ') || undefined
  })()

  const versionBadge = getVersionBadge(about)

  return (
    <div className="max-w-4xl space-y-5">
      <div>
        <h2 className="page-title">关于机器草</h2>
        <p className="page-subtitle">机器草 Web 管理面板与运行环境信息</p>
      </div>

      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}

      <div className="card flex flex-wrap items-center gap-4">
        <img
          src="/brand-avatar.png"
          alt="机器草头像"
          className="size-16 shrink-0 rounded-2xl border border-border bg-background object-contain"
          width={64}
          height={64}
        />
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-[20px] leading-6 font-semibold tracking-[-0.02em] text-foreground">
              {about?.app_name ?? '机器草'}
            </h3>
            {versionBadge && (
              <span className={BADGE_CLASS[versionBadge.tone]}>{versionBadge.label}</span>
            )}
            {about?.update_available && about?.update_url && (
              <a
                href={about.update_url}
                target="_blank"
                rel="noopener noreferrer"
                className="badge-warning hover:underline"
              >
                有新版本
              </a>
            )}
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            cyxcbot Web Admin · 多平台监控与机器人管理控制台
          </p>
        </div>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <section className="card space-y-3" aria-labelledby="about-links-heading">
          <h3 id="about-links-heading" className="section-title">项目链接</h3>
          <ul className="divide-y divide-border">
            {PROJECT_LINKS.map((item) => (
              <li key={item.href}>
                <a
                  href={item.href}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="group flex min-h-11 items-center justify-between gap-3 py-2.5 text-sm font-medium text-foreground transition-colors hover:text-link"
                >
                  <span className="inline-flex items-center gap-2.5">
                    <Icon name={item.icon} className="size-4 text-icon-muted group-hover:text-link" />
                    {item.label}
                  </span>
                  <Icon name="arrow-up-right" className="size-3.5 text-icon-muted transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-link" />
                </a>
              </li>
            ))}
          </ul>
        </section>

        <section className="card space-y-2" aria-labelledby="about-env-heading">
          <h3 id="about-env-heading" className="section-title">运行环境</h3>
          <dl>
            <InfoRow
              label="版本信息"
              value={about?.build_version ?? '—'}
              badge={versionBadge}
              hint={versionHint}
            />
            <InfoRow
              label="后端"
              value={about?.backend_framework ?? '—'}
              hint={about ? `Python ${about.python_version}` : undefined}
            />
            <InfoRow
              label="前端"
              value={frontendLabel}
              hint={webBuildTime ? `构建时间 ${webBuildTime}` : undefined}
            />
          </dl>
        </section>
      </div>
    </div>
  )
}
