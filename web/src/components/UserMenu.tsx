import { useEffect, useId, useRef, useState } from 'react'
import { useAuth } from '../contexts/AuthContext'
import { useToast } from '../contexts/ToastContext'
import { useConfirmDiscard } from '../hooks/useConfirmDiscard'
import { ChangePasswordDialog } from './ChangePasswordDialog'
import { Icon } from './Icon'

export function UserMenu() {
  const { user, logout } = useAuth()
  const confirmDiscard = useConfirmDiscard()
  const { showToast } = useToast()
  const detailsRef = useRef<HTMLDetailsElement>(null)
  const [changingPassword, setChangingPassword] = useState(false)
  const [loggingOut, setLoggingOut] = useState(false)
  const panelId = useId()

  const handleLogout = async () => {
    setLoggingOut(true)
    try {
      await logout()
    } catch {
      showToast('error', '退出登录失败，请重试')
    } finally {
      setLoggingOut(false)
    }
  }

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

  return (
    <>
      <details ref={detailsRef} className="group relative z-10 shrink-0">
        <summary
          aria-label={`账户：${user?.username ?? ''}`}
          aria-controls={panelId}
          className="inline-flex h-8 cursor-pointer list-none items-center gap-1 rounded-lg border border-input bg-background px-1.5 text-xs font-medium text-foreground shadow-[var(--control-shadow)] transition-colors duration-150 hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-9 sm:gap-1.5 sm:px-2.5 [&::-webkit-details-marker]:hidden"
        >
          <span className="flex size-5 items-center justify-center rounded-full bg-muted text-muted-foreground">
            <Icon name="user" className="size-3.5 shrink-0" />
          </span>
          <span className="hidden max-w-28 truncate sm:inline">{user?.username}</span>
          <Icon name="chevron-down" className="size-3 text-icon-muted transition-transform duration-150 group-open:rotate-180" />
        </summary>
        <div
          id={panelId}
          className="absolute right-0 top-full z-40 mt-2 w-56 max-w-[calc(100vw-1.5rem)] rounded-[13px] border border-border bg-popover p-1.5 text-popover-foreground shadow-[var(--popover-shadow)]"
        >
          <div className="mb-1 border-b border-border px-2.5 py-2">
            <p className="break-all text-sm font-medium text-foreground">{user?.username}</p>
            <p className="text-xs text-muted-foreground">{user?.is_admin ? '管理员' : '用户'}</p>
          </div>
          <button
            type="button"
            className="btn-ghost min-h-9 w-full justify-start rounded-[7px] px-2.5 text-[13px] text-foreground"
            onClick={() => {
              if (detailsRef.current) detailsRef.current.open = false
              setChangingPassword(true)
            }}
          >
            修改密码
          </button>
          <button
            type="button"
            onClick={() => confirmDiscard({ action: handleLogout, message: '退出登录将丢失当前页面尚未保存的修改。' })}
            disabled={loggingOut}
            className="btn-ghost min-h-9 w-full justify-start rounded-[7px] px-2.5 text-[13px] text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
          >
            {loggingOut ? '正在退出…' : '退出登录'}
          </button>
        </div>
      </details>
      {changingPassword && (
        <ChangePasswordDialog
          username={user?.username ?? ''}
          onClose={() => {
            setChangingPassword(false)
            detailsRef.current?.querySelector('summary')?.focus()
          }}
        />
      )}
    </>
  )
}
