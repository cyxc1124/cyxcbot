import { getXMonitorStatus, triggerXCheck } from '../api/client'
import { TargetMappingSection } from '../components/TargetMappingSection'
import { useMonitorActions } from '../hooks/useMonitorActions'

export function XMonitorPage() {
  const actions = useMonitorActions(getXMonitorStatus, triggerXCheck)

  return (
    <TargetMappingSection
      type="x"
      title="X 推文订阅"
      description="管理 X 博主推文推送到 QQ 群与好友的订阅"
      {...actions}
    />
  )
}
