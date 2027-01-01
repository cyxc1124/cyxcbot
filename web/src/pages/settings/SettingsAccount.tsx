import { useCallback, useState } from 'react'
import { getBilibiliAccounts, removeBilibiliAccount, testBilibiliAccount } from '../../api/client'
import type { BilibiliAccount, BilibiliConnectionStatus } from '../../api/types'
import { BilibiliAccountInfo } from '../../components/BilibiliAccountInfo'
import { BilibiliQrLogin } from '../../components/BilibiliQrLogin'
import { ConfirmDialog } from '../../components/ConfirmDialog'
import { LoadErrorBanner } from '../../components/LoadErrorBanner'
import { useToast } from '../../contexts/ToastContext'
import { useMountAsync } from '../../hooks/useMountAsync'
import { useSettingsForm } from './SettingsContext'

export function SettingsAccountPage() {
  const { showToast } = useToast()
  const { settings, formDisabled, load, loggingOut, setShowLogoutConfirm } = useSettingsForm()
  // 保持 accounts 为首个 useState，与 SettingsAccount.test.tsx 断言顺序一致
  const [accounts, setAccounts] = useState<BilibiliAccount[] | null>(null)
  const unreadable = settings?.bilibili_cookie?.unreadable
  const [error, setError] = useState('')
  const [busyUid, setBusyUid] = useState<string | null>(null)
  const [pendingRemove, setPendingRemove] = useState<BilibiliAccount | null>(null)
  const [statuses, setStatuses] = useState<Record<string, BilibiliConnectionStatus>>({})

  const loadAccounts = useCallback(async () => {
    try {
      setAccounts(await getBilibiliAccounts())
      setStatuses({})
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载账号失败')
    }
  }, [])

  useMountAsync(useCallback(() => {
    if (settings) return loadAccounts()
  }, [settings, loadAccounts]))

  const verify = async (uid: string) => {
    setBusyUid(uid)
    try {
      const status = await testBilibiliAccount(uid)
      setStatuses((current) => ({ ...current, [uid]: status }))
    } catch (err) {
      showToast('error', err instanceof Error ? err.message : '验证失败')
    } finally {
      setBusyUid(null)
    }
  }

  const remove = async () => {
    if (!pendingRemove) return
    setBusyUid(pendingRemove.uid)
    try {
      const result = await removeBilibiliAccount(pendingRemove.uid)
      setPendingRemove(null)
      showToast('success', result.message)
      await load()
    } catch (err) {
      showToast('error', err instanceof Error ? err.message : '移除失败')
    } finally {
      setBusyUid(null)
    }
  }

  return (
    <div className="space-y-4">
      <div className="card space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border pb-3.5">
          <div>
            <h3 className="section-title">B 站账号</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              可扫码添加多个账号，HTTP 查询请求按账号轮换。同一 UID 重新登录会更新凭据，其他账号保留。
              截图与弹幕连接使用列表首账号。轮换不能保证避免风控，请保持合理的监控间隔。
            </p>
          </div>
          {!unreadable && settings?.bilibili_cookie?.configured && (
            <button
              type="button"
              className="btn-secondary btn-compact shrink-0 text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
              disabled={loggingOut || busyUid !== null}
              onClick={() => setShowLogoutConfirm(true)}
            >
              移除全部账号
            </button>
          )}
        </div>

        {error && <LoadErrorBanner message={error} onRetry={() => void loadAccounts()} />}

        {unreadable ? (
          <p role="alert" className="text-sm text-[var(--status-warning-fg)]">
            已保存的 B 站账号无法解密或读取，已暂停扫码和移除操作。请核对原 WEB_SECRET_KEY 并重启，原记录未修改。
          </p>
        ) : accounts === null ? (
          <p className="py-4 text-sm text-muted-foreground" role="status">正在加载账号…</p>
        ) : accounts.length === 0 ? (
          <p className="rounded-[10px] border border-dashed border-border py-6 text-center text-sm text-muted-foreground">
            尚未添加 B 站账号
          </p>
        ) : (
          <div className="space-y-3">
            <p className="text-xs font-medium text-muted-foreground">
              已保存 {accounts.length} 个账号，均参与请求轮换
            </p>
            <div className="grid gap-3 md:grid-cols-2">
              {accounts.map((account, index) => (
                <div key={account.uid} className="record-card flex flex-col justify-between gap-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <h4 className="break-words text-sm font-semibold text-foreground">
                          {account.username || 'B 站账号'}
                        </h4>
                        {index === 0 && <span className="badge-neutral text-[11px]">截图 / 弹幕账号</span>}
                      </div>
                      <p className="mt-0.5 break-all font-mono text-xs text-muted-foreground">
                        UID {account.uid}
                      </p>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      <button
                        type="button"
                        className="btn-secondary btn-compact"
                        disabled={busyUid !== null || loggingOut}
                        aria-label={`验证账号 ${account.uid}`}
                        onClick={() => void verify(account.uid)}
                      >
                        {busyUid === account.uid ? '处理中…' : '验证登录'}
                      </button>
                      <button
                        type="button"
                        className="btn-secondary btn-compact text-[var(--status-danger-fg)] hover:bg-[var(--status-danger-bg)] hover:text-[var(--status-danger-fg)]"
                        disabled={busyUid !== null || loggingOut}
                        aria-label={`移除账号 ${account.uid}`}
                        onClick={() => setPendingRemove(account)}
                      >
                        移除
                      </button>
                    </div>
                  </div>
                  {statuses[account.uid] && <BilibiliAccountInfo account={statuses[account.uid]} />}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {!formDisabled && !unreadable && (
        <BilibiliQrLogin
          onSuccess={() => {
            showToast('success', 'B 站账号已保存')
            void load()
          }}
          onError={(msg) => showToast('error', msg)}
        />
      )}

      <ConfirmDialog
        open={!unreadable && pendingRemove !== null}
        title="移除 B 站账号"
        message={`确定移除 ${pendingRemove?.username || pendingRemove?.uid}？其余账号继续参与请求轮换。`}
        confirmLabel="移除账号"
        loading={busyUid !== null}
        onCancel={() => { if (busyUid === null) setPendingRemove(null) }}
        onConfirm={() => void remove()}
      />
    </div>
  )
}
