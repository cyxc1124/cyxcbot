import type { CommandAliasEntry, Settings } from '../../api/types'
import {
  COMMAND_FIELDS,
  DEFAULT_EXTRA_PREFIXES,
  type CommandField,
  type CommandId,
} from '../../constants/commandAliases'

export type CommandFormValue = { enabled: boolean; text: string }
export type CommandForm = Partial<Record<CommandId, CommandFormValue>>

export function commandChanges(form: CommandForm, saved: CommandForm | null) {
  const changes: Record<string, Partial<CommandAliasEntry>> = {}
  if (!saved) return changes
  for (const id of Object.keys(form) as CommandId[]) {
    const value = form[id]
    const original = saved[id]
    if (!value || !original) continue
    const patch: Partial<CommandAliasEntry> = {}
    if (value.enabled !== original.enabled) patch.enabled = value.enabled
    const triggers = parseLines(value.text)
    if (triggers.join('\n') !== original.text) patch.triggers = triggers
    if (Object.keys(patch).length) changes[id] = patch
  }
  return changes
}

export function commandsChanged(form: CommandForm, saved: CommandForm): boolean {
  return Object.keys(commandChanges(form, saved)).length > 0
}

export function parseLines(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
}

export function buildForm(
  settings: Settings | null,
  fields: readonly CommandField[] = COMMAND_FIELDS,
): CommandForm {
  const result: CommandForm = {}
  for (const field of fields) {
    const entry = settings?.command_aliases?.[field.id]
    const triggers = entry ? entry.triggers : field.defaultTriggers
    result[field.id] = {
      enabled: entry?.enabled ?? true,
      text: triggers.join('\n'),
    }
  }
  return result
}

export function buildExtraPrefixesText(settings: Settings | null): string {
  return (settings?.command_extra_prefixes ?? DEFAULT_EXTRA_PREFIXES).join('\n')
}
