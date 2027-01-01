import { ListSession } from './ListSession'
import { useState, useEffect, useRef } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'
import { useSidebar } from '../contexts/SidebarContext'
import { getAbout } from '../api/client'
import type { AboutInfo } from '../api/types'
import { ThemeModeSwitch } from './ThemeModeSwitch'
import { BotConnectionStatus } from './BotConnectionStatus'
import { UserMenu } from './UserMenu'
import { LazyRouteOutlet } from './LazyRouteOutlet'
import { Icon, type IconName } from './Icon'
import { AppBrand, AppFooter } from './AppBrand'
import { findNavigation, navigationSections as navSections } from '../constants/navigation'

const NAV_SECTION_COLLAPSED_KEY = 'cyxcbot.navSectionCollapsed.v2'

/** 仅少量应用级入口使用 21px 彩色圆角底 + 白色图标（按 DESIGN.md）。 */
const APP_SECTION_BADGES: Record<string, { bg: string; icon: IconName }> = {
  推送管理: { bg: 'bg-[#158354]', icon: 'send' },
  会话: { bg: 'bg-[#1F232A] dark:bg-[#3A3F4B]', icon: 'users' },
  'AI 图片检测': { bg: 'bg-[#3D7FF0]', icon: 'photo' },
  游戏: { bg: 'bg-[#EA7332]', icon: 'cube' },
}

function loadCollapsedSections(): Set<string> {
  try {
    const raw = localStorage.getItem(NAV_SECTION_COLLAPSED_KEY)
    if (!raw) return new Set(navSections.map((section) => section.section))
    const parsed = JSON.parse(raw) as unknown
    if (!Array.isArray(parsed)) return new Set(navSections.map((section) => section.section))
    return new Set(parsed.filter((v): v is string => typeof v === 'string'))
  } catch {
    return new Set(navSections.map((section) => section.section))
  }
}

function persistCollapsedSections(collapsed: Set<string>) {
  try {
    localStorage.setItem(NAV_SECTION_COLLAPSED_KEY, JSON.stringify([...collapsed]))
  } catch {
    // 隐私模式 / 配额满时仍保留内存态，不影响折叠交互
  }
}

/** 展开含当前路由的分组；直达/刷新时也要跑，不能只靠 pathname 变化。 */
function expandActiveSection(collapsed: Set<string>, pathname: string): Set<string> {
  const active = findNavigation(pathname)
  if (!active) return collapsed
  const next = new Set(navSections.filter((section) => section.section !== active.section).map((section) => section.section))
  if (next.size === collapsed.size && [...next].every((section) => collapsed.has(section))) return collapsed
  persistCollapsedSections(next)
  return next
}

export function Layout() {
  const { navCollapsed, setNavCollapsed } = useSidebar()
  const { user } = useAuth()
  const location = useLocation()
  const current = findNavigation(location.pathname)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const menuButtonRef = useRef<HTMLButtonElement>(null)
  const [navHoverExpanded, setNavHoverExpanded] = useState(false)
  const [prevPathname, setPrevPathname] = useState(location.pathname)
  const [about, setAbout] = useState<AboutInfo | null>(null)
  const [collapsedSections, setCollapsedSections] = useState<Set<string>>(() =>
    expandActiveSection(loadCollapsedSections(), location.pathname),
  )

  useEffect(() => {
    if (!sidebarOpen) return
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      setSidebarOpen(false)
      menuButtonRef.current?.focus()
    }
    document.addEventListener('keydown', closeOnEscape)
    return () => document.removeEventListener('keydown', closeOnEscape)
  }, [sidebarOpen])

  useEffect(() => {
    let cancelled = false
    const fetchAbout = () => getAbout().then(data => { if (!cancelled) setAbout(data) })

    fetchAbout().catch(() => {})
    // refetch once after 3s to pick up async update check result
    const timer = setTimeout(() => { fetchAbout().catch(() => {}) }, 3000)

    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [])

  if (location.pathname !== prevPathname) {
    setPrevPathname(location.pathname)
    setSidebarOpen(false)
    setNavHoverExpanded(false)
    setNavCollapsed(false)
    // 当前路由所在分组保持展开，避免折叠后找不到当前位置
    const next = expandActiveSection(collapsedSections, location.pathname)
    if (next !== collapsedSections) setCollapsedSections(next)
  }

  const toggleSection = (section: string) => {
    setCollapsedSections((prev) => {
      const next = new Set(prev)
      if (!next.has(section)) {
        next.add(section)
        persistCollapsedSections(next)
        return next
      }
      const collapsed = new Set(navSections.map((group) => group.section))
      collapsed.delete(section)
      persistCollapsedSections(collapsed)
      return collapsed
    })
  }

  const showFullNav = !navCollapsed || navHoverExpanded

  const toggleNavCollapsed = () => {
    if (navCollapsed) {
      setNavCollapsed(false)
    } else {
      setNavHoverExpanded(false)
      setNavCollapsed(true)
    }
  }

  const asideWidthClass = navCollapsed
    ? navHoverExpanded
      ? 'w-[var(--shell-sidebar-w)]'
      : 'w-[var(--shell-rail-w)]'
    : 'w-[var(--shell-sidebar-w)]'

  const asideTranslateClass = navCollapsed
    ? 'invisible -translate-x-full min-[911px]:visible min-[911px]:translate-x-0'
    : sidebarOpen
      ? 'translate-x-0'
      : 'invisible -translate-x-full min-[911px]:visible min-[911px]:translate-x-0'

  const GITHUB_REPO = 'https://github.com/cyxc1124/cyxcbot'

  const versionLine = (() => {
    if (!about) return null
    const id = about.git_tag ?? (about.git_branch === 'develop' ? 'develop' : about.build_version === 'dev' ? 'dev' : (about.build_version || null))
    if (!id) return null
    const commit = about.git_commit
    const shortCommit = commit?.slice(0, 7)

    return (
      <>
        {about.git_tag ? (
          <a href={`${GITHUB_REPO}/releases/tag/${about.git_tag}`} target="_blank" rel="noopener noreferrer" className="hover:underline">{id}</a>
        ) : (
          id
        )}
        {shortCommit && commit && (
          <>
            {' · '}
            <a href={`${GITHUB_REPO}/commit/${commit}`} target="_blank" rel="noopener noreferrer" className="hover:underline">{shortCommit}</a>
          </>
        )}
      </>
    )
  })()

  return (
    <div className="console-shell min-h-screen bg-background">
      {sidebarOpen && !navCollapsed && (
        <button
          type="button"
          className="fixed inset-0 z-40 bg-black/45 backdrop-blur-[1px] min-[911px]:hidden"
          onClick={() => setSidebarOpen(false)}
          aria-label="关闭侧边栏"
        />
      )}

      <aside
        id="app-navigation"
        aria-label="主导航"
        className={`fixed inset-y-0 left-0 z-50 flex h-dvh flex-col overflow-hidden border-r border-sidebar-border bg-sidebar text-sidebar-foreground transition-[width,transform,box-shadow] duration-200 ${asideWidthClass} ${asideTranslateClass} ${
          navCollapsed && navHoverExpanded ? 'shadow-[var(--popover-shadow)]' : ''
        }`}
        onMouseEnter={() => {
          if (navCollapsed) setNavHoverExpanded(true)
        }}
        onMouseLeave={() => {
          if (navCollapsed) setNavHoverExpanded(false)
        }}
      >
        <div
          className={`flex shrink-0 items-center ${
            showFullNav ? 'justify-between gap-2 px-5 pt-4 pb-1' : 'justify-center px-0 pt-4 pb-2'
          }`}
        >
          {!showFullNav ? (
            <img
              src="/brand-avatar.png"
              alt="机器草头像"
              className="size-8 rounded-[8px] border border-border bg-background object-contain"
              width={32}
              height={32}
            />
          ) : (
            <>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <AppBrand compact version={versionLine ?? undefined} />
                  {about?.update_available && about?.update_url && (
                    <a
                      href={about.update_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="rounded-[4px] bg-[var(--status-warning-bg)] px-1.5 py-px text-[10px] font-medium text-[var(--status-warning-fg)] hover:underline"
                    >
                      有新版本
                    </a>
                  )}
                </div>
              </div>
              <button
                type="button"
                aria-label={navCollapsed ? '展开导航' : '收起导航'}
                title={navCollapsed ? '展开导航' : '收起导航'}
                onClick={toggleNavCollapsed}
                className="hidden size-7 shrink-0 items-center justify-center rounded-[7px] border border-border bg-background text-icon-muted shadow-[var(--control-shadow)] transition-colors duration-150 hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring min-[911px]:inline-flex"
              >
                <Icon name={navCollapsed ? 'collapse-right' : 'collapse-left'} className="size-3.5" />
              </button>
              <button
                type="button"
                aria-label="关闭侧边栏"
                onClick={() => {
                  setSidebarOpen(false)
                  menuButtonRef.current?.focus()
                }}
                className="inline-flex size-7 shrink-0 items-center justify-center rounded-[7px] border border-border bg-background text-icon-muted hover:bg-hover hover:text-foreground min-[911px]:hidden"
              >
                <Icon name="x" className="size-3.5" />
              </button>
            </>
          )}
        </div>

        {showFullNav ? (
          <nav aria-label="功能导航" className="flex-1 space-y-1 overflow-y-auto px-3.5 pt-[22px] pb-4">
            {navSections.map((group, sectionIndex) => {
              if (group.adminOnly && !user?.is_admin) return null
              const expanded = !collapsedSections.has(group.section)
              const panelId = `nav-section-${sectionIndex}`
              const isSectionActive = current?.section === group.section
              const appBadge = APP_SECTION_BADGES[group.section]

              const items = group.groups.map((subgroup, index) => {
                const links = subgroup.items.map((item) => (
                  <div key={item.to} className="nav-tree-item">
                    <NavLink
                      to={item.to}
                      end={item.to === '/'}
                      onClick={() => {
                        setSidebarOpen(false)
                        setNavHoverExpanded(false)
                      }}
                      className={({ isActive }) =>
                        `${isActive ? 'nav-link nav-link-active' : 'nav-link'} min-h-[31px] px-2.5 py-1 text-[13px]`
                      }
                    >
                      {!subgroup.label && <Icon name={item.icon} className="size-4 shrink-0 text-icon-muted" />}
                      <span className="truncate">{item.label}</span>
                    </NavLink>
                  </div>
                ))
                return subgroup.label ? (
                  <details key={subgroup.label} open className="group/subnav">
                    <summary className="flex min-h-[30px] cursor-pointer list-none items-center gap-1.5 rounded-[6px] px-2 py-1 text-[12px] font-medium text-muted-foreground transition-colors hover:bg-sidebar-hover hover:text-foreground [&::-webkit-details-marker]:hidden">
                      <Icon name="chevron-right" className="size-3 shrink-0 text-icon-muted transition-transform duration-150 group-open/subnav:rotate-90" />
                      <span>{subgroup.label}</span>
                    </summary>
                    <div className="nav-tree ml-3 space-y-0.5 pl-3">{links}</div>
                  </details>
                ) : (
                  <div key={index} className="space-y-0.5">{links}</div>
                )
              })

              const standaloneItem = !group.branch && group.groups.length === 1 && !group.groups[0].label && group.groups[0].items.length === 1
                ? group.groups[0].items[0]
                : null

              if (standaloneItem) {
                return (
                  <NavLink
                    key={group.section}
                    to={standaloneItem.to}
                    end={standaloneItem.to === '/'}
                    onClick={() => {
                      setSidebarOpen(false)
                      setNavHoverExpanded(false)
                    }}
                    className={({ isActive }) =>
                      `${isActive ? 'nav-link nav-link-active' : 'nav-link'} px-[15px]`
                    }
                  >
                    <Icon name={standaloneItem.icon} className="size-[18px] shrink-0 text-icon-muted" />
                    <span className="truncate">{standaloneItem.label}</span>
                  </NavLink>
                )
              }

              return (
                <div key={group.section} className="space-y-0.5">
                  <button
                    type="button"
                    onClick={() => toggleSection(group.section)}
                    aria-expanded={expanded}
                    aria-controls={panelId}
                    className={`flex min-h-[33px] w-full items-center justify-between gap-2 rounded-[7px] px-[15px] py-1.5 text-left text-[13.5px] leading-[20px] transition-colors duration-150 hover:bg-sidebar-hover focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-ring ${
                      isSectionActive ? 'font-semibold text-sidebar-primary' : 'font-medium text-body hover:text-sidebar-foreground'
                    }`}
                  >
                    <span className="flex min-w-0 items-center gap-2">
                      {appBadge ? (
                        <span className={`inline-flex size-[21px] shrink-0 items-center justify-center rounded-[6px] text-white ${appBadge.bg}`}>
                          <Icon name={appBadge.icon} className="size-3.5" />
                        </span>
                      ) : (
                        <Icon
                          name={group.icon === 'x' && group.section === 'X' ? 'at-symbol' : group.icon}
                          className={`size-[18px] shrink-0 ${isSectionActive ? 'text-sidebar-primary' : 'text-icon-muted'}`}
                        />
                      )}
                      <span className="truncate">{group.section}</span>
                    </span>
                    <Icon
                      name="chevron-right"
                      className={`size-3.5 shrink-0 text-icon-muted transition-transform duration-150 ${expanded ? 'rotate-90' : ''}`}
                    />
                  </button>
                  {expanded && (
                    <div id={panelId} className="nav-tree ml-[24px] space-y-0.5 pl-3">
                      {group.branch ? (
                        <details key={location.pathname} open className="group/branch">
                          <summary className="flex min-h-[31px] cursor-pointer list-none items-center gap-2 rounded-[7px] px-2 py-1 text-[13px] font-medium text-body transition-colors hover:bg-sidebar-hover hover:text-sidebar-foreground [&::-webkit-details-marker]:hidden">
                            <Icon name="server" className="size-3.5 shrink-0 text-icon-muted" />
                            <span className="truncate">{group.branch}</span>
                            <Icon name="chevron-right" className="ml-auto size-3 shrink-0 text-icon-muted transition-transform duration-150 group-open/branch:rotate-90" />
                          </summary>
                          <div className="mt-0.5 space-y-1 pl-1.5">{items}</div>
                        </details>
                      ) : (
                        items
                      )}
                    </div>
                  )}
                </div>
              )
            })}
          </nav>
        ) : (
          <div className="flex flex-1 flex-col items-center gap-2 pt-5">
            <button
              type="button"
              aria-label="展开导航"
              title="展开导航"
              onClick={toggleNavCollapsed}
              className="inline-flex size-8 items-center justify-center rounded-[7px] text-icon-muted transition-colors hover:bg-sidebar-hover hover:text-foreground"
            >
              <Icon name="collapse-right" className="size-4" />
            </button>
            <span
              className="mt-2 select-none text-[10px] tracking-widest text-muted-foreground [writing-mode:vertical-rl]"
              aria-hidden
            >
              导航
            </span>
          </div>
        )}
      </aside>

      <div
        className={`flex min-h-screen flex-col transition-[padding] duration-200 ${
          navCollapsed ? 'min-[911px]:pl-[var(--shell-rail-w)]' : 'min-[911px]:pl-[var(--shell-sidebar-w)]'
        }`}
      >
        <header className="sticky top-0 z-30 flex min-h-14 items-center justify-between gap-2 border-b border-border bg-background/95 px-[var(--shell-px)] backdrop-blur-xs">
          <div className="flex min-w-0 shrink-0 items-center gap-2 sm:shrink">
            <button
              type="button"
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg border border-input bg-background text-foreground shadow-[var(--control-shadow)] transition-colors hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:size-9 min-[911px]:hidden"
              ref={menuButtonRef}
              aria-label="菜单"
              aria-expanded={sidebarOpen}
              aria-controls="app-navigation"
              onClick={() => setSidebarOpen(true)}
            >
              <Icon name="menu" className="size-4" />
            </button>

            {current && (
              <nav aria-label="当前位置" className="hidden min-w-0 items-center gap-1.5 text-[13px] leading-5 sm:flex">
                {current.section !== current.item.label && (
                  <>
                    <span className="truncate text-muted-foreground">{current.section}</span>
                    <Icon name="chevron-right" className="size-3 shrink-0 text-icon-muted" />
                  </>
                )}
                {current.branch && (
                  <>
                    <span className="hidden truncate text-muted-foreground md:inline">{current.branch}</span>
                    <Icon name="chevron-right" className="hidden size-3 shrink-0 text-icon-muted md:inline" />
                  </>
                )}
                {current.group && (
                  <>
                    <span className="hidden truncate text-muted-foreground lg:inline">{current.group}</span>
                    <Icon name="chevron-right" className="hidden size-3 shrink-0 text-icon-muted lg:inline" />
                  </>
                )}
                <span aria-current="page" className="truncate font-semibold text-foreground">
                  {current.item.label}
                </span>
              </nav>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1 sm:gap-2">
            <BotConnectionStatus />
            <ThemeModeSwitch />
            <UserMenu />
          </div>
        </header>

        <main className="mx-auto w-full max-w-[1650px] min-w-0 flex-1 px-[var(--shell-px)] pt-5 pb-8">
          <ListSession key={user?.username}>
            <LazyRouteOutlet />
          </ListSession>
        </main>
        <AppFooter />
      </div>
    </div>
  )
}
