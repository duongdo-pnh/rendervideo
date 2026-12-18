import { useEffect, useMemo, useRef, useState } from 'react'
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
  type VeoMode,
  type VeoModel,
  type VeoOptions,
  type VeoPose,
  type VeoPromptTemplate,
  type VeoStatus,
} from '../../api/veo'

const VEO_FPS = 24
const DURATIONS = [60, 90, 120, 180]
// Tín dụng Flow mỗi video (gói hiện tại); Fast/Quality chưa biết.
const CREDITS: Partial<Record<VeoModel, number>> = { lite: 10, omni: 24 }
// Chế độ từ ảnh gốc: mỗi clip góp ~7,5 s (cắt quanh giây 7 + 0,5 s nội suy), như continuation.ANCHOR_CLIP_SECONDS.
const ORIGINAL_CLIP_SECONDS = 7.5

/** Cùng công thức với veo_source/assemble.py expected_keep_seconds: độ dài trung bình mỗi clip được giữ. */
function expectedKeep(keepSeconds: number, turnMin: number) {
  return turnMin > 0 && turnMin < keepSeconds ? turnMin + 0.3 * (keepSeconds - turnMin) : keepSeconds
}

/** Cùng công thức với veo_source/assemble.py pairs_needed: số clip 8s cần (ước tính) để source dài ít nhất `target` giây. */
function clipsNeeded(target: number, keepSeconds: number, blend: number, turnMin: number) {
  const keep = Math.max(2, Math.round(expectedKeep(keepSeconds, turnMin) * VEO_FPS))
  const pair = 2 * keep - 1
  const lost = blend > 0 ? blend : 1
  const need = Math.ceil(target * VEO_FPS)
  let n = 1
  while (n * pair - (n - 1) * lost < need) n++
  return { clips: n, seconds: (n * pair - (n - 1) * lost) / VEO_FPS }
}

const textareaCls =
  'w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-900 px-3 py-2 text-sm text-slate-800 dark:text-slate-200 focus:border-brand-500 focus:outline-none focus:ring-1 focus:ring-brand-500'

const MODEL_OPTIONS: { label: string; value: VeoModel }[] = [
  { label: 'Veo 3.1 Lite · 10 credit/lượt', value: 'lite' },
  { label: 'Omni 1.2 Flash · 24 credit/lượt', value: 'omni' },
  { label: 'Veo 3.1 Fast (nếu gói có)', value: 'fast' },
  { label: 'Veo 3.1 Quality (nếu gói có)', value: 'quality' },
]

export function CreateVeoTab({ status, onCreated }: { status: VeoStatus | null; onCreated: () => void }) {
  const notify = useNotify()
  const d = status?.defaults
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
  const [model, setModel] = useState<VeoModel>('lite')
  const [finalModel, setFinalModel] = useState<VeoModel | ''>('omni')
  const [mode, setMode] = useState<VeoMode>('original')
  const [interpolate, setInterpolate] = useState(true)
  const [cleanLogo, setCleanLogo] = useState(false)
  const chain = mode === 'continuation'
  const [outputs, setOutputs] = useState(2)
  const [keepSeconds, setKeepSeconds] = useState(7.633)
  const [blend, setBlend] = useState(2)
  const [turnMin, setTurnMin] = useState(6)
  const [submitting, setSubmitting] = useState(false)

  // Mặc định của máy chỉ áp một lần (trạng thái được tải lại mỗi 10s, không được ghi đè lựa chọn của người dùng).
  const defaultsApplied = useRef(false)
  useEffect(() => {
    if (!d || defaultsApplied.current) return
    defaultsApplied.current = true
    setOutputs(d.outputs)
    setKeepSeconds(d.keep_seconds)
    setBlend(d.blend_frames)
    setTurnMin(d.turn_min_seconds ?? 6)
  }, [d])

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

  const perRound = chain ? 1 : outputs
  const plan = useMemo(() => {
    const seconds = Math.max(10, target)  // tạo đủ clip cho cả thời lượng, không lặp source
    if (mode === 'hybrid') return clipsNeeded(seconds, 8, blend, 4)
    if (mode === 'original') {
      const clips = Math.ceil(seconds / ORIGINAL_CLIP_SECONDS)
      return { clips, seconds: clips * ORIGINAL_CLIP_SECONDS }
    }
    if (!chain) return clipsNeeded(seconds, keepSeconds, blend, turnMin)
    const clips = Math.ceil((seconds * VEO_FPS - 1) / 191)
    return { clips, seconds: (clips * 191 + 1) / VEO_FPS }
  }, [mode, chain, target, keepSeconds, blend, turnMin])
  const autoTurn = turnMin > 0 && turnMin < keepSeconds
  const rounds = Math.ceil(plan.clips / Math.max(1, perRound))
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
      form.append('model', model)
      if (chain && finalModel) form.append('final_model', finalModel)
      form.append('mode', mode)
      form.append('interpolate', String(interpolate))
      form.append('clean_logo', String(cleanLogo))
      form.append('outputs', String(perRound))
      form.append('keep_seconds', String(keepSeconds))
      form.append('blend_frames', String(blend))
      form.append('turn_min_seconds', String(turnMin))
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
          <RadioGroup<VeoMode> label="Cách ghép video" value={mode} onChange={setMode}
            options={[{ value: 'original', label: 'Từ ảnh gốc, nối bằng nội suy' }, { value: 'continuation', label: 'Nối tiếp bằng MediaPipe' }, { value: 'hybrid', label: 'Đảo chiều bằng MediaPipe' }, { value: 'reverse', label: 'Xuôi + đảo ngược' }]} />
          <p className="text-xs text-slate-500">
            {mode === 'original'
              ? 'Mọi clip bắt đầu từ ảnh gốc nên mặt, màu và nền không trôi qua các clip. Mỗi clip được cắt ở khung giống ảnh gốc nhất (từ giây 5) rồi nội suy 0,5 giây sang clip sau; clip không trở về gần ảnh gốc bị loại và tạo bù.'
              : chain
              ? 'MediaPipe phân tích 24 khung cuối để chọn ảnh và bổ sung chuyển động vào prompt tiếp theo. Mỗi lượt tạo một clip. Nối tiếp thường tốn nhiều tín dụng hơn và nhân vật có thể thay đổi dần.'
              : mode === 'hybrid' ? 'Phân tích mặt, cơ thể, bàn tay và chuyển động toàn ảnh để chọn điểm đảo chiều trong nửa sau mỗi clip 8 giây.'
              : autoTurn ? `Mỗi clip bắt đầu từ ảnh gốc và đảo chiều lúc chuyển động chậm nhất từ giây ${turnMin} đến ${keepSeconds.toFixed(2)}.`
                : `Mỗi clip bắt đầu từ ảnh gốc và đảo chiều ở giây ${keepSeconds.toFixed(2)}.`}
          </p>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <SelectField label="Model tạo clip" value={model} onChange={(v) => setModel(v as VeoModel)}
              options={MODEL_OPTIONS} />
            {chain && (
              <SelectField label="Model clip cuối (về khung đầu video)" value={finalModel}
                onChange={(v) => setFinalModel(v as VeoModel | '')}
                options={[{ label: 'Giống model tạo clip', value: '' }, ...MODEL_OPTIONS]} />
            )}
          </div>
          {chain && finalModel === 'omni' && model !== 'omni' && (
            <p className="text-xs text-slate-500">
              Clip cuối gắn khung đầu của clip 1 vào ô “Kết thúc”. Veo 3.1 Lite bỏ qua ô này; Omni có ô Bắt đầu/Kết thúc
              (đang thử nghiệm, 24 credit cho clip cuối).
            </p>
          )}
          <Checkbox label="Nội suy 24 → 30 FPS bằng CPU" checked={interpolate} onChange={setInterpolate} />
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
                Ước tính <strong>{plan.clips} clip</strong> Veo (~{rounds} lượt × {perRound} video) → source ≈ {Math.floor(plan.seconds / 60)}p
                {Math.floor(plan.seconds % 60)}s{CREDITS[model] !== undefined && <>, khoảng <strong>{plan.clips * CREDITS[model]!} tín dụng</strong></>}.
                Có thể cần thêm lượt (clip lỗi được tạo bù) để đủ thời lượng.
              </p>
              <p className="mt-1 text-xs text-slate-500">
                Tạo đủ clip cho cả thời lượng đã chọn, không lặp lại source.
                {chain && ' Cuối video được nối mượt về khung đầu.'}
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
            <span className="ml-auto text-xs font-normal text-slate-400">{aspect} · {perRound} video/lượt</span>
          </button>
          {advanced && (
            <div className="grid grid-cols-1 gap-4 border-t border-slate-200 p-4 sm:grid-cols-2 lg:grid-cols-3 dark:border-slate-800">
              <SelectField label="Tỉ lệ khung" value={aspect} onChange={(v) => setAspect(v as '9:16' | '16:9')}
                options={[{ label: 'Dọc 9:16', value: '9:16' }, { label: 'Ngang 16:9', value: '16:9' }]} />
              {!chain && <>
              <SelectField label="Số video mỗi lượt" value={String(outputs)} onChange={(v) => setOutputs(Number(v))}
                options={[1, 2, 3, 4].map((n) => ({ label: String(n), value: String(n) }))} />
              {mode === 'reverse' && <>
              <TextField label="Giữ mỗi clip (giây)" type="number" step="0.01" min={3} max={8} value={keepSeconds}
                onChange={(e) => setKeepSeconds(Number(e.target.value))} hint="7:19 trên CapCut (30 fps) = 7,63 giây" />
              <SelectField label="Điểm quay đầu" value={String(turnMin)} onChange={(v) => setTurnMin(Number(v))}
                options={[
                  { label: 'Tự chọn lúc chậm nhất từ giây 6 (mượt, ~+25% clip)', value: '6' },
                  { label: 'Tự chọn từ giây 5 (mượt nhất, ~+35% clip)', value: '5' },
                  { label: 'Cắt cứng ở "Giữ mỗi clip" (như CapCut 7:19, ít clip nhất)', value: '0' },
                ]} />
              </>}
              <TextField label="Hoà trộn ở mối nối (khung)" type="number" min={0} max={12} value={blend}
                onChange={(e) => setBlend(Number(e.target.value))} hint="0 = nối thẳng; 2 = mượt hơn khi clip lệch nhẹ" />
              </>}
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
