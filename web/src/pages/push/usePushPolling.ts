import { useEffect, useRef, useState } from 'react'
import { getRunningPushBatches } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { formatApiError } from '../../utils/apiError'

// 页面摘要或最近批次可能比运行列表更新。
type ReadPage = (signal: AbortSignal) => Promise<boolean | void>
type PageState = 'running' | 'idle' | 'failed'

const ACTIVE_DELAY = 2000
const IDLE_DELAY = 10000

export function usePushPolling(readPage: ReadPage, fallback: string) {
  const [runningBatches, setRunningBatches] = useState<PushBatch[]>([])
  const [result, setResult] = useState<{ query: ReadPage; hasPage: boolean; error: string }>()
  const active = useRef<{ refresh: () => Promise<void>; stop: () => void } | null>(null)
  const writes = useRef(0)

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let request: AbortController | null = null
    let page: AbortController | null = null
    const stop = () => {
      clearTimeout(timer)
      request?.abort()
      request = null
      page?.abort()
      page = null
    }
    const showError = (error: string) => {
      setResult((prev) => ({
        query: readPage,
        hasPage: prev?.query === readPage && prev.hasPage,
        error,
      }))
    }
    const loadPage = async (): Promise<PageState> => {
      const controller = new AbortController()
      page = controller
      try {
        const running = await readPage(controller.signal)
        if (!controller.signal.aborted) setResult({ query: readPage, hasPage: true, error: '' })
        return running ? 'running' : 'idle'
      } catch (err) {
        if (!controller.signal.aborted) {
          // 页面内的 Promise.all 首次失败时，取消尚未返回的其他读取。
          controller.abort()
          showError(formatApiError(err, fallback))
        }
        return 'failed'
      } finally {
        if (page === controller) page = null
      }
    }
    const poll = async (canRetry = true, idleRound = 0) => {
      if (writes.current) return
      const current = new AbortController()
      request = current
      // 通常只需在批次查询后读一次页面。分页较慢时让列表先显示。
      let earlyPage: Promise<PageState> | undefined
      if (!idleRound && !page) timer = setTimeout(() => { earlyPage = loadPage() }, 150)
      let batches: PushBatch[] | undefined
      let batchError = ''
      try {
        batches = await getRunningPushBatches(current.signal)
      } catch (err) {
        batchError = formatApiError(err, '加载运行批次失败')
      }
      if (request !== current) return
      clearTimeout(timer)
      if (batches) setRunningBatches(batches)
      // 空闲时仅查批次，每三次同步一次页面，补上两次检查之间已结束的批次。
      if (batches?.length === 0 && idleRound > 0 && idleRound < 3) {
        timer = setTimeout(() => void poll(true, idleRound + 1), IDLE_DELAY)
        return
      }
      if (batches?.length) {
        // 上一轮页面读取尚未完成时，继续核实批次，不重复请求设置和列表。
        timer = setTimeout(poll, ACTIVE_DELAY)
        if (page && !earlyPage) return
      } else {
        // 末批刚结束时，提前发出的页面读取即使晚返回也可能是旧快照。
        if (batches) earlyPage = undefined
        if (!earlyPage) page?.abort()
      }
      const state = await (earlyPage ?? loadPage())
      if (request !== current) return
      if (state !== 'failed' && batchError) showError(batchError)
      if (batches?.length) return
      if (state === 'running' || (canRetry && (state === 'failed' || !batches))) {
        timer = setTimeout(() => void poll(false), ACTIVE_DELAY)
      } else {
        timer = setTimeout(() => void poll(true, 1), IDLE_DELAY)
      }
    }
    const refresh = () => {
      stop()
      return poll()
    }
    active.current = { refresh, stop }
    void poll()
    return () => {
      active.current = null
      stop()
    }
  }, [readPage, fallback])

  function beginWrite() {
    writes.current += 1
    active.current?.stop()
  }

  async function finishWrite(batch?: PushBatch | null) {
    writes.current -= 1
    if (!active.current) return
    if (batch) {
      setRunningBatches((prev) => {
        const rest = prev.filter((b) => b.id !== batch.id)
        return batch.status === 'running' ? [batch, ...rest] : rest
      })
    }
    // 中止期间可能已切换筛选条件，始终刷新当前页面。
    if (!writes.current) await active.current.refresh()
  }

  return {
    runningBatches, beginWrite, finishWrite,
    refresh: () => active.current?.refresh(),
    hasPage: result?.query === readPage && result.hasPage,
    loading: result?.query !== readPage,
    error: result?.query === readPage ? result.error : '',
  }
}
