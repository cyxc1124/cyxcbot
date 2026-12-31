import type { ReactNode } from 'react'
import { NavLink, Navigate, useLocation, useParams } from 'react-router-dom'
import { RustPlayerCommandsTab } from '../components/RustPlayerCommandsTab'
import { RustPlayersTab } from '../components/RustPlayersTab'
import { RustRconCustomCommandsTab } from '../components/RustRconCustomCommandsTab'
import { RustShopItemsTab } from '../components/RustShopItemsTab'
import { RustRconGroupPolicyTab, RustRconUserPolicyTab } from '../components/RustRconPolicyTabs'
import { findNavigation } from '../constants/navigation'
import { SettingsRustRconPage } from './settings/SettingsRustRcon'

const remoteTabs = [
  { to: '/rust/remote/servers', label: '服务器绑定' },
  { to: '/rust/remote/groups', label: '群权限' },
  { to: '/rust/remote/friends', label: '好友权限' },
  { to: '/rust/remote/commands', label: '群管命令' },
  { to: '/rust/remote/custom', label: '自定义指令' },
]

const playerTabs = [
  { to: '/rust/players/accounts', label: '积分与绑定' },
  { to: '/rust/players/shop', label: '积分商城' },
]

const remotePages: Record<string, ReactNode> = {
  servers: <SettingsRustRconPage embedded />,
  groups: <div className="card"><RustRconGroupPolicyTab /></div>,
  friends: <div className="card"><RustRconUserPolicyTab /></div>,
  commands: <RustPlayerCommandsTab />,
  custom: <RustRconCustomCommandsTab />,
}
const playerPages: Record<string, ReactNode> = {
  accounts: <RustPlayersTab />,
  shop: <RustShopItemsTab />,
}

export function RustRconPage({ area }: { area: 'remote' | 'players' }) {
  const { tab = '' } = useParams<{ tab: string }>()
  const current = findNavigation(useLocation().pathname)
  const pages = area === 'remote' ? remotePages : playerPages
  const navTabs = area === 'remote' ? remoteTabs : playerTabs

  if (!Object.hasOwn(pages, tab)) return <Navigate to={area === 'remote' ? '/rust/remote/servers' : '/rust/players/accounts'} replace />

  return (
    <div className="space-y-5">
      <div>
        <h2 className="page-title">{current?.item.label}</h2>
        <p className="page-subtitle">
          {area === 'remote'
            ? '配置 Rust 服务器连接、远控权限与触发词。RCON 总开关继续控制远控与群管指令。'
            : '管理 SteamID 绑定、签到积分与积分商城。'}
        </p>
      </div>

      <nav aria-label="Rust 管理子页面" className="flex flex-wrap items-center gap-1 border-b border-border pb-3">
        {navTabs.map((entry) => (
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

      {pages[tab]}

      <details className="rounded-[10px] border border-border bg-surface-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
        <summary className="cursor-pointer font-medium text-body hover:text-foreground">Rust 使用与权限说明</summary>
        <div className="mt-2.5 space-y-1.5 border-t border-border pt-2.5 leading-5">
          <p>
            {area === 'remote' ? (
              <>
                配置 Rust 服务器连接、远控指令与会话权限。RCON 开关关闭时，远控与群管相关指令均会被静默忽略；在已开启权限的群/好友中发送{' '}
                <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">@机器人 触发词 命令</code>（私聊无需 @）。
              </>
            ) : (
              '管理 SteamID 绑定、签到积分与积分商城。群管指令仍需对应会话开启 Rust RCON。'
            )}{' '}
            群管命令触发词在「远控与权限 → 群管命令」中配置。
          </p>
          {area === 'remote' && <p>协议为 Rust WebRCON（WebSocket，默认端口 28016）。</p>}
          {area === 'remote' && (
            <p>
              示例：<code className="rounded bg-muted px-1 py-0.5 font-mono">@机器人 rcon1 status</code>、
              <code className="rounded bg-muted px-1 py-0.5 font-mono">@机器人 rcon2 say 大家好</code>
            </p>
          )}
        </div>
      </details>
    </div>
  )
}
