import { useCallback, useEffect, useState } from 'react'
import { FileText, Plus, Save, Star, Trash2 } from 'lucide-react'
import { Card } from '../../components/Card'
import { CardHeader } from '../../components/CardHeader'
import { Button } from '../../components/Button'
import { TextField } from '../../components/form/TextField'
import { Checkbox } from '../../components/form/Checkbox'
import { Spinner } from '../../components/Spinner'
import { useConfirm } from '../../components/ConfirmDialog'
import { useNotify } from '../../components/notifications/NotificationProvider'
import { ApiError } from '../../api/client'
import { deleteVeoPrompt, listVeoPrompts, previewVeoPrompt, saveVeoPrompt, type VeoPromptList } from '../../api/veo'

interface Draft {
  id?: number
  name: string
  body: string
  is_default: boolean
}

/** Mẫu prompt của team: sửa một lần, dùng cho mọi job. Chỗ trống tự điền theo tuỳ chọn của từng ảnh. */
export function PromptsTab() {
  const notify = useNotify()
  const confirm = useConfirm()
  const [loadError, setLoadError] = useState<string | null>(null)
  const [data, setData] = useState<VeoPromptList | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [preview, setPreview] = useState('')
  const [saving, setSaving] = useState(false)

  const load = useCallback(
    (selectId?: number) =>
      listVeoPrompts()
        .then((r) => {
          setData(r)
          const pick = r.prompts.find((p) => p.id === selectId) ?? r.prompts[0]
          if (pick) setDraft({ id: pick.id, name: pick.name, body: pick.body, is_default: !!pick.is_default })
        })
        .catch((err) => setLoadError(err instanceof ApiError ? err.message : 'Không tải được mẫu prompt.')),
    [],
  )
  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (!draft?.body) return
    const t = setTimeout(() => {
      previewVeoPrompt({ body: draft.body, options: { gioi_tinh: 'nu', tu_the: 'dung', cam_san_pham: false, nhay_cam: false, ghi_chu: '' } })
        .then((r) => setPreview(r.prompt))
        .catch(() => undefined)
    }, 300)
    return () => clearTimeout(t)
  }, [draft?.body])

  const save = async () => {
    if (!draft) return
    setSaving(true)
    try {
      const saved = await saveVeoPrompt(draft)
      notify.success('Đã lưu mẫu prompt.')
      await load(saved.id)
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không lưu được.')
    } finally {
      setSaving(false)
    }
  }
  const remove = async () => {
    if (!draft?.id) return
    if (!(await confirm({ message: `Xoá mẫu “${draft.name}”?`, confirmLabel: 'Xoá' }))) return
    try {
      await deleteVeoPrompt(draft.id)
      await load()
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không xoá được.')
    }
  }

  if (loadError && !data) return <Card><p className="text-sm text-rose-600">{loadError}</p></Card>
  if (!data || !draft) return <Spinner className="mx-auto my-24 h-6 w-6 text-slate-400" />

  return (
    <div className="grid grid-cols-1 gap-4 pb-6 lg:grid-cols-[16rem_1fr]">
      <Card className="!p-2">
        <div className="space-y-1">
          {data.prompts.map((p) => (
            <button
              key={p.id}
              type="button"
              onClick={() => setDraft({ id: p.id, name: p.name, body: p.body, is_default: !!p.is_default })}
              className={`flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm ${draft.id === p.id ? 'bg-brand-50 text-brand-700 dark:bg-brand-500/10 dark:text-brand-300' : 'text-slate-600 hover:bg-slate-50 dark:text-slate-300 dark:hover:bg-slate-800'}`}
            >
              <span className="min-w-0 flex-1 truncate">{p.name}</span>
              {!!p.is_default && <Star className="h-3.5 w-3.5 shrink-0 fill-current" />}
            </button>
          ))}
          <button
            type="button"
            onClick={() => setDraft({ name: 'Mẫu mới', body: data.prompts[0]?.body ?? '', is_default: false })}
            className="flex w-full items-center gap-2 rounded-lg px-3 py-2 text-left text-sm text-slate-500 hover:bg-slate-50 dark:hover:bg-slate-800"
          >
            <Plus className="h-4 w-4" /> Thêm mẫu
          </button>
        </div>
      </Card>

      <Card className="!p-0">
        <CardHeader icon={FileText} title={draft.id ? 'Sửa mẫu prompt' : 'Mẫu prompt mới'} />
        <div className="space-y-4 p-5">
          <TextField label="Tên mẫu" value={draft.name} onChange={(e) => setDraft({ ...draft, name: e.target.value })} />
          <label className="block text-sm">
            <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">Nội dung</span>
            <textarea
              rows={12}
              value={draft.body}
              onChange={(e) => setDraft({ ...draft, body: e.target.value })}
              className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-[13px] leading-relaxed text-slate-800 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
            />
          </label>
          <ul className="space-y-0.5 text-xs text-slate-500">
            {data.placeholders.map((p) => (
              <li key={p.key}><code className="font-semibold text-brand-600 dark:text-brand-400">{p.key}</code>: {p.note}</li>
            ))}
            <li>Câu khẳng định mục đích quảng cáo (khi ngành nhạy cảm hoặc Veo báo vi phạm) được app tự thêm cuối prompt — không cần viết vào mẫu.</li>
          </ul>
          <Checkbox label="Dùng làm mẫu mặc định" checked={draft.is_default} onChange={(v) => setDraft({ ...draft, is_default: v })} />
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" loading={saving} onClick={save}>
              <Save className="h-3.5 w-3.5" /> Lưu mẫu
            </Button>
            {draft.id && data.prompts.length > 1 && (
              <Button variant="ghost" onClick={remove}>
                <Trash2 className="h-3.5 w-3.5" /> Xoá
              </Button>
            )}
          </div>
          {preview && (
            <div>
              <p className="mb-1 text-xs font-medium text-slate-500">Xem thử (nữ, đứng, không cầm sản phẩm):</p>
              <pre className="whitespace-pre-wrap rounded-lg bg-slate-50 p-3 text-xs text-slate-600 dark:bg-slate-800/50 dark:text-slate-300">{preview}</pre>
            </div>
          )}
        </div>
      </Card>
    </div>
  )
}
