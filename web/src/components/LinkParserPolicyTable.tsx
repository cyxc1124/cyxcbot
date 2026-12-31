import { useId } from 'react'
import { ConfirmButton } from './ConfirmButton'
import { ToggleSwitch } from './ToggleSwitch'
import type { LinkParserPolicyRow } from '../hooks/useLinkParserPolicies'

function PolicyToggleRow({
  checked,
  disabled,
  busy,
  onChange,
  label,
}: {
  checked: boolean
  disabled: boolean
  busy: boolean
  onChange: (checked: boolean) => void
  label: string
}) {
  const labelId = useId()
  return (
    <div className="relative inline-flex items-center gap-2">
      <span id={labelId} className="sr-only">{label}</span>
      <span
        className={`text-xs font-medium ${checked ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
      >
        {checked ? '已启用' : '已关闭'}
      </span>
      <ToggleSwitch checked={checked} disabled={disabled} busy={busy} onChange={onChange} ariaLabelledBy={labelId} />
    </div>
  )
}

export function GlobalPolicyHint({ scope }: { scope: 'group' | 'user' }) {
  return (
    <div className="space-y-1 text-xs leading-5 text-muted-foreground">
      <p>
        在下方为每个{scope === 'group' ? '群' : '好友'}单独开启视频、直播或动态链接解析；均可关闭。开启「发送视频」时会额外下载并回传视频文件（需同时开启视频链接）。文案可在「消息模板」中配置。
      </p>
      {scope === 'group' && (
        <p>
          仅显示已启用「群消息」的群；关闭群消息的群不会响应任何消息，也无法配置链接解析。
        </p>
      )}
      {scope === 'user' && (
        <p>
          仅显示已启用「好友消息」的好友；关闭好友消息的用户不会响应任何指令，也无法配置链接解析。
        </p>
      )}
    </div>
  )
}

interface LinkParserPolicyTableProps<T extends LinkParserPolicyRow> {
  items: T[]
  getItemId: (item: T) => string
  getDisplayName: (item: T) => string | null | undefined
  idColumnLabel: string
  nameColumnLabel: string
  savingIds: Set<string>
  togglingAll: boolean
  editable?: boolean
  onPatch: (
    id: string,
    patch: Partial<
      Pick<T, 'video_enabled' | 'live_enabled' | 'dynamic_enabled' | 'send_video_enabled'>
    >,
  ) => void
  onReset: (id: string) => void
}

export function LinkParserPolicyTable<T extends LinkParserPolicyRow>({
  items,
  getItemId,
  getDisplayName,
  idColumnLabel,
  nameColumnLabel,
  savingIds,
  togglingAll,
  editable = true,
  onPatch,
  onReset,
}: LinkParserPolicyTableProps<T>) {
  return (
    <div className="data-table-wrap">
      <table className="data-table min-w-[780px]">
        <thead className="data-table-head">
          <tr>
            <th className="px-4 py-2.5 font-medium">{nameColumnLabel}</th>
            <th className="px-3 py-2.5 font-medium">{idColumnLabel}</th>
            <th className="px-3 py-2.5 font-medium">视频链接</th>
            <th className="px-3 py-2.5 font-medium">发送视频</th>
            <th className="px-3 py-2.5 font-medium">直播链接</th>
            <th className="px-3 py-2.5 font-medium">动态链接</th>
            <th className="px-4 py-2.5 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {items.map((item) => {
            const itemId = getItemId(item)
            const displayName = getDisplayName(item)
            const saving = savingIds.has(itemId) || togglingAll
            const disabled = !(item.editable ?? editable)
            return (
              <tr key={itemId} className="transition-colors hover:bg-hover">
                <td className="px-4 py-3 font-medium text-foreground">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span>{displayName ?? '—'}</span>
                    <span className="badge-neutral text-[10px]">
                      {item.source === 'official' ? '官方 QQ' : 'OneBot'}
                      {disabled ? ' · 只读' : ''}
                    </span>
                  </div>
                </td>
                <td className="px-3 py-3 font-mono text-xs text-muted-foreground">{itemId}</td>
                <td className="px-3 py-3">
                  <PolicyToggleRow
                    label={`${itemId} 视频链接`}
                    checked={item.video_enabled}
                    disabled={disabled}
                    busy={saving}
                    onChange={(checked) =>
                      void onPatch(
                        itemId,
                        checked
                          ? { video_enabled: true }
                          : { video_enabled: false, send_video_enabled: false },
                      )
                    }
                  />
                </td>
                <td className="px-3 py-3">
                  <PolicyToggleRow
                    label={`${itemId} 发送视频`}
                    checked={item.send_video_enabled}
                    disabled={disabled}
                    busy={saving}
                    onChange={(checked) =>
                      void onPatch(
                        itemId,
                        checked
                          ? { send_video_enabled: true, video_enabled: true }
                          : { send_video_enabled: false },
                      )
                    }
                  />
                </td>
                <td className="px-3 py-3">
                  <PolicyToggleRow
                    label={`${itemId} 直播链接`}
                    checked={item.live_enabled}
                    disabled={disabled}
                    busy={saving}
                    onChange={(checked) => void onPatch(itemId, { live_enabled: checked })}
                  />
                </td>
                <td className="px-3 py-3">
                  <PolicyToggleRow
                    label={`${itemId} 动态链接`}
                    checked={item.dynamic_enabled}
                    disabled={disabled}
                    busy={saving}
                    onChange={(checked) =>
                      void onPatch(itemId, { dynamic_enabled: checked })
                    }
                  />
                </td>
                <td className="px-4 py-3 text-right">
                  <ConfirmButton
                    className={`btn-secondary btn-compact whitespace-nowrap${item.customized ? '' : ' invisible'}${!disabled && item.customized ? ' disabled:opacity-100' : ''}`}
                    aria-hidden={!item.customized}
                    aria-busy={saving || undefined}
                    disabled={saving || disabled || !item.customized}
                    dialogTitle="恢复 B 站链接解析默认设置"
                    message={
                      <span className="break-words">
                        {displayName && `${displayName} · `}{idColumnLabel} {itemId}
                        <br />
                        将清除此会话的自定义设置，关闭视频、直播、动态链接解析和发送视频。
                      </span>
                    }
                    confirmLabel="确认恢复"
                    onConfirm={() => onReset(itemId)}
                  >
                    恢复默认
                  </ConfirmButton>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
