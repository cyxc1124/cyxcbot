import { QueryClientProvider } from '@tanstack/react-query'
import { useLayoutEffect, useMemo, useState } from 'react'
import { Outlet } from 'react-router-dom'
import { useAuth } from '../../contexts/AuthContext'
import { pushActionsFor } from '../../utils/pendingPushAction'
import { createPushClient, invalidatePush } from './queries'

// 查询缓存随推送页卸载，已提交的命令保留到收到回执或管理员核实为止。
export function PushQueryScope() {
  const [client] = useState(createPushClient)
  const { user } = useAuth()
  const actions = useMemo(() => user?.is_admin ? pushActionsFor(user) : null, [user])
  useLayoutEffect(() => actions?.watchInFlight(() => invalidatePush(client)), [actions, client])
  if (!actions) return null
  return <QueryClientProvider client={client}><Outlet context={actions} /></QueryClientProvider>
}
