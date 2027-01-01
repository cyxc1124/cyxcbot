import { SaveActions } from '../../components/SaveActions'
import { useState, type FormEvent } from 'react'
import { UnsavedChanges } from '../../components/UnsavedChanges'
import { Link } from 'react-router-dom'
import { Icon } from '../../components/Icon'
import { useSettingsForm } from './SettingsContext'

export function SettingsAdvancedPage() {
  const { settings, formDisabled, saving, savePartial, saveError, setSaveError } = useSettingsForm()
  const [directory, setDirectory] = useState(settings?.link_parser_shared_media_dir ?? '')
  const [syncedSettings, setSyncedSettings] = useState(settings)

  if (settings !== syncedSettings) {
    setSyncedSettings(settings)
    if (settings) setDirectory(settings.link_parser_shared_media_dir ?? '')
  }

  const dirty = directory !== (settings?.link_parser_shared_media_dir ?? '')
  const discard = () => {
    setDirectory(settings?.link_parser_shared_media_dir ?? '')
    setSaveError('')
  }
  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    if (!dirty || saving || formDisabled) return
    void savePartial({ link_parser_shared_media_dir: directory.trim() })
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      <UnsavedChanges when={dirty} />
      <p className="text-xs leading-5 text-muted-foreground">
        AI 图片检测的来源开关、OpenAI 密钥与视觉模型位于侧栏「AI 图片检测」，见{' '}
        <Link to="/ai-image/sources" className="link-inline">检测来源</Link>。
      </p>
      <div className="card space-y-5">
        <div className="flex items-start gap-2.5 border-b border-border pb-3.5">
          <Icon name="folder" className="mt-0.5 size-4 shrink-0 text-icon-muted" />
          <div>
            <h3 className="section-title">链接解析共享媒体目录</h3>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              B 站、抖音和 X 链接解析下载的媒体写入此目录。通过 OneBot 发送时，以{' '}
              <code className="rounded bg-muted px-1 py-0.5 font-mono text-[11px]">file://</code>{' '}
              交给协议端读取。分离部署时请把机器草与协议端 / QQ 数据目录挂到同一路径。留空则使用平台默认。
            </p>
          </div>
        </div>

        <div className="setting-row">
          <label className="label pt-2" htmlFor="link_parser_shared_media_dir">共享目录路径</label>
          <div>
            <input
              id="link_parser_shared_media_dir"
              className="input font-mono text-sm"
              placeholder={settings?.link_parser_shared_media_dir_default || 'data/tmp'}
              value={directory}
              disabled={formDisabled || saving}
              onChange={(event) => setDirectory(event.target.value)}
            />
            <p className="mt-2 break-words text-xs leading-5 text-muted-foreground">
              当前生效：
              <code className="mx-1 rounded bg-muted px-1.5 py-0.5 font-mono text-foreground">
                {settings?.link_parser_shared_media_dir_resolved || settings?.link_parser_shared_media_dir_default || '—'}
              </code>
              。默认 <code className="font-mono">data/tmp</code>。与协议端（如 LLBot）共用 QQ 数据持久化目录时，请设为{' '}
              <code className="font-mono">/root/.config/QQ/tmp</code>（卷挂 QQ 数据根即可）。
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-x-5 gap-y-2 border-t border-border pt-3.5 text-xs">
          <span className="text-muted-foreground">相关配置：</span>
          <Link to="/bilibili/parser" className="link-inline">B 站链接解析</Link>
          <Link to="/x/parser" className="link-inline">X 链接解析</Link>
          <Link to="/douyin/parser" className="link-inline">抖音链接解析</Link>
        </div>
      </div>
      <SaveActions sticky dirty={dirty} busy={saving || formDisabled} error={saveError} onDiscard={discard}>
        <button type="submit" className="settings-save" disabled={saving || formDisabled || !dirty}>
          {saving ? '保存中…' : '保存设置'}
        </button>
      </SaveActions>
    </form>
  )
}
