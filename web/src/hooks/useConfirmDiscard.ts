import { createContext, useContext } from 'react'

export type DraftScope = 'page' | 'cache-entry'
export type DiscardRequest = {
  action: () => void
  message: string
  scope?: DraftScope
}

export const DraftContext = createContext<{
  register: (scope: DraftScope) => () => void
  hasDraft: (scope?: DraftScope) => boolean
  request: (request: DiscardRequest) => void
} | null>(null)

/** 在异步检查结束后读取当前状态，避免沿用请求开始时的草稿状态。 */
export function useHasDraft(scope: DraftScope) {
  const context = useContext(DraftContext)
  return () => context?.hasDraft(scope) ?? false
}

export function useConfirmDiscard() {
  const context = useContext(DraftContext)
  return (request: DiscardRequest) => {
    if (context) context.request(request)
    else request.action()
  }
}
