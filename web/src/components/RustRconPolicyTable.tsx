import { ConfirmButton } from './ConfirmButton'
import { ToggleSwitch } from './ToggleSwitch'
import type { RustRconPolicyRow } from '../hooks/useRustRconPolicies'

function PolicyToggleRow({
  checked,
  disabled,
  onChange,
}: {
  checked: boolean
  disabled: boolean
  onChange: (checked: boolean) => void
}) {
  return (
    <div className="inline-flex items-center gap-2">
      <span
        className={`text-xs font-medium ${checked ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'}`}
      >
        {checked ? '已启用' : '已关闭'}
      </span>
      <ToggleSwitch immediate checked={checked} disabled={disabled} onChange={onChange} />
    </div>
  )
}

export function RustRconPolicyHint({ scope }: { scope: 'group' | 'user' }) {
  return (
    <div className="space-y-1 text-xs leading-5 text-muted-foreground">
      <p>
        在下方为每个{scope === 'group' ? '群' : '好友'}单独开启 Rust RCON 总开关；默认关闭。
        开启后可使用远控命令、签到、积分查询、商城与 SteamID 绑定等群管功能；关闭后相关指令将被静默忽略。
        服务器连接与触发词在「Rust 管理 → 远控与权限 → 服务器绑定」中配置。
      </p>
      {scope === 'group' && (
        <p>仅显示已启用「群消息」的群；关闭群消息的群不会响应任何消息，也无法配置远控。</p>
      )}
      {scope === 'user' && (
        <p>仅显示已启用「好友消息」的好友；关闭好友消息的用户不会响应任何指令，也无法配置远控。</p>
      )}
    </div>
  )
}

interface RustRconPolicyTableProps<T extends RustRconPolicyRow> {
  items: T[]
  getItemId: (item: T) => string
  getDisplayName: (item: T) => string | null | undefined
  idColumnLabel: string
  nameColumnLabel: string
  savingIds: Set<string>
  togglingAll: boolean
  editable?: boolean
  onPatch: (id: string, enabled: boolean) => void
  onReset: (id: string) => void
}

export function RustRconPolicyTable<T extends RustRconPolicyRow>({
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
}: RustRconPolicyTableProps<T>) {
  return (
    <div className="data-table-wrap">
      <table className="data-table min-w-[560px]">
        <thead className="data-table-head">
          <tr>
            <th className="px-4 py-2.5 font-medium">{nameColumnLabel}</th>
            <th className="px-3 py-2.5 font-medium">{idColumnLabel}</th>
            <th className="px-3 py-2.5 font-medium">Rust 远控</th>
            <th className="px-4 py-2.5 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {items.map((item) => {
            const itemId = getItemId(item)
            const displayName = getDisplayName(item)
            const saving = savingIds.has(itemId)
            const disabled = saving || togglingAll || !editable
            return (
              <tr key={itemId} className="transition-colors hover:bg-hover">
                <td className="px-4 py-3 font-medium text-foreground">
                  {displayName ?? '—'}
                  {saving && (
                    <span className="ml-2 text-[11px] font-normal text-muted-foreground">保存中…</span>
                  )}
                </td>
                <td className="px-3 py-3 font-mono text-xs text-muted-foreground">{itemId}</td>
                <td className="px-3 py-3">
                  <PolicyToggleRow
                    checked={item.enabled}
                    disabled={disabled}
                    onChange={(checked) => onPatch(itemId, checked)}
                  />
                </td>
                <td className="px-4 py-3 text-right">
                  <ConfirmButton
                    className="btn-secondary btn-compact"
                    disabled={disabled || !item.customized}
                    dialogTitle="恢复 Rust 远控默认权限"
                    message={
                      <span className="break-words">
                        {displayName && `${displayName} · `}{idColumnLabel} {itemId}
                        <br />
                        将移除此会话的自定义权限，立即关闭 Rust 远控。服务器绑定会保留。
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
