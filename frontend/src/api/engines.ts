import { api } from './client'
import type {
  DeletedJobsResponse, TbdubInfo, Wan2Info, Wan2InstallStatus, Wan2Plate, Wan2PlateLookup, Wan2ServerStatus, Wan2StopResponse,
} from '../types/api'

const BASE = '/api/engines/wan2'

export function getWan2Info(): Promise<Wan2Info> {
  return api.get(BASE)
}

export function getWan2Server(): Promise<Wan2ServerStatus> {
  return api.get(`${BASE}/server`)
}

export function stopWan2Server(): Promise<Wan2StopResponse> {
  return api.post(`${BASE}/server/stop`)
}

export function listPlates(): Promise<Wan2Plate[]> {
  return api.get(`${BASE}/plates`)
}

export function deletePlate(id: string): Promise<DeletedJobsResponse> {
  return api.del(`${BASE}/plates/${id}`)
}

export function plateImageUrl(id: string, kind: 'plate' | 'source' = 'plate'): string {
  return `${BASE}/plates/${id}/image?kind=${kind}`
}

/** Whether this character image already has a saved clean background (no ~7 min FireRed wait). */
export function lookupPlate(image: File): Promise<Wan2PlateLookup> {
  const form = new FormData()
  form.append('image', image)
  return api.postForm(`${BASE}/plates/lookup`, form)
}

/** Start (or retry) the background install of the engine; it also starts by itself at app start. */
export function startWan2Install(): Promise<Wan2InstallStatus> {
  return api.post(`${BASE}/install`)
}

/** TBDub lip-sync engine: availability and its automatic install. */
export function getTbdubInfo(): Promise<TbdubInfo> {
  return api.get('/api/engines/tbdub')
}

/** Start (or retry) the background install of TBDub; it also starts by itself at app start. */
export function startTbdubInstall(): Promise<Wan2InstallStatus> {
  return api.post('/api/engines/tbdub/install')
}
