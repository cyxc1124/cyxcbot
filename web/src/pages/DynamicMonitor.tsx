import { getDynamicMonitorStatus, triggerDynamicCheck } from '../api/client'
import { TargetMappingSection } from '../components/TargetMappingSection'
import { useMonitorActions } from '../hooks/useMonitorActions'

export function DynamicMonitorPage() {
  const actions = useMonitorActions(getDynamicMonitorStatus, triggerDynamicCheck)

  return (
    <TargetMappingSection
      type="dynamic"
      title="B 站动态订阅"
      description="管理 UP 主动态推送到 QQ 群与好友的订阅"
      {...actions}
    />
  )
}
