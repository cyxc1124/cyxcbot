import type { MonitorActionResult } from '../api/types'
import type { ToastType } from '../contexts/ToastContext'

export function monitorCheckToastType({ success, result }: MonitorActionResult): ToastType {
  if (result?.deferred_uids?.length || result?.deferred_usernames?.length) return 'info'
  return success ? 'success' : 'error'
}
