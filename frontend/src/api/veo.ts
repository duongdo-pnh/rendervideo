import { api } from './client'

export type VeoGender = 'nu' | 'nam'
export type VeoPose = 'dung' | 'ngoi'

export interface VeoOptions {
  gioi_tinh: VeoGender
  tu_the: VeoPose
  cam_san_pham: boolean
  nhay_cam: boolean
  ghi_chu: string
}

export type VeoModel = 'lite' | 'fast' | 'quality' | 'omni'
/** original: mọi clip từ ảnh gốc, nối bằng nội suy; continuation: nối tiếp; hybrid/reverse: đảo chiều. */
export type VeoMode = 'original' | 'reverse' | 'continuation' | 'hybrid' | 'pool' | 'loop'

export interface VeoSettings {
  mode?: VeoMode
  interpolate?: boolean
  clean_logo?: boolean
  aspect: '9:16' | '16:9'
  model: VeoModel
  /** Nối tiếp: model clip quay về ảnh gốc (Omni bám khung “Kết thúc”). */
  final_model?: VeoModel
  /** Nối tiếp: cứ N clip thì clip thứ N quay về ảnh gốc (Omni) và clip sau bắt đầu lại từ ảnh gốc; 0/thiếu = tắt. */
  reset_every?: number
  /** Nối tiếp: sửa ảnh nối bằng Nano Banana (giữ tư thế, đưa mặt/màu về ảnh gốc) trước mỗi clip. */
  regen_frames?: boolean
  /** false = không hỏi agent Antigravity (ảnh nối, động tác, chỗ nối); thiếu = bật. */
  seam_agent?: boolean
  lite_only?: boolean
  agent_cuts?: boolean
  outputs: number
  keep_seconds: number
  blend_frames: number
  /** Điểm quay đầu tự chọn (lúc người mẫu chậm nhất) từ giây này tới keep_seconds; 0 = cắt cứng ở keep_seconds. */
  turn_min_seconds?: number
}

export interface VeoBrowser {
  chrome: boolean
  running: boolean
  mode: 'visible' | 'headless' | null
  display: boolean
  logged_in: boolean | null
  checked_at: number | null
}

export interface VeoStatus {
  browser: VeoBrowser
  playwright: boolean
  worker: boolean
  flow_url: string
  /** Nhận job engine veo từ akali: công tắc của máy + lý do chưa nhận được (null = sẵn sàng). */
  akali?: { enabled: boolean; reason: string | null }
  defaults: VeoSettings & { target_seconds: number }
}

export interface VeoClip {
  file: string
  url: string
  use: boolean
  generation?: number
  policy_level?: number
  /** Kết quả tự kiểm: khung đầu so với ảnh gốc (start), bước nhảy lớn nhất (jump, ở giây jump_at), chuyển động (motion). */
  motion_prompt?: string
  qa?: VeoCheck & { keep_frames?: number; tracking?: boolean; start?: number; turn?: number; turn_speed?: number; face?: number | null; face_ref?: number | null; face_median?: number | null; anchor_agent?: { choice: number; options: number; motion: string; reason: string } }
}

export interface VeoCheck {
  ok: boolean
  problem: string | null
  jump?: number
  jump_at?: number
  motion?: number
  error?: string
}

export type VeoJobStatus = 'pending' | 'running' | 'assembling' | 'reassemble' | 'done' | 'failed' | 'cancelled'

export interface VeoJob {
  id: number
  name: string
  status: VeoJobStatus
  message: string | null
  error: string | null
  options: VeoOptions
  prompt: string
  template_id: number | null
  target_seconds: number
  settings: VeoSettings
  clips_needed: number
  clips: VeoClip[]
  policy_failures: number
  generations: number
  image_url: string
  output_url: string | null
  output_info: { duration: number; clips_used: number; pairs: number; width: number; height: number; check?: VeoCheck } | null
  debug_url: string | null
  /** Đẩy source lên Google Drive (như job render): link khi xong, pending khi đang chờ/thử lại. */
  drive_link: string | null
  drive_error: string | null
  drive_pending: boolean
  drive_next_at: string | null
  created_at: string
  updated_at: string
}

export interface VeoPromptTemplate {
  id: number
  name: string
  body: string
  is_default: number
}

export interface VeoPromptList {
  prompts: VeoPromptTemplate[]
  placeholders: { key: string; note: string }[]
  policy_notes: string[]
}

export const getVeoStatus = () => api.get<VeoStatus>('/api/veo/status')
export const openVeoBrowser = () => api.post<VeoStatus>('/api/veo/browser/open')
export const checkVeoLogin = () => api.post<VeoStatus>('/api/veo/browser/check')
export const setVeoAkali = (enabled: boolean) => api.post<VeoStatus>('/api/veo/akali', { enabled })
export const closeVeoBrowser = () => api.post<VeoStatus>('/api/veo/browser/close')

export const listVeoPrompts = () => api.get<VeoPromptList>('/api/veo/prompts')
export const saveVeoPrompt = (body: { id?: number; name: string; body: string; is_default: boolean }) =>
  api.post<VeoPromptTemplate>('/api/veo/prompts', body)
export const deleteVeoPrompt = (id: number) => api.del<{ ok: boolean }>(`/api/veo/prompts/${id}`)
export const previewVeoPrompt = (body: { template_id?: number | null; body?: string; options: VeoOptions }) =>
  api.post<{ prompt: string; first_send: string }>('/api/veo/prompt/preview', body)

export const createVeoJob = (form: FormData) => api.postForm<VeoJob>('/api/veo/jobs', form)
export const listVeoJobs = () => api.get<{ jobs: VeoJob[] }>('/api/veo/jobs')
export const cancelVeoJob = (id: number) => api.post<VeoJob>(`/api/veo/jobs/${id}/cancel`)
export const retryVeoJob = (id: number) => api.post<VeoJob>(`/api/veo/jobs/${id}/retry`)
export const moreVeoClips = (id: number, count: number) => api.post<VeoJob>(`/api/veo/jobs/${id}/more`, { count })
export const reassembleVeoJob = (
  id: number,
  body: { use: string[]; interpolate?: boolean; clean_logo?: boolean; target_seconds?: number; keep_seconds?: number; blend_frames?: number; turn_min_seconds?: number },
) => api.post<VeoJob>(`/api/veo/jobs/${id}/assemble`, body)
export const pushVeoToDrive = (id: number) => api.post<VeoJob>(`/api/veo/jobs/${id}/drive`)
export const deleteVeoJob = (id: number) => api.del<{ ok: boolean }>(`/api/veo/jobs/${id}`)
