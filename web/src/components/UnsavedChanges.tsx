import { useCallback, useContext, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Outlet, useBlocker, type BlockerFunction } from 'react-router-dom'
import { DraftContext, type DiscardRequest, type DraftScope } from '../hooks/useConfirmDiscard'
import { ConfirmDialog } from './ConfirmDialog'

// 只登记哪些编辑区有改动，表单值（包括密钥）留在各自的组件中。
export function UnsavedChanges({ when, scope = 'page' }: { when: boolean; scope?: DraftScope }) {
  const context = useContext(DraftContext)
  useLayoutEffect(() => {
    if (when) return context?.register(scope)
  }, [context, scope, when])
  return null
}

function warnBeforeUnload(event: BeforeUnloadEvent) {
  event.preventDefault()
  event.returnValue = true
}

export function UnsavedChangesGuard() {
  const drafts = useRef(new Map<symbol, DraftScope>())
  const [pending, setPending] = useState<DiscardRequest | null>(null)
  const hasDraft = useCallback((scope?: DraftScope) => {
    const entries = drafts.current
    return scope ? Array.from(entries.values()).includes(scope) : entries.size > 0
  }, [])
  const context = useMemo(() => ({
    register(scope: DraftScope) {
      const key = Symbol()
      const entries = drafts.current
      entries.set(key, scope)
      if (entries.size === 1) window.addEventListener('beforeunload', warnBeforeUnload)
      return () => {
        entries.delete(key)
        if (entries.size === 0) window.removeEventListener('beforeunload', warnBeforeUnload)
      }
    },
    hasDraft,
    request(request: DiscardRequest) {
      if (hasDraft(request.scope)) {
        setPending(request)
      } else {
        request.action()
      }
    },
  }), [hasDraft])
  const shouldBlock = useCallback<BlockerFunction>(({ currentLocation, nextLocation }) =>
    drafts.current.size > 0 && (
      currentLocation.pathname !== nextLocation.pathname || currentLocation.search !== nextLocation.search
    ), [])
  const blocker = useBlocker(shouldBlock)
  const leaving = blocker.state === 'blocked'

  return (
    <DraftContext.Provider value={context}>
      <Outlet />
      <ConfirmDialog
        open={leaving || pending !== null}
        title="未保存的修改"
        message={leaving ? '离开此页将丢失尚未保存的修改。' : pending?.message}
        cancelLabel="继续编辑"
        confirmLabel={leaving ? '放弃修改并离开' : '放弃修改并继续'}
        onCancel={() => {
          setPending(null)
          if (leaving) blocker.reset()
        }}
        onConfirm={() => {
          setPending(null)
          if (leaving) blocker.proceed()
          else pending?.action()
        }}
      />
    </DraftContext.Provider>
  )
}
