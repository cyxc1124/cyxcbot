import type { CommandAliasEntry, CommandSettingsPatch, Settings } from '../../api/types'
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

export type CommandRequest = CommandSettingsPatch & { command_expected: CommandSettingsPatch }

// An explicit change after an uncertain write may be reversing that write.
// A retry of the same value still compares against the original baseline.
function expectedLines(original: string[], prior: string[] | undefined, desired: string[]) {
  return prior && prior.join('\n') !== desired.join('\n') ? prior : original
}

export function buildCommandPatch(
  saved: Settings,
  form: CommandForm,
  fields: readonly CommandField[],
  extraPrefixesText?: string,
  unconfirmed?: CommandSettingsPatch,
): CommandRequest | { type: 'info' | 'error'; message: string } {
  const baseline = buildForm(saved, fields)
  const stored = saved.command_saved ?? saved
  const patch: CommandSettingsPatch = {}
  const expected: CommandSettingsPatch = {}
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
    const basis: Partial<CommandAliasEntry> = {}
    if (value.enabled !== original.enabled || prior?.enabled !== undefined) {
      changes.enabled = value.enabled
      basis.enabled = prior?.enabled !== undefined && prior.enabled !== value.enabled ? prior.enabled : original.enabled
    }
    const triggers = changedLines(value.text, original.text)
    if (triggers || prior?.triggers) {
      changes.triggers = triggers ?? parseLines(value.text)
      basis.triggers = expectedLines(
        stored.command_aliases[id]?.triggers ?? parseLines(original.text),
        prior?.triggers,
        changes.triggers,
      )
    }
    if (Object.keys(changes).length) {
      patch.command_aliases ??= {}
      expected.command_aliases ??= {}
      patch.command_aliases[id] = changes
      expected.command_aliases[id] = basis
    }
  }
  if (extraPrefixesText !== undefined) {
    const prefixes = changedLines(extraPrefixesText, buildExtraPrefixesText(saved))
    if (prefixes || unconfirmed?.command_extra_prefixes) {
      patch.command_extra_prefixes = prefixes ?? parseLines(extraPrefixesText)
      expected.command_extra_prefixes = expectedLines(
        stored.command_extra_prefixes ?? DEFAULT_EXTRA_PREFIXES,
        unconfirmed?.command_extra_prefixes,
        patch.command_extra_prefixes,
      )
    }
  }
  if (!patch.command_aliases && !patch.command_extra_prefixes) {
    return { type: 'info', message: '命令设置没有变化' }
  }
  return { ...patch, command_expected: expected }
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
