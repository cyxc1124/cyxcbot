import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { LogsPage } from './Logs'

vi.mock('../contexts/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }))
vi.mock('../components/LogLevelSettings', () => ({
  LogLevelSettings: () => <div data-testid="log-level-settings" />,
}))

describe('LogsPage toolbar narrow layout', () => {
  it('renders search full-width on narrow viewports without a squeezing flex-1 wrapper and preserves all 5 keyboard tool buttons', () => {
    const html = renderToStaticMarkup(<LogsPage />)

    // Search, level fieldset, and tool group are direct flex-wrap siblings (no nested flex-1 column compressing to 112px)
    expect(html).toContain('class="flex flex-wrap items-center gap-2.5"><div class="relative w-full sm:w-56 md:w-64">')
    expect(html).not.toContain('flex min-w-0 flex-1 flex-wrap items-center gap-2.5')
    expect(html).toContain('class="flex min-w-0 max-w-full items-center gap-1.5"')
    expect(html).toContain('class="flex shrink-0 items-center gap-0.5 rounded-lg border border-border bg-surface-subtle p-0.5 sm:ml-auto"')

    // All 6 Web log levels and all 5 keyboard-accessible tool buttons remain intact
    for (const level of ['DEBUG', 'INFO', 'SUCCESS', 'WARNING', 'ERROR', 'CRITICAL']) {
      expect(html).toContain(level)
    }
    for (const label of ['跟随最新', '自动换行', '显示选项', '刷新日志', '清空视图']) {
      expect(html).toContain(`aria-label="${label}"`)
    }
  })
})
