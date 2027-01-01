import { ConfirmDialog } from './ConfirmDialog'
import { SaveActions } from './SaveActions'
import { useRef, type FormEvent } from 'react'
import type { Friend, Group } from '../api/types'
import { FriendSelector } from './FriendSelector'
import { GroupSelector } from './GroupSelector'
import { ToggleSwitch } from './ToggleSwitch'
import { ValidatedForm, ValidatedInput } from './ValidatedForm'
import type { TargetFormState, TargetType } from './targetMapping/types'

interface TargetFormProps {
  editingId: number | null
  form: TargetFormState
  setForm: React.Dispatch<React.SetStateAction<TargetFormState>>
  editOriginalId: string
  idLabel: string
  type: TargetType
  nameSource: string
  groups: Group[]
  friends: Friend[]
  dirty: boolean
  saveError: string
  conflict: 'prompt' | 'kept' | null
  onReviewConflict: () => void
  onDiscard: () => void
  onKeepDraft: () => void
  onReload: () => void
  saving: boolean
  onSubmit: (e: FormEvent) => void
  onCancel: () => void
}

export function TargetForm({
  editingId,
  form,
  setForm,
  editOriginalId,
  idLabel,
  type,
  nameSource,
  groups,
  friends,
  dirty, saveError, conflict, onDiscard, onKeepDraft, onReviewConflict, onReload,
  saving,
  onSubmit,
  onCancel,
}: TargetFormProps) {
  const originalName = useRef(form.name)
  return (
    <div className="space-y-5">
      <div className="border-b border-border pb-3">
        <h3 className="text-[17px] leading-6 font-semibold text-foreground">
          {editingId ? '编辑订阅' : '新建订阅'}
        </h3>
      </div>
      <ValidatedForm onSubmit={onSubmit} className="space-y-5">
        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <label className="label" htmlFor="subscription-target-id">{idLabel}</label>
            <ValidatedInput
              id="subscription-target-id"
              className="input font-mono"
              value={form.id}
              disabled={saving}
              onChange={(e) => {
                const id = e.target.value
                // 修改标识会清空显示名称，改回原标识时也要恢复配套的名称。
                if (editingId && form.id.trim() === editOriginalId) originalName.current = form.name
                const name = !editingId ? form.name : id.trim() === editOriginalId ? originalName.current : ''
                setForm((f) => ({ ...f, id, name }))
              }}
              required
              placeholder={type === 'x' ? 'elonmusk' : '12345678'}
            />
          </div>
          <div>
            <label className="label">显示名称（可选）</label>
            <input
              className="input"
              value={form.name}
              disabled={saving}
              onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              placeholder={`留空将自动从 ${nameSource} 获取`}
            />
            {!editingId ? (
              <p className="mt-1.5 text-xs text-muted-foreground">
                {type === 'dynamic'
                  ? 'UID 无效且未填写名称时无法保存'
                  : type === 'x'
                    ? '用户名无效且未填写名称时无法保存'
                    : '房间号无效且未填写名称时无法保存'}
              </p>
            ) : (
              <p className="mt-1.5 text-xs text-muted-foreground">
                修改 {idLabel} 后将清空名称并重新从 {nameSource} 获取
              </p>
            )}
          </div>
        </div>

        <div>
          <label className="label">订阅群组</label>
          <GroupSelector
            groups={groups}
            selected={form.group_ids}
            onChange={(ids) => setForm((f) => ({ ...f, group_ids: ids }))}
            disabled={saving}
          />
        </div>

        <div>
          <label className="label">推送好友</label>
          <FriendSelector
            friends={friends}
            selected={form.user_ids}
            onChange={(ids) => setForm((f) => ({ ...f, user_ids: ids }))}
            disabled={saving}
          />
        </div>

        <div className="rounded-[10px] border border-border bg-surface-subtle p-3.5">
          <div className="flex flex-wrap items-center gap-6">
            <div className="inline-flex items-center gap-2.5">
              <span className="text-sm font-medium text-foreground">启用订阅</span>
              <ToggleSwitch
                checked={form.enabled}
                disabled={saving}
                onChange={(checked) => setForm((f) => ({ ...f, enabled: checked }))}
              />
            </div>
            <div className="inline-flex items-center gap-2.5">
              <span className="text-sm font-medium text-foreground">@全体成员</span>
              <ToggleSwitch
                checked={form.at_all}
                disabled={saving}
                onChange={(checked) => setForm((f) => ({ ...f, at_all: checked }))}
              />
            </div>
          </div>
          <p className="mt-2 text-xs text-muted-foreground">
            @全体成员仅对群组生效；好友推送不支持 @全体，需机器人为群管理员时群组 @ 才生效。
          </p>
        </div>

        <SaveActions sticky dirty={dirty} busy={saving} onDiscard={onDiscard} error={conflict === 'prompt' ? '' : saveError}>
          {conflict === 'kept' && (
            <button type="button" className="btn-secondary" onClick={onReviewConflict}>重新加载</button>
          )}
          <button type="submit" className="btn-primary" disabled={saving || !dirty}>
            {saving ? '保存中…' : '保存'}
          </button>
          <button type="button" className="btn-secondary" disabled={saving} onClick={onCancel}>
            取消
          </button>
        </SaveActions>
      </ValidatedForm>
      <ConfirmDialog
        open={conflict === 'prompt'}
        title="订阅版本冲突"
        message="重新加载将用服务器上的最新订阅替换当前草稿。读取失败时保留输入。"
        error={saveError}
        cancelLabel="保留当前草稿"
        confirmLabel="重新加载"
        loading={saving}
        onCancel={onKeepDraft}
        onConfirm={onReload}
      />
    </div>
  )
}
