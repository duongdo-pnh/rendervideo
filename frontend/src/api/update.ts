import { api } from './client'
import type { UpdateStatus } from '../types/api'

const BASE = '/api/update'

/** Self-update state (app_updater.py): new .deb found on the Drive update folder, waiting, applying... */
export function getUpdateStatus(): Promise<UpdateStatus> {
  return api.get(BASE)
}

export function setAutoUpdate(auto: boolean): Promise<UpdateStatus> {
  return api.post(`${BASE}/settings`, { auto })
}

/** Wake the updater to read the Drive folder now instead of at its next 10-minute check. */
export function checkForUpdate(): Promise<UpdateStatus> {
  return api.post(`${BASE}/check`)
}

/** Install the newest release now — also when automatic updates are off. */
export function installUpdate(): Promise<UpdateStatus> {
  return api.post(`${BASE}/install`)
}
