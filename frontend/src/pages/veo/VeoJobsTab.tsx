import { Checkbox } from '../../components/form/Checkbox'
import { useCallback, useRef, useState } from 'react'
import { AlertTriangle, Ban, CheckCircle2, ChevronDown, ChevronRight, Cloud, CloudOff, CloudUpload, Download, Film, Image as ImageIcon, Layers, Loader2, Plus, RotateCcw, Trash2 } from 'lucide-react'
import { Card } from '../../components/Card'
import { Badge } from '../../components/Badge'
import { Button } from '../../components/Button'
import { Spinner } from '../../components/Spinner'
import { useConfirm } from '../../components/ConfirmDialog'
import { useNotify } from '../../components/notifications/NotificationProvider'
import { usePolling } from '../../hooks/usePolling'
import { ApiError } from '../../api/client'
import {
  cancelVeoJob,
  deleteVeoJob,
  listVeoJobs,
  moreVeoClips,
  pushVeoToDrive,
  reassembleVeoJob,
  retryVeoJob,
  type VeoJob,
  type VeoJobStatus,
} from '../../api/veo'

const STATUS: Record<VeoJobStatus, { label: string; tone: 'neutral' | 'brand' | 'success' | 'error' | 'warning' }> = {
  pending: { label: 'Chờ', tone: 'neutral' },
  running: { label: 'Đang tạo clip', tone: 'brand' },
  assembling: { label: 'Đang ghép', tone: 'brand' },
  reassemble: { label: 'Chờ ghép lại', tone: 'neutral' },
  done: { label: 'Xong', tone: 'success' },
  failed: { label: 'Lỗi', tone: 'error' },
  cancelled: { label: 'Đã huỷ', tone: 'warning' },
}
const STOPPED: VeoJobStatus[] = ['done', 'failed', 'cancelled']


const MODEL_NAMES: Record<string, string> = { lite: 'Veo 3.1 Lite', fast: 'Veo Fast', quality: 'Veo Quality', omni: 'Omni 1.2 Flash' }

export function VeoJobsTab() {
  const [jobs, setJobs] = useState<VeoJob[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const load = useCallback(
    () =>
      listVeoJobs()
        .then((r) => {
          setJobs(r.jobs)
          setError(null)
        })
        .catch((err) => setError(err instanceof ApiError ? err.message : 'Không tải được danh sách.')),
    [],
  )
  const active = !!jobs?.some((j) => !STOPPED.includes(j.status))
  usePolling(load, active ? 3_000 : 10_000)

  if (error) return <Card><p className="text-sm text-rose-600">{error}</p></Card>
  if (!jobs) return <Spinner className="mx-auto my-24 h-6 w-6 text-slate-400" />
  if (!jobs.length)
    return (
      <Card>
        <p className="py-10 text-center text-sm text-slate-500">Chưa có source nào. Tạo ở tab “Tạo source”.</p>
      </Card>
    )
  return (
    <div className="space-y-4 pb-6">
      {jobs.map((j) => (
        // Key đổi khi danh sách clip / thời lượng đổi (tạo thêm, ghép lại xong): lựa chọn trong thẻ dựng lại theo dữ liệu mới.
        <JobCard key={`${j.id}|${j.clips.map((c) => `${c.file}:${c.use}`).join(',')}|${j.target_seconds}`} job={j} onChanged={load} />
      ))}
    </div>
  )
}

function JobCard({ job, onChanged }: { job: VeoJob; onChanged: () => void }) {
  const notify = useNotify()
  const confirm = useConfirm()
  const [busy, setBusy] = useState<string | null>(null)
  const [use, setUse] = useState<Set<string>>(() => new Set(job.clips.filter((c) => c.use).map((c) => c.file)))
  const chain = job.settings.mode === 'continuation'
  const original = job.settings.mode === 'original'
  const canReview = chain || job.settings.mode === 'loop' || job.settings.mode === 'pool'
  const [review, setReview] = useState(canReview && job.settings.smart_seams !== false)
  const [agy, setAgy] = useState(job.settings.seam_agent !== false)
  const player = useRef<HTMLVideoElement>(null)
  const loopAt = useRef<number | null>(null)
  const [selected, setSelected] = useState<number | null>(null)
  const watch = (seconds: number | null) => {
    const video = player.current
    if (!video) return
    loopAt.current = seconds
    setSelected(seconds)
    video.playbackRate = seconds === null ? 1 : 0.5
    if (seconds !== null) video.currentTime = Math.max(0, seconds - 1)
    void video.play().catch(() => undefined)
  }
  const [cleanLogo, setCleanLogo] = useState(!!job.settings.clean_logo)
  const [target, setTarget] = useState(job.target_seconds)
  const [showPrompt, setShowPrompt] = useState(false)
  const stopped = STOPPED.includes(job.status)
  const st = STATUS[job.status]

  const act = async (key: string, fn: () => Promise<unknown>, ok?: string) => {
    setBusy(key)
    try {
      await fn()
      if (ok) notify.success(ok)
      onChanged()
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không thực hiện được.')
    } finally {
      setBusy(null)
    }
  }
  const remove = async () => {
    if (await confirm({ message: `Xoá source “${job.name}” cùng toàn bộ clip đã tạo? Không thể hoàn tác.`, confirmLabel: 'Xoá' }))
      void act('delete', () => deleteVeoJob(job.id))
  }
  const toggle = (file: string) =>
    setUse((s) => {
      const n = new Set(s)
      if (n.has(file)) n.delete(file)
      else n.add(file)
      return n
    })
  const selectionChanged =
    review !== !!job.settings.smart_seams || agy !== (job.settings.seam_agent !== false) ||
    !!job.settings.interpolate || cleanLogo !== !!job.settings.clean_logo ||  // job cũ 30 FPS: ghép lại ra 24 FPS
    job.clips.some((c) => c.use !== use.has(c.file)) || Math.abs(target - job.target_seconds) > 0.01

  const good = job.clips.filter((c) => c.use).length
  const bad = job.clips.filter((c) => c.qa && !c.qa.ok).length
  const progress = Math.min(good, job.clips_needed)

  return (
    <Card className="!p-0">
      <div className="flex flex-col gap-4 p-4 sm:flex-row">
        <img src={job.image_url} alt="" className="h-32 w-24 shrink-0 rounded-lg border border-slate-200 object-cover dark:border-slate-800" />
        <div className="min-w-0 flex-1 space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="truncate text-sm font-semibold text-slate-800 dark:text-slate-100">#{job.id} · {job.name}</h3>
            <Badge tone={st.tone} icon={job.status === 'running' || job.status === 'assembling' ? Loader2 : job.status === 'done' ? CheckCircle2 : undefined} spin={job.status === 'running' || job.status === 'assembling'}>
              {st.label}
            </Badge>
            <span className="text-xs text-slate-400">{job.created_at}</span>
          </div>
          <p className="text-xs text-slate-500">
            {job.settings.mode === 'loop' ? 'Vòng Omni (bắt đầu và kết thúc ở ảnh gốc)' : job.settings.mode === 'pool' ? 'Ghép đoạn từ ảnh gốc' : original ? 'Từ ảnh gốc' : chain ? (job.settings.reset_every ? `Nối tiếp, cứ ${job.settings.reset_every} clip quay về ảnh gốc` : 'Nối tiếp') : job.settings.mode === 'hybrid' ? 'Đảo chiều MediaPipe' : 'Xuôi + đảo ngược'} · {job.settings.interpolate ? 30 : 24} FPS{job.settings.clean_logo && ' · Xử lý nền xanh'}{job.settings.regen_frames && ' · Sửa ảnh nối (Nano Banana)'}{chain && job.settings.seam_agent === false && ' · Tắt agent'} · Mục tiêu {job.target_seconds}s · {progress}/{job.clips_needed} clip đạt{bad > 0 && ` (đã loại ${bad} clip lỗi)`} · {job.settings.aspect} · {MODEL_NAMES[job.settings.model] ?? job.settings.model}{job.settings.final_model && ` (quay về: ${MODEL_NAMES[job.settings.final_model] ?? job.settings.final_model})`}
            {job.generations > 0 && ` · ${job.generations} lượt gửi`}
            {job.policy_failures > 0 && ` · bị từ chối chính sách ${job.policy_failures} lần`}
          </p>
          {!stopped && (
            <div className="h-1.5 w-full max-w-md overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
              <div className="h-full bg-brand-500 transition-all" style={{ width: `${(progress / Math.max(1, job.clips_needed)) * 100}%` }} />
            </div>
          )}
          {job.message && (
            <p className={`text-xs ${job.status === 'failed' ? 'text-rose-600' : 'text-slate-600 dark:text-slate-300'}`}>
              {job.status === 'failed' && <AlertTriangle className="mr-1 inline h-3.5 w-3.5" />}
              {job.message}
            </p>
          )}
          {job.debug_url && (
            <a href={job.debug_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-xs text-brand-600 hover:underline">
              <ImageIcon className="h-3.5 w-3.5" /> Ảnh chụp màn hình Flow lúc lỗi
            </a>
          )}
          <div className="flex flex-wrap gap-2 pt-1">
            {!stopped && (
              <Button variant="ghost" loading={busy === 'cancel'} onClick={() => act('cancel', () => cancelVeoJob(job.id))}>
                <Ban className="h-3.5 w-3.5" /> Huỷ
              </Button>
            )}
            {(job.status === 'failed' || job.status === 'cancelled') && (
              <Button loading={busy === 'retry'} onClick={() => act('retry', () => retryVeoJob(job.id), 'Đã đưa lại vào hàng chờ (giữ clip đã có).')}>
                <RotateCcw className="h-3.5 w-3.5" /> Thử lại
              </Button>
            )}
            {stopped && (
              <Button loading={busy === 'more'} onClick={() => act('more', () => moreVeoClips(job.id, 2), 'Đã yêu cầu tạo thêm 2 clip.')}>
                <Plus className="h-3.5 w-3.5" /> Tạo thêm 2 clip
              </Button>
            )}
            {stopped && (
              <Button variant="ghost" loading={busy === 'delete'} onClick={remove}>
                <Trash2 className="h-3.5 w-3.5" /> Xoá
              </Button>
            )}
          </div>
        </div>
        {job.output_url && (
          <div className="w-full shrink-0 space-y-2 sm:w-48">
            <video ref={player} onTimeUpdate={(e) => {
              const at = loopAt.current
              if (at !== null && e.currentTarget.currentTime >= at + 1) e.currentTarget.currentTime = Math.max(0, at - 1)
            }} src={`${job.output_url}?v=${encodeURIComponent(job.updated_at)}`} controls preload="metadata" className="max-h-72 w-full rounded-lg bg-black" />
            <p className="text-xs text-slate-500">
              Source {job.output_info?.duration?.toFixed(1)}s · {job.output_info?.width}×{job.output_info?.height}
            </p>
            {job.output_info?.check && (
              job.output_info.check.ok ? (
                <p className="flex items-center gap-1 text-xs text-emerald-600" title={`Bước nhảy lớn nhất ${job.output_info.check.jump} ở giây ${job.output_info.check.jump_at}`}>
                  <CheckCircle2 className="h-3.5 w-3.5" /> Kiểm tra tự động chưa phát hiện nhảy hình
                </p>
              ) : (
                <p className="flex items-start gap-1 text-xs text-amber-600">
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {job.output_info.check.problem} — xem lại đoạn đó
                </p>
              )
            )}
            <a href={job.output_url} download className="inline-flex items-center gap-1.5 rounded-lg bg-brand-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-brand-700">
              <Download className="h-3.5 w-3.5" /> Tải source
            </a>
            {job.status === 'done' && (
              job.drive_link ? (
                <a href={job.drive_link} target="_blank" rel="noreferrer" className="flex items-center gap-1 text-xs text-brand-600 hover:underline dark:text-brand-400">
                  <Cloud className="h-3.5 w-3.5" /> Đã đẩy lên Drive
                </a>
              ) : job.drive_pending ? (
                <p className="flex items-start gap-1 text-xs text-amber-600" title={job.drive_error ?? ''}>
                  <CloudOff className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  {job.drive_next_at ? `Đẩy Drive lỗi, thử lại lúc ${job.drive_next_at}` : 'Đang chờ đẩy lên Drive'}
                </p>
              ) : (
                <button type="button" disabled={busy === 'drive'} title={job.drive_error ?? ''}
                  onClick={() => act('drive', () => pushVeoToDrive(job.id), 'Đã đưa source vào hàng chờ đẩy Drive.')}
                  className="flex items-center gap-1 text-xs text-slate-500 hover:text-brand-600 disabled:opacity-50">
                  <CloudUpload className="h-3.5 w-3.5" /> {job.drive_error ? 'Đẩy Drive lỗi — đẩy lại' : 'Đẩy lên Drive'}
                </button>
              )
            )}
          </div>
        )}
      </div>

      {job.output_url && job.output_info?.seams?.some(s => s.seconds != null) && (
        <div className="space-y-2 border-t border-slate-200 p-4 text-xs dark:border-slate-800">
          <strong>Xem mối nối · lặp 2 giây ở tốc độ 0,5×</strong>
          {selected !== null && <button type="button" className="ml-3 text-brand-600 underline" onClick={() => watch(null)}>Phát bình thường</button>}
          <div className="flex flex-wrap gap-2">
            {job.output_info.seams.map((s, i) => s.seconds == null ? null : (
              <button type="button" key={i} title={s.reason || s.warning} onClick={() => watch(s.seconds ?? null)}
                className={`rounded-md border px-3 py-2 ${s.warning ? 'border-amber-500 text-amber-600' : 'border-slate-300'} ${selected === s.seconds ? 'ring-2 ring-brand-500' : ''}`}>
                {s.seconds.toFixed(2)}s · {s.by === 'agent' ? 'AGY' : s.by === 'rejected' ? 'AGY loại' : 'CPU'}
                {s.option ? ` · ${s.option}/${s.options}` : ''}{s.warning && ' · Cần xem'}
              </button>
            ))}
          </div>
          {job.output_info.seams.filter(s => s.seconds === selected).map(s => (
            <p key={s.clip}>{s.previous} → {s.clip} · {s.bridge} khung chèn. {s.warning} {s.reason}</p>
          ))}
        </div>
      )}

      {job.clips.length > 0 && (
        <div className="border-t border-slate-200 p-4 dark:border-slate-800">
          <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-slate-500">
            <Film className="h-3.5 w-3.5" /> {job.clips.length} clip Veo · {chain ? 'Bỏ clip giữa chuỗi có thể làm hình bị nhảy. Ghép lại chỉ dùng các clip đã chọn một lần.' : 'Kiểm tra tay, mặt và sản phẩm trước khi ghép lại.'}
          </div>
          <div className="grid grid-cols-3 gap-2 sm:grid-cols-5 lg:grid-cols-8">
            {job.clips.map((c) => (
              <label key={c.file} title={c.qa ? (c.qa.error ? `Không tự kiểm được: ${c.qa.error}` : `Khung đầu lệch ${c.qa.start ?? '?'} · nhảy lớn nhất ${c.qa.jump ?? '?'} (giây ${c.qa.jump_at ?? '?'}) · chuyển động ${c.qa.motion ?? '?'}` +
                  (c.qa.turn ? ` · quay đầu ở giây ${c.qa.turn.toFixed(2)} (tốc độ lúc đó ${c.qa.turn_speed ?? '?'}% bình thường)` : '') +
                  (c.qa.face != null ? ` · giống mặt gốc: ảnh đầu ${c.qa.face_ref ?? '?'}, cả clip ${c.qa.face_median ?? '?'}, điểm cắt ${c.qa.face}` : '') +
                  (c.qa.anchor_agent ? ` · agent chọn ảnh nối C${c.qa.anchor_agent.choice}/${c.qa.anchor_agent.options}: ${c.qa.anchor_agent.motion}` : '')) : undefined} className={`relative cursor-pointer overflow-hidden rounded-lg border-2 ${use.has(c.file) ? 'border-brand-500' : 'border-transparent opacity-50'}`}>
                <video
                  src={c.url}
                  muted
                  loop
                  playsInline
                  preload="metadata"
                  onMouseEnter={(e) => void e.currentTarget.play().catch(() => undefined)}
                  onMouseLeave={(e) => e.currentTarget.pause()}
                  className="aspect-[9/16] w-full bg-black object-cover"
                />
                <span className="absolute left-1 top-1 flex items-center gap-1 rounded bg-black/60 px-1 text-[11px] text-white">
                  <input type="checkbox" checked={use.has(c.file)} disabled={!stopped} onChange={() => toggle(c.file)} className="h-3 w-3 accent-brand-500" />
                  {c.file.replace(/^clip_|\.mp4$/g, '')}
                </span>
                {c.qa?.ok && c.qa.keep_frames && (
                  <span className="absolute right-1 top-1 rounded bg-black/60 px-1 text-[10px] text-white">
                    {(c.qa.keep_frames / 24).toFixed(2)}s{c.qa.tracking === false && ' · theo ảnh'}
                  </span>
                )}
                {c.qa?.ok && c.qa.face != null && (
                  <span title="Độ giống mặt người mẫu ảnh gốc ở điểm cắt (1 = y hệt)" className={`absolute bottom-1 left-1 rounded px-1 text-[10px] text-white ${c.qa.face >= 0.7 ? 'bg-emerald-600/80' : c.qa.face >= 0.55 ? 'bg-amber-600/80' : 'bg-red-600/80'}`}>mặt {c.qa.face.toFixed(2)}</span>
                )}
                {c.qa?.ok && c.qa.turn && (
                  <span className="absolute right-1 top-1 rounded bg-black/60 px-1 text-[10px] text-white">↺ {c.qa.turn.toFixed(1)}s</span>
                )}
                {c.qa && !c.qa.ok && (
                  <span className="absolute inset-x-0 bottom-0 bg-rose-600/90 px-1 py-0.5 text-[10px] leading-tight text-white">
                    {c.qa.problem}
                  </span>
                )}
              </label>
            ))}
          </div>
          {stopped && (
            <div className="mt-3 flex flex-wrap items-center gap-2">
              {canReview && <>
                <Checkbox label="Dựng thử mối nối" checked={review} onChange={setReview} />
                <Checkbox label="AGY chọn cách nối" checked={agy} onChange={setAgy} />
              </>}
              <Checkbox label="Xử lý logo trên nền xanh" checked={cleanLogo} onChange={setCleanLogo} />
              <span className="text-xs text-slate-500">Thời lượng</span>
              <input type="number" min={10} max={600} value={target} onChange={(e) => setTarget(Number(e.target.value) || 0)}
                className="w-20 rounded-lg border border-slate-300 bg-white px-2 py-1 text-sm dark:border-slate-700 dark:bg-slate-900" />
              <span className="text-xs text-slate-500">giây</span>
              <Button disabled={!use.size || (!review && !selectionChanged && job.status === 'done')} loading={busy === 'assemble'}
                onClick={() => act('assemble', () => reassembleVeoJob(job.id, { use: [...use], target_seconds: target, clean_logo: cleanLogo, smart_seams: review, seam_agent: agy }), 'Đang ghép lại source.')}>
                <Layers className="h-3.5 w-3.5" /> Ghép lại với {use.size} clip
              </Button>
              {use.size > 0 && job.clips.filter((c) => use.has(c.file)).reduce((sum, c) => sum + (job.settings.mode === 'pool' ? (c.qa?.keep_frames ?? 192) / 24 : job.settings.mode === 'loop' ? ((c.qa?.keep_frames ?? 192) + 4) / 24 : original ? ((c.qa?.keep_frames ?? 168) + 12) / 24 : chain ? ((c.qa?.keep_frames ?? 192) - 1) / 24 : 2 * (c.qa?.turn ?? job.settings.keep_seconds ?? 7 + 19 / 30)), chain ? 1/24 : 0) < target && (
                <span className="text-xs text-amber-600">{chain ? 'Chưa đủ thời lượng. Dùng Tạo thêm để nối dài.' : 'Ít clip, sẽ dùng lặp lại cho đủ thời lượng.'}</span>
              )}
            </div>
          )}
        </div>
      )}

      <div className="border-t border-slate-200 px-4 py-2 dark:border-slate-800">
        <button type="button" onClick={() => setShowPrompt((s) => !s)} className="flex items-center gap-1 text-xs text-slate-500">
          {showPrompt ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />} Prompt đã dùng
        </button>
        {showPrompt && <pre className="mt-2 whitespace-pre-wrap rounded-lg bg-slate-50 p-3 text-xs text-slate-600 dark:bg-slate-800/50 dark:text-slate-300">{job.prompt}{job.clips.map(c => c.motion_prompt ? `\n\n${c.file} · ${c.motion_prompt}` : '').join('')}</pre>}
      </div>
    </Card>
  )
}
