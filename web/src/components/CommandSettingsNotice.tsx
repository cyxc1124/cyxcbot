export function CommandSettingsNotice({ uncertain, differs, conflict, busy, verify, reload }: {
  uncertain: boolean
  conflict: boolean
  differs: boolean
  busy: boolean
  verify: () => Promise<void>
  reload: () => Promise<void>
}) {
  if (!uncertain && !differs && !conflict) return null
  return (
    <div role="status" className="card text-sm text-muted-foreground space-y-2">
      {conflict && <p role="alert">其他管理员或页面已修改同一字段，本次未保存。请先复制要保留的输入，再重新读取命令设置并核对。</p>}
      {!conflict && uncertain && <p>上次保存结果未确认。重新读取会载入数据库中的设置。也可以确认表单内容后再次保存。</p>}
      {!conflict && differs && <p>表单显示数据库已保存的设置，部分命令仍在使用上次生效的配置。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn-secondary" disabled={busy} onClick={() => void verify()}>
          重新读取命令设置
        </button>
        {!conflict && differs && (
          <button type="button" className="btn-secondary" disabled={busy} onClick={() => void reload()}>
            重新加载已保存的命令设置
          </button>
        )}
      </div>
    </div>
  )
}
