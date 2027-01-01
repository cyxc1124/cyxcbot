import { NavLink, useLocation } from 'react-router-dom'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { PageLoading } from '../../components/LoadingSpinner'
import { LazyRouteOutlet } from '../../components/LazyRouteOutlet'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { findNavigation } from '../../constants/navigation'
import { SettingsProvider, useSettingsForm } from './SettingsContext'

const AI_IMAGE_TABS = [
  { to: '/ai-image/sources', label: '检测来源' },
  { to: '/ai-image/vision', label: '视觉模型' },
  { to: '/ai-image/command', label: '触发命令' },
  { to: '/ai-image/cache', label: '检测缓存' },
]

function SettingsLayoutContent() {
  const { loading, error, retryLoad, settings, loggingOut, showLogoutConfirm, setShowLogoutConfirm, handleLogout } = useSettingsForm()
  const { pathname } = useLocation()
  const current = findNavigation(pathname)
  const isAiImageSection = pathname.startsWith('/ai-image/')

  if (loading && !settings && !error) return <PageLoading />

  return (
    <div className="space-y-5">
      <div>
        <h2 className="page-title">
          {current?.item.title ?? (current?.section === '系统' ? current.item.label : `${current?.section ?? ''}${current?.item.label ?? '设置'}`)}
        </h2>
        <p className="page-subtitle">{current?.item.description}</p>
      </div>
      {isAiImageSection && (
        <nav aria-label="AI 图片检测子页面" className="flex flex-wrap items-center gap-1 border-b border-border pb-3">
          {AI_IMAGE_TABS.map((entry) => (
            <NavLink
              key={entry.to}
              to={entry.to}
              className={({ isActive }) =>
                `inline-flex min-h-9 items-center rounded-[7px] px-3 py-1.5 text-[13.5px] leading-5 transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring ${
                  isActive
                    ? 'bg-muted font-semibold text-foreground'
                    : 'font-medium text-muted-foreground hover:bg-hover hover:text-foreground'
                }`
              }
            >
              {entry.label}
            </NavLink>
          ))}
        </nav>
      )}
      {error && <LoadErrorBanner message={error} onRetry={retryLoad} />}
      <LazyRouteOutlet />
      <ConfirmDialog
        open={showLogoutConfirm}
        title="移除全部 B 站账号"
        message="确定移除全部 B 站账号？所有已保存的登录凭据将被清除，相关监控功能可能受到影响。"
        confirmLabel="移除全部"
        loading={loggingOut}
        onCancel={() => { if (!loggingOut) setShowLogoutConfirm(false) }}
        onConfirm={() => void handleLogout()}
      />
    </div>
  )
}

export function SettingsLayout() {
  // 各设置页独立持有读取结果，上一页发出的请求不能替换新页面的草稿。
  const { pathname } = useLocation()
  return <SettingsProvider key={pathname}><SettingsLayoutContent /></SettingsProvider>
}
