import type { CommandAliasEntry, Settings, SettingsUpdate } from '../../api/types'
import {
  COMMAND_FIELDS,
  DEFAULT_EXTRA_PREFIXES,
  type CommandField,
  type CommandId,
} from '../../constants/commandAliases'

export type CommandFormValue = { enabled: boolean; text: string }
export type CommandForm = Partial<Record<CommandId, CommandFormValue>>

export function parseLines(text: string): string[] {
  const lines = text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  return [...new Set(lines)]
}

export function buildForm(
  settings: Settings | null,
  fields: readonly CommandField[] = COMMAND_FIELDS,
): CommandForm {
  const result: CommandForm = {}
  for (const field of fields) {
    const entry = (settings?.command_saved ?? settings)?.command_aliases?.[field.id]
    const triggers = entry ? entry.triggers : field.defaultTriggers
    result[field.id] = {
      enabled: entry?.enabled ?? true,
      text: triggers.join('\n'),
    }
  }
  return result
}

export function buildExtraPrefixesText(settings: Settings | null): string {
  return ((settings?.command_saved ?? settings)?.command_extra_prefixes ?? DEFAULT_EXTRA_PREFIXES).join('\n')
}

function changedLines(text: string, original: string): string[] | undefined {
  if (text === original) return
  const lines = parseLines(text)
  if (lines.join('\n') !== parseLines(original).join('\n')) return lines
}

export type CommandPatch = Pick<SettingsUpdate, 'command_aliases' | 'command_extra_prefixes'>

export function buildCommandPatch(
  saved: Settings,
  form: CommandForm,
  fields: readonly CommandField[],
  extraPrefixesText?: string,
  unconfirmed?: CommandPatch,
): CommandPatch | { type: 'info' | 'error'; message: string } {
  const baseline = buildForm(saved, fields)
  const patch: CommandPatch = {}
  for (const { id, label } of fields) {
    const value = form[id]
    const original = baseline[id]
    if (!value || !original) continue

    if (value.enabled && !value.text.trim()) {
      return { type: 'error', message: `「${label}」已启用但未填写触发词` }
    }
    // 开关和触发词可由不同管理员分别修改，未改动的字段留给服务端合并。
    const changes: Partial<CommandAliasEntry> = {}
    const prior = unconfirmed?.command_aliases?.[id]
    if (value.enabled !== original.enabled || prior?.enabled !== undefined) changes.enabled = value.enabled
    const triggers = changedLines(value.text, original.text)
    if (triggers || prior?.triggers) changes.triggers = triggers ?? parseLines(value.text)
    if (Object.keys(changes).length) {
      patch.command_aliases ??= {}
      patch.command_aliases[id] = changes
    }
  }
  if (extraPrefixesText !== undefined) {
    const prefixes = changedLines(extraPrefixesText, buildExtraPrefixesText(saved))
    if (prefixes || unconfirmed?.command_extra_prefixes) patch.command_extra_prefixes = prefixes ?? parseLines(extraPrefixesText)
  }
  if (!patch.command_aliases && !patch.command_extra_prefixes) {
    return { type: 'info', message: '命令设置没有变化' }
  }
  return patch
}


export function commandSettingsDiffer(settings: Settings | null, fields: readonly CommandField[], includePrefixes = false) {
  if (!settings?.command_saved) return false
  const committed = settings.command_saved
  return fields.some(({ id }) => {
    const saved = committed.command_aliases[id]
    const effective = settings.command_aliases[id]
    return saved?.enabled !== effective?.enabled || saved?.triggers.join('\n') !== effective?.triggers.join('\n')
  }) || (includePrefixes && committed.command_extra_prefixes.join('\n') !== settings.command_extra_prefixes.join('\n'))
}
