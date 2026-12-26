import { describe, expect, it } from 'vitest'
import type { Settings } from '../../api/types'
import { AI_IMAGE_COMMAND_FIELDS, COMMAND_FIELDS, RUST_PLAYER_COMMAND_FIELDS } from '../../constants/commandAliases'
import { buildCommandPatch, buildForm, commandSettingsDiffer } from './commandsForm'

function baseSettings(commandAliases: Settings['command_aliases']): Settings {
  return {
    log_level: 'INFO',
    log_file_level: 'INFO',
    dynamic_monitor_interval: 60,
    dynamic_monitor_use_stagger: false,
    dynamic_enable_screenshot: false,
    dynamic_template_push: '',
    dynamic_template_pinned: '',
    dynamic_template_query_latest: '',
    dynamic_template_query_pinned: '',
    dynamic_template_extract: '',
    dynamic_template_extract_empty: '',
    dynamic_template_extract_failed: '',
    dynamic_template_extract_image_label: '',
    live_monitor_interval: 60,
    live_monitor_include_info: false,
    live_monitor_use_websocket: false,
    live_template_start: '',
    live_template_end: '',
    link_template_video: '',
    link_template_live: '',
    link_template_douyin: '',
    link_template_x: '',
    x_monitor_interval: 120,
    x_monitor_use_stagger: true,
    x_template_push: '',
    bilibili_cookie: { configured: false, preview: null },
    douyin_cookie: { configured: false, preview: null },
    x_api_bearer: { configured: false, preview: null },
    proxies: [],
    x_proxy_id: '',
    ai_image_openai_proxy_id: '',
    official_qq: {
      app_id: '',
      secret: { configured: false, preview: null },
      is_sandbox: false,
      use_websocket: false,
    },
    status_check_allowed_qq: [],
    nonebot_superusers: [],
    command_aliases: commandAliases,
    command_extra_prefixes: [],
    command_prefixes: [],
    link_parser_shared_media_dir: '',
    link_parser_shared_media_dir_default: '/root/.config/QQ/tmp',
    link_parser_shared_media_dir_resolved: '/root/.config/QQ/tmp',
  }
}

describe('buildForm', () => {
  it('falls back to factory defaults only when the entry is entirely missing', () => {
    const form = buildForm(baseSettings({}))
    for (const field of COMMAND_FIELDS) {
      expect(form[field.id]?.text).toBe(field.defaultTriggers.join('\n'))
      expect(form[field.id]?.enabled).toBe(true)
    }
  })

  it('preserves an intentionally empty trigger list instead of resetting to defaults', () => {
    // 回归测试：管理员禁用某条命令并清空其触发词（避免与别的命令冲突）后，
    // 表单不应把它渲染回出厂默认值——那样下次保存会把清空的触发词又写回去
    // （见 issue：Preserve intentionally empty trigger lists）。
    const status = COMMAND_FIELDS[0]!
    const form = buildForm(
      baseSettings({ [status.id]: { enabled: false, triggers: [] } }),
    )
    expect(form[status.id]).toEqual({ enabled: false, text: '' })
  })

  it('keeps a customized non-empty trigger list as-is', () => {
    const status = COMMAND_FIELDS[0]!
    const form = buildForm(
      baseSettings({ [status.id]: { enabled: true, triggers: ['自定义'] } }),
    )
    expect(form[status.id]).toEqual({ enabled: true, text: '自定义' })
  })
})

describe('buildCommandPatch', () => {
  const saved = {
    ...baseSettings({ status: { enabled: true, triggers: ['status'] } }),
    command_extra_prefixes: ['!', '.'],
  }

  it('keeps the switch, triggers and prefixes independent for two editors of the same snapshot', () => {
    const first = buildForm(saved)
    const second = buildForm(saved)
    first.status!.enabled = false
    second.status!.text = '新状态'
    second.live_status!.text = '直播中'
    expect(buildCommandPatch(saved, first, COMMAND_FIELDS, '!')).toEqual({
      command_aliases: { status: { enabled: false } },
      command_extra_prefixes: ['!'],
      command_expected: {
        command_aliases: { status: { enabled: true } },
        command_extra_prefixes: ['!', '.'],
      },
    })
    expect(buildCommandPatch(saved, second, COMMAND_FIELDS, '!\n.')).toEqual({
      command_aliases: { status: { triggers: ['新状态'] }, live_status: { triggers: ['直播中'] } },
      command_expected: {
        command_aliases: { status: { triggers: ['status'] }, live_status: { triggers: ['直播状态', '查直播', 'live'] } },
      },
    })
  })

  it('keeps explicit prefix clearing and ignores formatting-only edits', () => {
    const form = buildForm(saved)
    form.status!.text = '\n status \nstatus\n'
    expect(buildCommandPatch(saved, form, COMMAND_FIELDS, '  ')).toEqual({
      command_extra_prefixes: [],
      command_expected: { command_extra_prefixes: ['!', '.'] },
    })
    expect(buildCommandPatch(saved, form, COMMAND_FIELDS, ' ! \n.\n')).toMatchObject({ type: 'info' })
  })

  it('compares the committed values, and an uncertain reversal against the last attempted values', () => {
    const pending = {
      ...saved,
      command_saved: {
        command_aliases: { status: { enabled: true, triggers: ['stored'] } },
        command_extra_prefixes: ['?'],
      },
    }
    const form = buildForm(pending)
    form.status!.text = 'updated'
    const attempt = { command_aliases: { status: { triggers: ['updated'] } }, command_extra_prefixes: [] }
    const guarded = {
      ...attempt,
      command_expected: {
        command_aliases: { status: { triggers: ['stored'] } },
        command_extra_prefixes: ['?'],
      },
    }
    expect(buildCommandPatch(pending, form, COMMAND_FIELDS, '')).toEqual(guarded)
    expect(buildCommandPatch(pending, form, COMMAND_FIELDS, '', attempt)).toEqual(guarded)
    form.status!.text = 'stored'
    expect(buildCommandPatch(pending, form, COMMAND_FIELDS, '?', attempt)).toEqual({
      ...guarded.command_expected,
      command_expected: attempt,
    })
  })

  it('only sends the changed Rust command and uses the saved result as the next baseline', () => {
    const fields = RUST_PLAYER_COMMAND_FIELDS
    const form = buildForm(saved, fields)
    form.rust_player_bind!.enabled = false
    expect(buildCommandPatch(saved, form, fields)).toEqual({
      command_aliases: { rust_player_bind: { enabled: false } },
      command_expected: { command_aliases: { rust_player_bind: { enabled: true } } },
    })
    const updated = baseSettings({ rust_player_bind: { enabled: false, triggers: ['新绑定'] } })
    const next = buildForm(updated, fields)
    next.rust_player_bind!.text = ''
    expect(buildCommandPatch(updated, next, fields)).toEqual({
      command_aliases: { rust_player_bind: { triggers: [] } },
      command_expected: { command_aliases: { rust_player_bind: { triggers: ['新绑定'] } } },
    })
  })
})

it.each([
  { fields: COMMAND_FIELDS }, { fields: AI_IMAGE_COMMAND_FIELDS }, { fields: RUST_PLAYER_COMMAND_FIELDS },
])(
  'resends an explicit reversal after an uncertain write in the %j form', ({ fields }) => {
    const { id } = fields[0]!
    const effective = baseSettings({ [id]: { enabled: false, triggers: ['触发'] } })
    const prior = { command_aliases: { [id]: { enabled: true } } }
    const unchanged = buildForm(effective, fields)
    expect(buildCommandPatch(effective, unchanged, fields, undefined, prior)).toEqual({
      command_aliases: { [id]: { enabled: false } },
      command_expected: { command_aliases: { [id]: { enabled: true } } },
    })
    const afterRefresh = {
      ...effective,
      command_saved: {
        command_aliases: { [id]: { enabled: true, triggers: ['并发修改'] } },
        command_extra_prefixes: [],
      },
    }
    const loaded = buildForm(afterRefresh, fields)
    expect(loaded[id]).toEqual({ enabled: true, text: '并发修改' })
    expect(commandSettingsDiffer(afterRefresh, fields)).toBe(true)
    loaded[id]!.enabled = false
    expect(buildCommandPatch(afterRefresh, loaded, fields)).toEqual({
      command_aliases: { [id]: { enabled: false } },
      command_expected: { command_aliases: { [id]: { enabled: true } } },
    })
  },
)
