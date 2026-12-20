import { useEffect, useRef, useState } from 'react'
import { getRunningPushBatches } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { formatApiError } from '../../utils/apiError'

type ReadPage = (signal: AbortSignal) => Promise<void>

export function usePushPolling(readPage: ReadPage, fallback: string) {
  const [runningBatches, setRunningBatches] = useState<PushBatch[]>([])
  const [result, setResult] = useState<{ query: ReadPage; hasPage: boolean; error: string }>()
  const active = useRef<{ refresh: () => Promise<void>; stop: () => void } | null>(null)
  const writes = useRef(0)

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let request: AbortController | null = null
    const stop = () => {
      clearTimeout(timer)
      request?.abort()
      request = null
    }
    const refresh = async () => {
      if (request || writes.current) return
      clearTimeout(timer)
      request = new AbortController()
      const { signal } = request
      const [batches, page] = await Promise.allSettled([
        getRunningPushBatches(signal),
        readPage(signal),
      ])
      if (signal.aborted) return
      request = null
      if (batches.status === 'fulfilled') setRunningBatches(batches.value)
      const error = page.status === 'rejected'
        ? formatApiError(page.reason, fallback)
        : batches.status === 'rejected' ? formatApiError(batches.reason, '加载运行批次失败') : ''
      setResult((prev) => ({
        query: readPage,
        hasPage: page.status === 'fulfilled' || (prev?.query === readPage && prev.hasPage),
        error,
      }))

      // 取完所有批次分页后再计时，避免慢请求反复被下一轮作废。
      if (batches.status === 'rejected' || batches.value.length) {
        timer = setTimeout(refresh, 2000)
      }
    }
    active.current = { refresh, stop }
    void refresh()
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
