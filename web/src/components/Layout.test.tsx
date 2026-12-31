import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { SidebarProvider } from '../contexts/SidebarContext'
import { Layout } from './Layout'

vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))
const account = vi.hoisted(() => ({ id: 1, username: 'admin', is_admin: true }))
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: account, logout: vi.fn() }),
}))

describe('Layout shell', () => {
  it('places the breadcrumb, connection indicator, theme switch and account menu in the top header without a fake search box', () => {
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={['/bilibili/dynamic']}>
        <SidebarProvider>
          <Layout />
        </SidebarProvider>
      </MemoryRouter>,
    )
    const header = html.match(/<header\b[\s\S]*?<\/header>/)?.[0] ?? ''
    const main = html.match(/<main\b[\s\S]*?<\/main>/)?.[0] ?? ''
    const aside = html.match(/<aside\b[\s\S]*?<\/aside>/)?.[0] ?? ''

    // Breadcrumb is hidden below sm (<640px) so 320/390px never clip half-characters or overlap the menu button
    expect(header).toMatch(/<nav aria-label="当前位置" class="hidden [^"]*sm:flex"/)
    expect(header).toContain('B 站')
    expect(header).toContain('动态订阅')
    expect(main).not.toContain('aria-label="当前位置"')

    // All three theme states keep complete accessible labels while tightening visible label on <=378px
    expect(header).toContain('aria-label="颜色模式"')
    expect(header).toContain('aria-label="跟随系统"')
    expect(header).toContain('aria-label="白色"')
    expect(header).toContain('aria-label="黑色"')
    expect(header).toContain('theme-follow-prefix')

    expect(header).toContain('aria-label="菜单"')
    expect(header).toContain('aria-label="账户：admin"')
    expect(header).toContain('Bot 连接')
    expect(header).not.toContain('⌘K')
    expect(header).not.toContain('type="search"')

    expect(aside).toContain('nav-tree')
    expect(aside).toContain('aria-label="功能导航"')
  })

  it.each([true, false])('only shows push management to administrators (admin=%s)', (isAdmin) => {
    account.is_admin = isAdmin
    try {
      const html = renderToStaticMarkup(
        <MemoryRouter initialEntries={['/push/queue']}>
          <SidebarProvider>
            <Layout />
          </SidebarProvider>
        </MemoryRouter>,
      )
      const aside = html.match(/<aside\b[\s\S]*?<\/aside>/)?.[0] ?? ''
      expect(aside).toContain('功能导航')
      expect(aside.includes('推送管理')).toBe(isAdmin)
      for (const route of ['queue', 'records', 'settings']) {
        expect(aside.includes(`href="/push/${route}"`)).toBe(isAdmin)
      }
    } finally {
      account.is_admin = true
    }
  })

  it('avoids repeating the X mark glyph next to the X sidebar section label', () => {
    const html = renderToStaticMarkup(
      <MemoryRouter initialEntries={['/x/subscriptions']}>
        <SidebarProvider>
          <Layout />
        </SidebarProvider>
      </MemoryRouter>,
    )
    const aside = html.match(/<aside\b[\s\S]*?<\/aside>/)?.[0] ?? ''
    // Match strictly the single X section toggle button (not preceding buttons like close-sidebar)
    const xButtonMatch = aside.match(/<button(?:(?!<\/button>)[\s\S])*?<span class="truncate">X<\/span>(?:(?!<\/button>)[\s\S])*?<\/button>/)
    expect(xButtonMatch).not.toBeNull()
    expect(xButtonMatch?.[0]).not.toContain('M6 18 18 6M6 6l12 12')
    expect(xButtonMatch?.[0]).toContain('M16.5 12a4.5 4.5')
  })
})
