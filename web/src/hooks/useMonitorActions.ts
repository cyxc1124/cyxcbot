import { useCallback, useEffect, useRef, useState } from 'react'
import type { MonitorActionResult, MonitorPollSchedule } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { monitorCheckToastType } from '../utils/monitorCheck'
import { useMountAsync } from './useMountAsync'

type StatusFailure = { completed?: string; checkRound?: number; detail: string }

export function useMonitorActions(
  getStatus: (signal: AbortSignal) => Promise<{ poll_schedule: MonitorPollSchedule }>,
  triggerCheck: () => Promise<MonitorActionResult>,
) {
  const { showToast } = useToast()
  const [checking, setChecking] = useState(false)
  const [checkRound, setCheckRound] = useState(0)
  const [pollSchedule, setPollSchedule] = useState<MonitorPollSchedule | null>(null)
  const [failure, setFailure] = useState<StatusFailure | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const active = useRef<AbortController | null>(null)

  const refreshStatus = useCallback(async (completed?: string, round?: number) => {
    // 写入后的调度状态不能复用写入前仍在途的读取。
    setRefreshing(true)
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
        setFailure({ completed, checkRound: round, detail: formatApiError(err, '请重试') })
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
    const round = checkRound + 1
    setCheckRound(round)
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
    await refreshStatus(`检查结果「${result.message}」`, round)
  }

  // 新检查即使被拒绝，也不能再展示上轮结果。订阅写入回执不属于检查轮次。
  const completed = failure?.checkRound === undefined || failure.checkRound === checkRound
    ? failure?.completed : undefined
  const label = completed ? `${completed}，监控状态刷新失败` : '监控状态加载失败'
  return {
    checking, pollSchedule, onCheck, statusError: failure ? `${label}。${failure.detail}` : '',
    onTargetsChanged: refreshStatus,
    retryStatus: refreshing ? undefined : () => {
      void refreshStatus(completed, failure?.checkRound)
    },
  }
}
