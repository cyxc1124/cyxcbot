import { ConfirmButton } from './ConfirmButton'
import { ToggleSwitch } from './ToggleSwitch'
import type { CommandField } from '../constants/commandAliases'
import type { CommandFormValue } from '../pages/settings/commandsForm'

export function CommandAliasCard({
  field,
  value,
  disabled,
  onToggle,
  onTextChange,
  onReset,
}: {
  field: CommandField
  value: CommandFormValue
  disabled: boolean
  onToggle: (enabled: boolean) => void
  onTextChange: (text: string) => void
  onReset: () => void
}) {
  return (
    <div className="card space-y-3.5">
      <div className="flex items-start justify-between gap-4 border-b border-border pb-3">
        <div className="min-w-0">
          <h3 className="section-title">{field.label}</h3>
          <p className="mt-0.5 text-xs leading-5 text-muted-foreground">{field.description}</p>
          {field.hint && <p className="mt-1 text-xs text-muted-foreground">{field.hint}</p>}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <span
            className={`text-xs font-medium ${
              value.enabled ? 'text-[var(--status-success-fg)]' : 'text-muted-foreground'
            }`}
          >
            {value.enabled ? '已启用' : '已关闭'}
          </span>
          <ToggleSwitch checked={value.enabled} disabled={disabled} onChange={onToggle} />
        </div>
      </div>

      <div>
        <div className="mb-1.5 flex items-center justify-between gap-2">
          <label className="label mb-0 text-xs text-muted-foreground" htmlFor={`command-${field.id}`}>
            触发词（每行一个）
          </label>
          <ConfirmButton
            className="link-inline text-xs disabled:opacity-50"
            disabled={disabled}
            dialogTitle="恢复默认命令"
            message={`将启用「${field.label}」并用默认触发词替换当前输入。保存设置后生效。`}
            confirmLabel="确认恢复"
            onConfirm={onReset}
          >
            恢复默认
          </ConfirmButton>
        </div>
        <textarea
          id={`command-${field.id}`}
          className="input min-h-24 font-mono text-[13px] leading-6"
          placeholder={field.defaultTriggers.join('\n')}
          value={value.text}
          disabled={disabled}
          onChange={(e) => onTextChange(e.target.value)}
        />
      </div>
    </div>
  )
}
