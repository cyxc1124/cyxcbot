import { QueryClientProvider } from '@tanstack/react-query'
import { useState } from 'react'
import { Outlet } from 'react-router-dom'
import { createPushClient } from './queries'
import type { PendingPushAction } from './usePushAction'

// The client and its cache live only inside the authenticated admin route.
export function PushQueryScope() {
  const [client] = useState(createPushClient)
  const action = useState<PendingPushAction | null>(null)
  return <QueryClientProvider client={client}><Outlet context={action} /></QueryClientProvider>
}
