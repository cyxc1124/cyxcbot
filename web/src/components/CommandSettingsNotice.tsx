export function CommandSettingsNotice({ uncertain, differs, busy, verify, reload }: {
  uncertain: boolean
  differs: boolean
  busy: boolean
  verify: () => Promise<void>
  reload: () => Promise<void>
}) {
  if (!uncertain && !differs) return null
  return (
    <div role="status" className="card text-sm text-muted-foreground space-y-2">
      {uncertain && <p>上次保存结果未确认。重新读取会载入数据库中的设置。也可以确认表单内容后再次保存。</p>}
      {differs && <p>表单显示数据库已保存的设置，部分命令仍在使用上次生效的配置。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn-secondary" disabled={busy} onClick={() => void verify()}>
          重新读取命令设置
        </button>
        {differs && (
          <button type="button" className="btn-secondary" disabled={busy} onClick={() => void reload()}>
            重新加载已保存的命令设置
          </button>
        )}
      </div>
    </div>
  )
}
