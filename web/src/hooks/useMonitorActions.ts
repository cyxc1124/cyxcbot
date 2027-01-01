import { useCallback, useEffect, useRef, useState } from 'react'
import type { MonitorActionResult, MonitorPollSchedule } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { monitorCheckToastType } from '../utils/monitorCheck'
import { useMountAsync } from './useMountAsync'

export function useMonitorActions(
  getStatus: (signal: AbortSignal) => Promise<{ poll_schedule: MonitorPollSchedule }>,
  triggerCheck: () => Promise<MonitorActionResult>,
) {
  const { showToast } = useToast()
  const [checking, setChecking] = useState(false)
  const [pollSchedule, setPollSchedule] = useState<MonitorPollSchedule | null>(null)
  const [failure, setFailure] = useState<{ completed?: string; message: string } | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const active = useRef<AbortController | null>(null)

  const refreshStatus = useCallback(async (completed?: string) => {
    // 写入后的调度状态不能复用写入前仍在途的读取。
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    try {
      const status = await getStatus(controller.signal)
      if (controller.signal.aborted) return false
      setPollSchedule(status.poll_schedule)
      setFailure(null)
      return true
    } catch (err) {
      if (!controller.signal.aborted) {
        setPollSchedule(null)
        const label = completed ? `${completed}，监控状态刷新失败` : '监控状态加载失败'
        setFailure({ completed, message: `${label}。${formatApiError(err, '请重试')}` })
      }
      return false
    } finally {
      if (!controller.signal.aborted) setRefreshing(false)
    }
  }, [getStatus])

  const loadStatus = useCallback(async () => { await refreshStatus() }, [refreshStatus])
  useMountAsync(loadStatus)
  useEffect(() => () => active.current?.abort(), [])

  const onCheck = async () => {
    setChecking(true)
    let result: MonitorActionResult
    try {
      result = await triggerCheck()
    } catch (err) {
      showToast('error', formatApiError(err, '操作失败'))
      return
    } finally {
      setChecking(false)
    }

    showToast(monitorCheckToastType(result), result.message)
    await refreshStatus(`检查结果「${result.message}」`)
  }

  return {
    checking, pollSchedule, onCheck, statusError: failure?.message ?? '',
    onTargetsChanged: refreshStatus,
    retryStatus: refreshing ? undefined : () => {
      setRefreshing(true)
      void refreshStatus(failure?.completed)
    },
  }
}
