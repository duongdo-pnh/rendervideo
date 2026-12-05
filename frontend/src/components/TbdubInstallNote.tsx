import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, RotateCcw } from 'lucide-react'
import { Button } from './Button'
import { Spinner } from './Spinner'
import { useNotify } from './notifications/NotificationProvider'
import { getTbdubInfo, startTbdubInstall } from '../api/engines'
import { ApiError } from '../api/client'
import type { TbdubInfo } from '../types/api'

const POLL_MS = 15_000

/**
 * One line under the Engine field while TBDub is missing on a machine that can run it. After an update the app
 * installs it by itself in the background (tbdub_setup.auto_start); this follows that install, offers a retry when
 * it failed, and calls onInstalled once the engine is usable (so the Engine field can offer it). Nothing is shown
 * once installed, or on GPUs that can never run TBDub.
 */
export function TbdubInstallNote({ onInstalled }: { onInstalled: () => void }) {
  const notify = useNotify()
  const [info, setInfo] = useState<TbdubInfo | null>(null)
  const [starting, setStarting] = useState(false)
  const wasMissing = useRef(false)
  const onInstalledRef = useRef(onInstalled)
  onInstalledRef.current = onInstalled

  const load = useCallback(() => {
    getTbdubInfo()
      .then((next) => {
        if (next.available && wasMissing.current) onInstalledRef.current()
        wasMissing.current = !next.available
        setInfo(next)
      })
      .catch(() => {
        // Older backend or a transient error: say nothing rather than a wrong warning.
      })
  }, [])

  useEffect(load, [load])

  const running = info?.install.state === 'running'
  useEffect(() => {
    if (!running) return
    const id = window.setInterval(load, POLL_MS)
    return () => window.clearInterval(id)
  }, [running, load])

  if (!info || !info.supported || info.available) return null
  const s = info.install

  const retry = async () => {
    setStarting(true)
    try {
      await startTbdubInstall()
      load()
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không bắt đầu cài TBDub được.')
    } finally {
      setStarting(false)
    }
  }

  if (running) {
    return (
      <p className="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
        <Spinner className="h-3.5 w-3.5 shrink-0" />
        <span>
          Máy đang tự cài engine TBDub ở chế độ nền — bước {s.step}/{s.total}: {s.label}
          {s.downloaded_gb != null && ` (${s.downloaded_gb.toFixed(1)} / ${s.models_gb.toFixed(0)} GB)`}. TBDub sẽ có
          trong danh sách Engine khi cài xong.
        </span>
      </p>
    )
  }

  if (s.state === 'failed' || s.state === 'not_installed') {
    return (
      <div className="flex flex-wrap items-center gap-3 text-xs text-amber-700 dark:text-amber-400">
        <span className="flex items-start gap-1.5">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          {s.state === 'failed'
            ? `Cài TBDub bị lỗi: ${s.message ?? 'xem logs/tbdub-setup.log'}. Phần đã tải được giữ lại.`
            : info.reason ?? 'Chưa cài TBDub.'}
        </span>
        <Button loading={starting} onClick={retry}>
          <RotateCcw className="h-3.5 w-3.5" /> {s.state === 'failed' ? 'Cài lại TBDub' : 'Cài TBDub'}
        </Button>
      </div>
    )
  }

  return null
}
