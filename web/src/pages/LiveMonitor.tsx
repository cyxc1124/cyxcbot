import { getLiveMonitorStatus, triggerLiveCheck } from '../api/client'
import { TargetMappingSection } from '../components/TargetMappingSection'
import { useMonitorActions } from '../hooks/useMonitorActions'

export function LiveMonitorPage() {
  const actions = useMonitorActions(getLiveMonitorStatus, triggerLiveCheck)

  return (
    <TargetMappingSection
      type="live"
      title="B 站直播订阅"
      description="管理 B 站直播间开播通知推送到 QQ 群与好友的订阅"
      {...actions}
    />
  )
}
