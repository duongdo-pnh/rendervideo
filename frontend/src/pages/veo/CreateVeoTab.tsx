import { useEffect, useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Clapperboard, RotateCcw, ShieldAlert, Sparkles } from 'lucide-react'
import { Card } from '../../components/Card'
import { CardHeader } from '../../components/CardHeader'
import { Button } from '../../components/Button'
import { TextField } from '../../components/form/TextField'
import { SelectField } from '../../components/form/SelectField'
import { Checkbox } from '../../components/form/Checkbox'
import { RadioGroup } from '../../components/form/RadioGroup'
import { FileDropzone } from '../../components/form/FileDropzone'
import { useNotify } from '../../components/notifications/NotificationProvider'
import { ApiError } from '../../api/client'
import {
  createVeoJob,
  listVeoPrompts,
  previewVeoPrompt,
  type VeoGender,
  type VeoModel,
  type VeoOptions,
  type VeoPose,
  type VeoPromptTemplate,
  type VeoStatus,
} from '../../api/veo'

const VEO_FPS = 24
const DURATIONS = [60, 90, 120, 180]
// Tín dụng Flow mỗi video (mỗi lượt x1): Lite 5, Omni 24 (đo 12/2026); Fast/Quality chưa biết.
const CREDITS_X1: Partial<Record<VeoModel, number>> = { lite: 5, omni: 24 }
// Mỗi clip nối tiếp góp tối đa 191 khung (8 giây, 24 FPS) — như veo_worker.CHAIN_CLIP_SECONDS.
const CLIP_FRAMES = 191
// Chế độ ghép đoạn: mỗi lượt 2 video từ ảnh gốc, ước tính mỗi clip góp ~6 giây dùng được (jobs.POOL_CLIP_SECONDS).
const POOL_CLIP_SECONDS = 6
const POOL_OUTPUTS = 2
// Vòng Omni: mỗi clip Omni 8 s bắt đầu và kết thúc đúng ảnh gốc, góp ~7,9 s (jobs.LOOP_CLIP_SECONDS).
const LOOP_CLIP_SECONDS = 7.9
type Mode = 'continuation' | 'pool' | 'loop'

const textareaCls =
  'w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2 text-sm text-slate-800 dark:text-slate-200 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500'

const MODEL_OPTIONS: { label: string; value: VeoModel }[] = [
  { label: 'Veo 3.1 Lite · 5 credit/clip', value: 'lite' },
  { label: 'Omni 1.2 Flash · 24 credit/clip', value: 'omni' },
  { label: 'Veo 3.1 Fast (nếu gói có)', value: 'fast' },
  { label: 'Veo 3.1 Quality (nếu gói có)', value: 'quality' },
]

/** Tạo job Veo: nối tiếp bằng khung cuối (MediaPipe đọc chuyển động cuối clip), cứ N clip quay về ảnh gốc. */
export function CreateVeoTab({ onCreated }: { status: VeoStatus | null; onCreated: () => void }) {
  const notify = useNotify()
  const [image, setImage] = useState<File | null>(null)
  const [name, setName] = useState('')
  const [target, setTarget] = useState(90)
  const [options, setOptions] = useState<VeoOptions>({ gioi_tinh: 'nu', tu_the: 'dung', cam_san_pham: false, nhay_cam: false, ghi_chu: '' })
  const [templates, setTemplates] = useState<VeoPromptTemplate[]>([])
  const [templateId, setTemplateId] = useState<number | null>(null)
  const [prompt, setPrompt] = useState('')
  const [edited, setEdited] = useState(false)
  const [firstSend, setFirstSend] = useState('')
  const [advanced, setAdvanced] = useState(false)
  const [aspect, setAspect] = useState<'9:16' | '16:9'>('9:16')
  // Mặc định (21/12): clip nối tiếp Veo 3.1 Lite (giữ khung đầu sát ảnh nối; Omni vẽ lại nên chỗ nối giật), clip
  // quay về ảnh gốc Omni 1.2 Flash, cứ 3 clip quay về, agent Antigravity bật, không sửa ảnh nối.
  const [model, setModel] = useState<VeoModel>('lite')
  const [finalModel, setFinalModel] = useState<VeoModel | ''>('omni')
  const [seamAgent, setSeamAgent] = useState(true)
  const [liteOnly, setLiteOnly] = useState(true)  // toàn bộ Lite: không dùng Omni cho clip quay về
  const [agentCuts, setAgentCuts] = useState(true)  // thử nghiệm: agy quyết định hết chỗ cắt
  const [resetEvery, setResetEvery] = useState(3)
  // pool: mọi clip từ ảnh gốc, ghép các đoạn có tư thế giống nhau, không theo thứ tự tạo
  // loop (mặc định 22/12): Omni Bắt đầu = Kết thúc = ảnh gốc — chỗ nối lệch 0,037, không thấy (nối tiếp Lite: 0,178)
  const [mode, setMode] = useState<Mode>('loop')
  const pooled = mode === 'pool'
  const looped = mode === 'loop'
  const multi = pooled || looped  // mỗi lượt 2 video, clip nào cũng từ ảnh gốc
  const [cleanLogo, setCleanLogo] = useState(false)
  const [regenFrames, setRegenFrames] = useState(false)
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    listVeoPrompts()
      .then((r) => {
        setTemplates(r.prompts)
        setTemplateId((cur) => cur ?? r.prompts[0]?.id ?? null)
      })
      .catch(() => undefined)
  }, [])

  // Prompt dựng lại theo mẫu + tuỳ chọn (trừ khi người dùng đã tự sửa); bản gửi lượt đầu luôn cập nhật.
  useEffect(() => {
    if (templateId === null) return
    const t = setTimeout(() => {
      previewVeoPrompt({ template_id: templateId, options })
        .then((r) => {
          if (!edited) setPrompt(r.prompt)
          setFirstSend(r.first_send)
        })
        .catch(() => undefined)
    }, 250)
    return () => clearTimeout(t)
  }, [templateId, options, edited])

  const plan = useMemo(() => {
    const seconds = Math.max(10, target)  // tạo đủ clip cho cả thời lượng, không lặp source
    if (pooled || looped) {
      const per = looped ? LOOP_CLIP_SECONDS : POOL_CLIP_SECONDS
      const clips = Math.ceil(seconds / per)
      return { clips, seconds: clips * per }
    }
    const clips = Math.ceil((seconds * VEO_FPS - 1) / CLIP_FRAMES)
    return { clips, seconds: (clips * CLIP_FRAMES + 1) / VEO_FPS }
  }, [target, pooled, looped])
  // Clip cuối mỗi chu kỳ (trừ clip cuối video) quay về ảnh gốc bằng Omni.
  const allLite = liteOnly && model === 'lite'
  const closeModel: VeoModel = allLite ? 'lite' : !finalModel || finalModel === 'lite' ? 'omni' : finalModel
  const credits = useMemo(() => {
    if (multi) {  // mỗi lượt 2 video cùng model, không có clip quay về
      const a = CREDITS_X1[looped && model === 'lite' ? 'omni' : model]
      return a !== undefined ? Math.ceil(plan.clips / POOL_OUTPUTS) * POOL_OUTPUTS * a : undefined
    }
    const closing = resetEvery > 0 ? Math.floor((plan.clips - 1) / resetEvery) : 0
    const a = CREDITS_X1[model], b = CREDITS_X1[closeModel]
    return a !== undefined && b !== undefined ? (plan.clips - closing) * a + closing * b : undefined
  }, [plan.clips, model, closeModel, resetEvery, multi, looped])
  const set = <K extends keyof VeoOptions>(k: K, v: VeoOptions[K]) => setOptions((o) => ({ ...o, [k]: v }))
  const disclaimerAdded = !edited && firstSend !== prompt && firstSend.length > prompt.length

  const resetPrompt = () => setEdited(false)
  const chooseImage = (f: File | null) => {
    setImage(f)
    if (f && !name) setName(f.name.replace(/\.[^.]+$/, ''))
  }

  const submit = async () => {
    if (!image) {
      notify.error('Chọn ảnh người mẫu đã chốt với khách.')
      return
    }
    if (!prompt.trim()) {
      notify.error('Prompt đang trống.')
      return
    }
    setSubmitting(true)
    try {
      const form = new FormData()
      form.append('image', image)
      form.append('name', name)
      form.append('target_seconds', String(target))
      form.append('options', JSON.stringify(options))
      form.append('prompt', prompt)
      if (templateId !== null) form.append('template_id', String(templateId))
      form.append('aspect', aspect)
      form.append('model', looped && model === 'lite' ? 'omni' : model)
      form.append('final_model', closeModel)  // cả khi tắt chu kỳ: mặt trôi xa thì cũng quay về ảnh gốc
      form.append('reset_every', String(resetEvery))
      form.append('mode', mode)
      if (multi) form.append('outputs', String(POOL_OUTPUTS))
      form.append('clean_logo', String(cleanLogo))
      if (!multi) form.append('regen_frames', String(regenFrames))
      form.append('seam_agent', String(seamAgent))
      form.append('lite_only', String(!multi && allLite))
      form.append('agent_cuts', String(!multi && seamAgent && agentCuts))
      if (multi) form.append('regen_frames', 'false')
      const job = await createVeoJob(form)
      notify.success(`Đã thêm job “${job.name}”: cần ${job.clips_needed} clip Veo.`)
      setImage(null)
      setName('')
      onCreated()
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không tạo được job.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Card className="!p-0">
      <CardHeader icon={Clapperboard} title="Tạo source người mẫu bằng Veo 3" />
      <div className="space-y-5 p-5">
        <div className="space-y-3 rounded-xl border border-slate-200 p-4 dark:border-slate-800">
          <SelectField label="Cách ghép" value={mode} onChange={(v) => setMode(v as Mode)}
            options={[{ label: 'Vòng Omni (chuẩn nhất): mỗi clip bắt đầu và kết thúc đúng ảnh gốc', value: 'loop' },
              { label: 'Nối tiếp: clip sau bắt đầu từ khung cuối clip trước', value: 'continuation' },
              { label: 'Ghép đoạn từ ảnh gốc: nối các đoạn có tư thế giống nhau, không theo thứ tự', value: 'pool' }]} />
          <p className="text-xs text-slate-500">
            {looped
              ? `Mỗi clip là Omni 1.2 Flash "Khung hình" với Bắt đầu = Kết thúc = ảnh gốc (mỗi lượt ${POOL_OUTPUTS} video), nên mọi chỗ nối đều là ảnh gốc nối ảnh gốc: không biến hình, mặt không trôi qua các clip, độ nét đều. Clip nào không về đúng ảnh gốc (lệch quá 0,10) hoặc bị méo/đổi mặt giữa chừng${seamAgent ? ' (agy duyệt)' : ''} thì bị loại và tạo bù. Người mẫu về tư thế ảnh gốc mỗi 8 giây; động tác mỗi clip khác nhau.`
              : pooled
              ? `Mọi clip đều bắt đầu từ ảnh gốc (mỗi lượt ${POOL_OUTPUTS} video), prompt dặn cứ 2–3 giây về lại tư thế ban đầu. Máy tìm chỗ hai clip có tư thế và hướng chuyển động giống nhau để nhảy sang, ghép thành video đủ thời lượng không theo thứ tự tạo; thiếu thì dùng lại đoạn đẹp ở chỗ nối êm. Chỗ nhảy còn lệch được nội suy vài khung.${seamAgent ? ' Agy duyệt mỗi clip, bỏ phần sau chỗ méo hay đổi mặt.' : ''}`
              : resetEvery
              ? `Mỗi clip bắt đầu từ khung cuối clip trước. Cứ ${resetEvery} clip thì clip thứ ${resetEvery} dùng Omni kết thúc đúng ảnh gốc (sớm hơn nếu ảnh nối hỏng mặt), rồi clip sau bắt đầu lại từ ảnh gốc; clip Omni không về gần ảnh gốc bị loại và tạo lại.`
              : 'Mỗi clip bắt đầu từ khung cuối clip trước, nối tiếp suốt video. Khi mặt ở ảnh nối trôi xa mặt gốc (hoặc ảnh nối hỏng mặt), clip đó dùng Omni quay về đúng ảnh gốc rồi nối tiếp lại từ ảnh gốc.'}
            {' Nên dùng Veo 3.1 Lite cho clip nối tiếp: Lite giữ khung đầu sát ảnh nối nên chỗ nối liền; Omni vẽ lại khung đầu nên chỗ nối giật.'}
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <SelectField label="Model tạo clip" value={looped && model === 'lite' ? 'omni' : model}
              onChange={(v) => setModel(v as VeoModel)}
              options={looped ? MODEL_OPTIONS.filter((o) => o.value !== 'lite') : MODEL_OPTIONS} />
            {!multi && <SelectField label="Quay về ảnh gốc" value={String(resetEvery)}
              onChange={(v) => setResetEvery(Number(v))}
              options={[{ label: 'Cứ 2 clip (1 nối tiếp + 1 quay về)', value: '2' },
                { label: 'Cứ 3 clip (2 nối tiếp + 1 quay về, mặc định)', value: '3' },
                { label: 'Cứ 4 clip (3 nối tiếp + 1 quay về)', value: '4' },
                { label: 'Tắt: nối tiếp suốt video', value: '0' }]} />}
            {!multi && resetEvery > 0 && !allLite && (
              <SelectField label="Model clip quay về ảnh gốc"
                value={finalModel}
                onChange={(v) => setFinalModel(v as VeoModel | '')}
                options={[{ label: 'Giống model tạo clip', value: '' }, ...MODEL_OPTIONS]} />
            )}
          </div>
          {!multi && model === 'lite' && (
            <Checkbox label="Toàn bộ Lite (không dùng Omni): hết chu kỳ hoặc mặt trôi thì cắt clip ở khung gần ảnh gốc nhất và bắt đầu clip mới từ ảnh gốc; clip bị cắt trước chỗ mặt khác ảnh gốc"
              checked={liteOnly} onChange={setLiteOnly} />
          )}
          {!multi && resetEvery > 0 && !allLite && closeModel !== (finalModel || model) && (
            <p className="text-xs text-slate-500">
              Veo 3.1 Lite bỏ qua khung “Kết thúc” nên clip quay về ảnh gốc sẽ dùng Omni 1.2 Flash.
            </p>
          )}
          <Checkbox label="Agent Antigravity (agy): chọn ảnh nối, đọc động tác cuối clip để viết tiếp prompt, chọn cách cắt ở chỗ nối (mỗi clip thêm 1 lượt hỏi agy, dùng chung hạn mức với tài khoản)"
            checked={seamAgent} onChange={setSeamAgent} />
          {!multi && seamAgent && (
            <Checkbox label="Thử nghiệm: agy quyết định hết — chỗ cắt mỗi clip, clip đạt hay tạo lại, khi nào bắt đầu lại từ ảnh gốc; máy không chấm điểm (mặt, chỗ nối, đoạn khựng), chỉ xử lý hình. Agy không trả lời thì chấm trên máy như cũ"
              checked={agentCuts} onChange={setAgentCuts} />
          )}
          {!multi && <Checkbox label="Sửa ảnh nối bằng Nano Banana trước mỗi clip: giữ tư thế, đưa mặt và màu về ảnh gốc (0 credit, thêm ~1 phút/clip; mặt đổi ở chỗ nối có thể nhìn như biến hình)"
            checked={regenFrames} onChange={setRegenFrames} />}
          <Checkbox label="Xử lý logo Veo ở góc dưới phải (chỉ nền xanh, có thể hơi mờ)" checked={cleanLogo} onChange={setCleanLogo} />
        </div>

        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          <div className="space-y-4">
            <FileDropzone label="1. Ảnh người mẫu (đã chốt với khách)" accept="image/png,image/jpeg,image/webp" kind="image" file={image} onChange={chooseImage} />
            <TextField label="Tên source" value={name} onChange={(e) => setName(e.target.value)} placeholder="Mặc định: tên ảnh" />
            <div>
              <span className="mb-1 block text-sm font-medium text-slate-700 dark:text-slate-300">2. Thời lượng source</span>
              <div className="flex flex-wrap items-center gap-2">
                {DURATIONS.map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() => setTarget(s)}
                    className={`rounded-lg border px-3 py-1.5 text-sm ${target === s ? 'border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-500/10 dark:text-brand-300' : 'border-slate-300 text-slate-600 dark:border-slate-700 dark:text-slate-300'}`}
                  >
                    {s >= 60 ? `${Math.floor(s / 60)}p${s % 60 ? `${s % 60}s` : ''}` : `${s}s`}
                  </button>
                ))}
                <input
                  type="number"
                  min={10}
                  max={600}
                  value={target}
                  onChange={(e) => setTarget(Number(e.target.value) || 0)}
                  className="w-24 rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-sm dark:border-slate-700 dark:bg-slate-900"
                />
                <span className="text-sm text-slate-500">giây</span>
              </div>
              <p className="mt-1.5 text-xs text-slate-500">
                Ước tính <strong>{plan.clips} clip</strong> Veo (mỗi lượt {multi ? POOL_OUTPUTS : 1} clip) → source ≈ {Math.floor(plan.seconds / 60)}p
                {Math.floor(plan.seconds % 60)}s{credits !== undefined && <>, khoảng <strong>{credits} tín dụng</strong></>}.
                Có thể cần thêm lượt (clip lỗi được tạo bù) để đủ thời lượng.
              </p>
              <p className="mt-1 text-xs text-slate-500">
                {looped
                  ? 'Các clip nối theo thứ tự tạo; mỗi chỗ nối là ảnh gốc.'
                  : pooled
                  ? 'Ghép các đoạn đẹp thành đủ thời lượng; thiếu chất liệu thì một số đoạn được dùng lại.'
                  : 'Tạo đủ clip cho cả thời lượng đã chọn, không lặp lại source. Video kết thúc ở clip cuối, không lặp lại về đầu.'}
              </p>
            </div>
          </div>

          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <RadioGroup<VeoGender> label="Người mẫu" value={options.gioi_tinh} onChange={(v) => set('gioi_tinh', v)}
                options={[{ label: 'Nữ', value: 'nu' }, { label: 'Nam', value: 'nam' }]} />
              <RadioGroup<VeoPose> label="Tư thế" value={options.tu_the} onChange={(v) => set('tu_the', v)}
                options={[{ label: 'Đứng', value: 'dung' }, { label: 'Ngồi', value: 'ngoi' }]} />
            </div>
            <div className="space-y-2 rounded-xl border border-slate-200 p-3 dark:border-slate-800">
              <Checkbox label="Người mẫu cầm sản phẩm (dặn Veo không buông sản phẩm)" checked={options.cam_san_pham} onChange={(v) => set('cam_san_pham', v)} />
              <Checkbox label="Ngành hàng nhạy cảm (đồ lót, mút dán ngực…)" checked={options.nhay_cam} onChange={(v) => set('nhay_cam', v)} />
            </div>
            <label className="block text-sm">
              <span className="mb-1 block font-medium text-slate-700 dark:text-slate-300">Ghi chú thêm vào prompt</span>
              <textarea rows={2} value={options.ghi_chu} onChange={(e) => set('ghi_chu', e.target.value)} className={textareaCls}
                placeholder="Ví dụ: Tóc luôn gọn sau vai, không che mặt." />
            </label>
          </div>
        </div>

        <div className="space-y-2">
          <div className="flex flex-wrap items-end justify-between gap-2">
            <div className="w-full sm:w-96">
              <SelectField label="3. Mẫu prompt" value={templateId !== null ? String(templateId) : ''}
                onChange={(v) => { setTemplateId(Number(v)); setEdited(false) }}
                options={templates.map((t) => ({ label: t.is_default ? `${t.name} (mặc định)` : t.name, value: String(t.id) }))} />
            </div>
            {edited && (
              <Button variant="ghost" onClick={resetPrompt}>
                <RotateCcw className="h-3.5 w-3.5" /> Dựng lại theo mẫu
              </Button>
            )}
          </div>
          <textarea rows={9} value={prompt} onChange={(e) => { setPrompt(e.target.value); setEdited(true) }} className={`${textareaCls} font-mono text-[13px] leading-relaxed`} />
          <p className="text-xs text-slate-400">
            {edited ? 'Đã sửa tay — đổi tuỳ chọn ở trên sẽ không ghi đè. ' : 'Prompt tự dựng theo mẫu + tuỳ chọn; sửa trực tiếp được. '}
            {prompt.length}/5000 ký tự.
          </p>
          <p className="flex items-start gap-1.5 text-xs text-slate-500">
            <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>
              {disclaimerAdded || options.nhay_cam
                ? 'Ngành nhạy cảm: lượt đầu tự thêm câu “đây là video quảng cáo giới thiệu sản phẩm…”. '
                : ''}
              Nếu Veo báo vi phạm chính sách, app tự gửi lại với câu khẳng định mục đích mạnh dần (tối đa 4 lần liên tiếp).
            </span>
          </p>
        </div>

        <div className="rounded-xl border border-slate-200 dark:border-slate-800">
          <button type="button" onClick={() => setAdvanced((a) => !a)} className="flex w-full items-center gap-1.5 px-4 py-2.5 text-sm font-medium text-slate-600 dark:text-slate-300">
            {advanced ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />} Tuỳ chọn nâng cao
            <span className="ml-auto text-xs font-normal text-slate-400">{aspect}</span>
          </button>
          {advanced && (
            <div className="grid grid-cols-1 gap-4 border-t border-slate-200 p-4 sm:grid-cols-2 lg:grid-cols-3 dark:border-slate-800">
              <SelectField label="Tỉ lệ khung" value={aspect} onChange={(v) => setAspect(v as '9:16' | '16:9')}
                options={[{ label: 'Dọc 9:16', value: '9:16' }, { label: 'Ngang 16:9', value: '16:9' }]} />
            </div>
          )}
        </div>

        <Button variant="primary" loading={submitting} disabled={!image} onClick={submit}>
          <Sparkles className="h-3.5 w-3.5" /> Tạo source
        </Button>
      </div>
    </Card>
  )
}
