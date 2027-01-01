import { createContext, useContext } from 'react'

export type DraftScope = 'page' | 'cache-entry'
export type DiscardRequest = {
  action: () => void
  message: string
  scope?: DraftScope
}

export const DraftContext = createContext<{
  register: (scope: DraftScope) => () => void
  request: (request: DiscardRequest) => void
} | null>(null)

export function useConfirmDiscard() {
  const context = useContext(DraftContext)
  return (request: DiscardRequest) => {
    if (context) context.request(request)
    else request.action()
  }
}
