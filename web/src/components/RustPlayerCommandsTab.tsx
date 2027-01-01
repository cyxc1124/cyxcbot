import { SaveActions } from './SaveActions'
import { CommandAliasCard } from './CommandAliasCard'
import { UnsavedChanges } from './UnsavedChanges'
import { LoadErrorBanner } from './LoadErrorBanner'
import { PageLoading } from './LoadingSpinner'
import {
  RUST_PLAYER_COMMAND_FIELDS,
  type RustPlayerCommandId,
} from '../constants/commandAliases'
import { useRustPlayerCommands } from '../hooks/useRustPlayerCommands'

export function RustPlayerCommandsTab() {
  const { form, dirty, saveError, discard, loading, error, saving, retryLoad, updateField, handleReset, handleSubmit } =
    useRustPlayerCommands()

  if (loading) return <PageLoading />
  if (error) return <LoadErrorBanner message={error} onRetry={retryLoad} />

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <UnsavedChanges when={dirty} />
      <p className="text-xs leading-5 text-muted-foreground">
        自定义 Rust 群管相关命令的触发词，保存后立即生效。关闭后该命令不再响应；已填写的触发词会保留，方便随时重新启用。触发词会与 RCON
        绑定及全局命令做冲突检测。
      </p>

      <div className="space-y-3.5">
        {RUST_PLAYER_COMMAND_FIELDS.map((field) => {
          const value = form[field.id]
          if (!value) return null
          return (
            <CommandAliasCard
              key={field.id}
              field={field}
              value={value}
              disabled={saving}
              onToggle={(enabled) => updateField(field.id as RustPlayerCommandId, { enabled })}
              onTextChange={(text) => updateField(field.id as RustPlayerCommandId, { text })}
              onReset={() => handleReset(field.id as RustPlayerCommandId)}
            />
          )
        })}
      </div>

      <SaveActions sticky dirty={dirty} busy={saving} error={saveError} onDiscard={discard}>
        <button type="submit" className="settings-save" disabled={saving || !dirty}>
          {saving ? '保存中…' : '保存群管命令'}
        </button>
      </SaveActions>
    </form>
  )
}
