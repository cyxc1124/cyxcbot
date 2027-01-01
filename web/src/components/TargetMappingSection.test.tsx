import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DynamicTarget, XTarget } from '../api/types'
import { useTargetMappings } from '../hooks/useTargetMappings'
import { TargetMappingSection } from './TargetMappingSection'
import { targetTypeMeta } from './targetMapping/types'

vi.mock('../hooks/useTargetMappings', () => ({
  useTargetMappings: vi.fn(),
}))

const sampleTarget: DynamicTarget = {
  id: 1,
  uid: '12608342',
  name: '嘉穗Miho',
  enabled: true,
  at_all: false,
  group_ids: ['1001', '1002'],
  user_ids: ['2001'],
  created_at: '2026-12-01T08:00:00Z',
  updated_at: '2026-12-01T08:00:00.123456Z',
}

const sampleXTarget: XTarget = {
  id: 2,
  username: 'elonmusk',
  name: 'Elon Musk',
  x_user_id: '44196397',
  enabled: false,
  at_all: true,
  group_ids: ['1001'],
  user_ids: [],
  created_at: '2026-12-02T08:00:00Z',
  updated_at: '2026-12-02T09:00:00Z',
}

function makeHookState(overrides: Partial<ReturnType<typeof useTargetMappings>> = {}): ReturnType<typeof useTargetMappings> {
  return {
    type: 'dynamic',
    groups: [{ group_id: '1001', group_name: '测试群', member_count: 100 }],
    friends: [{ user_id: '2001', nickname: '好友A' }],
    targets: [sampleTarget],
    loading: false,
    error: '',
    retryLoad: vi.fn(),
    selectedId: null,
    selectedTarget: null,
    showForm: false,
    dirty: false,
    saveError: '',
    discard: vi.fn(),
    conflict: null,
    reviewConflict: vi.fn(),
    keepDraft: vi.fn(),
    reloadEdit: vi.fn(),
    editingId: null,
    form: { id: '', name: '', enabled: true, at_all: false, group_ids: [], user_ids: [] },
    setForm: vi.fn(),
    editOriginalId: '',
    saving: false,
    pendingWrites: new Map(),
    idLabel: 'UP 主 UID',
    targetLabel: 'UP 主',
    nameSource: 'B 站',
    openCreate: vi.fn(),
    openEdit: vi.fn(),
    selectTarget: vi.fn(),
    clearSelection: vi.fn(),
    resetForm: vi.fn(),
    handleSubmit: vi.fn(),
    pendingDelete: null,
    requestDelete: vi.fn(),
    cancelDelete: vi.fn(),
    handleDelete: vi.fn(),
    toggleEnabled: vi.fn(),
    toggleAtAll: vi.fn(),
    refreshProfile: vi.fn(),
    ...overrides,
  }
}

describe('TargetMappingSection subscription list and split detail', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders the dynamic table with detailed badges and keeps switches in details', () => {
    vi.mocked(useTargetMappings).mockReturnValue(makeHookState())
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="dynamic"
          title="动态订阅"
          description="监控 B 站 UP 主动态更新"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )

    const table = html.match(/<table class="data-table">[\s\S]*?<\/table>/)?.[0] ?? ''
    expect(table).toContain('推送目标')
    expect(table).toContain('@全体')
    expect(table).toContain('状态')
    expect(table).toContain('创建时间')
    expect(table).toContain('操作')
    expect(table).toContain('嘉穗Miho')
    expect(table).toContain('12608342')
    expect(table).toContain('2 个群')
    expect(table).toContain('1 个好友')
    expect(table).toContain('不@全体')
    expect(table).toContain('已启用')
    expect(table).toContain('详情')
    expect(table).toContain('编辑')

    expect(table).not.toContain('role="switch"')
    expect(html).not.toContain('<dialog')
    // Must keep mobile card container and status filter bar
    expect(html).toContain('md:hidden')
    expect(html).toContain('aria-label="状态筛选"')
    expect(html).toContain('搜索名称或 UP 主 UID')
    // Individual targets have no per-target check time.
    expect(html).not.toContain('最近检查')
    expect(html).not.toContain('版本冲突')
  })

  it.each([
    ['dynamic', sampleTarget, 'UP 主 UID 12608342', '2 个群和 1 个好友'],
    ['live', { ...sampleTarget, room_id: '79801' }, '直播间房间号 79801', '2 个群和 1 个好友'],
    ['x', sampleXTarget, 'X 用户名 elonmusk', '1 个群'],
  ] as const)('identifies the %s subscription in both lists and the delete dialog', (type, target, identity, recipients) => {
    vi.mocked(useTargetMappings).mockReturnValue(
      makeHookState({
        type,
        ...targetTypeMeta(type),
        targets: [target],
        pendingDelete: { target, error: '订阅已变更，请刷新后重试' },
      }),
    )
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type={type}
          title="订阅"
          description="管理推送目标"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )
    const deleteLabel = `aria-label="删除订阅，${identity}"`
    expect(html.match(/<table\b[\s\S]*?<\/table>/)?.[0]).toContain(deleteLabel)
    expect(html.match(/<ul\b[\s\S]*?<\/ul>/)?.[0]).toContain(deleteLabel)
    const dialog = html.match(/<dialog\b[\s\S]*?<\/dialog>/)?.[0] ?? ''
    expect(dialog).toContain(target.name)
    expect(dialog).toContain(identity)
    expect(dialog).toContain(recipients)
    expect(dialog).toContain('取消')
    expect(dialog).toContain('确认删除')
    expect(dialog).toContain('订阅已变更，请刷新后重试')
  })

  it('displays X user identity and read-only @全体 / 已禁用 badges clearly in the desktop table', () => {
    vi.mocked(useTargetMappings).mockReturnValue(
      makeHookState({
        type: 'x',
        targets: [sampleXTarget],
        idLabel: 'X 用户名',
        targetLabel: 'X 博主',
        nameSource: 'X',
      }),
    )
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="x"
          title="推文订阅"
          description="监控 X 博主推文"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )

    const table = html.match(/<table class="data-table">[\s\S]*?<\/table>/)?.[0] ?? ''
    expect(table).toContain('Elon Musk')
    expect(table).toContain('elonmusk')
    expect(table).toContain('ID 44196397')
    expect(table).toContain('badge-info')
    expect(table).toContain('已禁用')
    expect(table).not.toContain('role="switch"')
    expect(table).toContain('>删除</button>')
  })

  it('keeps single-target switches, delete, and back-to-list navigation inside TargetDetail when selected', () => {
    vi.mocked(useTargetMappings).mockReturnValue(
      makeHookState({
        selectedId: sampleTarget.id,
        selectedTarget: sampleTarget,
      }),
    )
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="dynamic"
          title="动态订阅"
          description="监控 B 站 UP 主动态更新"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )

    expect(html).not.toContain('class="data-table"')
    expect(html).toContain('aria-label="订阅详情"')
    expect(html).toContain('← 返回列表')
    expect(html).toContain('role="switch"')
    expect(html).toContain('>删除</button>')
    expect(html).not.toContain('删除订阅，UP 主 UID')
    expect(html).toContain('推送群组')
    expect(html).toContain('推送好友')
    expect(html).toContain('测试群')
    expect(html).toContain('好友A')
  })

  it.each([
    { stage: 'submitting', saving: true, showForm: true },
    { stage: 'failed', saving: false, showForm: true },
    { stage: 'saved', saving: false, showForm: false },
  ])('protects the editor controls while saving and unlocks them afterwards ($stage)', ({ saving, showForm }) => {
    vi.mocked(useTargetMappings).mockReturnValue(makeHookState({
      selectedId: sampleTarget.id, selectedTarget: sampleTarget,
      editingId: showForm ? sampleTarget.id : null,
      targets: [sampleTarget, { ...sampleTarget, id: 2, name: '其他订阅' }],
      saving, showForm, dirty: showForm,
    }))
    const html = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="dynamic" title="动态订阅" description="监控 B 站 UP 主动态更新"
          pollSchedule={null} checking={false} onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )
    const buttons = html.match(/<button\b[\s\S]*?<\/button>/g) ?? []
    for (const label of ['添加订阅', '其他订阅', ...(showForm ? ['取消', saving ? '保存中…' : '保存'] : ['编辑'])]) {
      const control = buttons.find((button) => button.includes(label))
      expect(control, label).toBeDefined()
      expect(control?.includes('disabled=""'), label).toBe(saving)
    }
    if (showForm) {
      expect(html.match(/<input[^>]*id="subscription-target-id"[^>]*>/)?.[0].includes('disabled=""')).toBe(saving)
    }
  })

  it('renders edit form cleanly alongside target list and omits empty side list when creating first target', () => {
    vi.mocked(useTargetMappings).mockReturnValue(
      makeHookState({
        selectedId: sampleTarget.id,
        selectedTarget: sampleTarget,
        showForm: true,
        editingId: sampleTarget.id,
        form: {
          id: sampleTarget.uid,
          name: sampleTarget.name ?? '',
          enabled: true,
          at_all: false,
          group_ids: sampleTarget.group_ids,
          user_ids: sampleTarget.user_ids,
        },
      }),
    )
    const editHtml = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="dynamic"
          title="动态订阅"
          description="监控 B 站 UP 主动态更新"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )
    expect(editHtml).toContain('编辑订阅')
    expect(editHtml).toContain('取消')
    expect(editHtml).toContain('UP 主列表')

    vi.mocked(useTargetMappings).mockReturnValue(
      makeHookState({
        targets: [],
        showForm: true,
        editingId: null,
      }),
    )
    const createEmptyHtml = renderToStaticMarkup(
      <MemoryRouter>
        <TargetMappingSection
          type="dynamic"
          title="动态订阅"
          description="监控 B 站 UP 主动态更新"
          pollSchedule={null}
          checking={false}
          onCheck={vi.fn()}
        />
      </MemoryRouter>,
    )
    expect(createEmptyHtml).toContain('新建订阅')
    expect(createEmptyHtml).not.toContain('没有匹配的UP 主')
  })
})
