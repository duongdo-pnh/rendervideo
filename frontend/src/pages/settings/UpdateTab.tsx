import { useState } from 'react'
import { CloudDownload, ExternalLink, RefreshCw } from 'lucide-react'
import { Card } from '../../components/Card'
import { CardHeader } from '../../components/CardHeader'
import { Button } from '../../components/Button'
import { Checkbox } from '../../components/form/Checkbox'
import { useNotify } from '../../components/notifications/NotificationProvider'
import { checkForUpdate, getUpdateStatus, installUpdate, setAutoUpdate } from '../../api/update'
import { ApiError } from '../../api/client'
import { usePolling } from '../../hooks/usePolling'
import type { UpdateStatus } from '../../types/api'

const STATE_LABEL: Record<UpdateStatus['state'], string> = {
  idle: 'Đang dùng bản mới nhất',
  available: 'Có bản mới',
  downloading: 'Đang tải bản mới',
  waiting: 'Chờ render đang chạy xong để cập nhật',
  applying: 'Đang cài bản mới',
  failed: 'Cập nhật lỗi',
  partial: 'Đã lên bản mới, nhưng vỏ app chưa cập nhật',
  disabled: 'Máy này không tự cập nhật',
}

const BUSY: UpdateStatus['state'][] = ['downloading', 'waiting', 'applying']

function isNewer(a?: string | null, b?: string | null) {
  if (!a) return false
  if (!b) return true
  const pa = a.split('.').map(Number)
  const pb = b.split('.').map(Number)
  for (let i = 0; i < 3; i++) {
    if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) > (pb[i] || 0)
  }
  return false
}

function when(iso?: string | null) {
  if (!iso) return null
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('vi-VN')
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-0.5 sm:flex-row sm:gap-4">
      <div className="w-48 shrink-0 text-sm text-slate-500">{label}</div>
      <div className="min-w-0 text-sm text-slate-800 dark:text-slate-200">{children}</div>
    </div>
  )
}

/** Settings > Cập nhật: what app_updater.py sees on the Drive update folder, auto-update on/off,
 * check now, update now. */
export function UpdateTab() {
  const notify = useNotify()
  const [status, setStatus] = useState<UpdateStatus | null>(null)
  const [busy, setBusy] = useState<'auto' | 'check' | 'install' | null>(null)

  usePolling(() => getUpdateStatus().then(setStatus).catch(() => {}), 5_000)

  const run = async (kind: 'auto' | 'check' | 'install', call: () => Promise<UpdateStatus>, done: string) => {
    setBusy(kind)
    try {
      setStatus(await call())
      notify.success(done)
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không thực hiện được.')
    } finally {
      setBusy(null)
    }
  }

  if (!status) {
    return (
      <Card>
        <p className="text-sm text-slate-500">Đang tải…</p>
      </Card>
    )
  }

  const disabled = status.state === 'disabled'
  const inProgress = BUSY.includes(status.state)
  const newer = isNewer(status.latest, status.installed)
  const target = status.state === 'idle' ? null : status.version
  const tone =
    status.state === 'failed'
      ? 'text-rose-600'
      : status.state === 'idle'
        ? 'text-emerald-600 dark:text-emerald-400'
        : 'text-amber-600 dark:text-amber-400'

  return (
    <Card className="!p-0 overflow-hidden">
      <CardHeader icon={CloudDownload} title="Cập nhật phần mềm" />
      <div className="space-y-4 p-5">
        <p className="text-sm text-slate-500">
          Máy tự xem thư mục cập nhật trên Google Drive mỗi 10 phút. Có bản <code>.deb</code> mới hơn thì tải về, chờ
          render đang chạy xong (không cắt ngang job nào), rồi cài và khởi động lại phần mềm.
        </p>

        <div className="space-y-2.5">
          <Row label="Đang chạy">
            <strong>v{status.installed ?? '—'}</strong>
          </Row>
          <Row label="Bản mới nhất trên Drive">
            {status.latest ? (
              <span className={newer ? 'font-semibold text-amber-600 dark:text-amber-400' : ''}>
                v{status.latest}
                {newer ? ' — sẵn sàng cập nhật' : ''}
              </span>
            ) : (
              <span className="text-slate-400">{status.checked_at ? 'chưa có bản nào' : 'chưa kiểm tra'}</span>
            )}
            {status.checked_at && <span className="ml-2 text-xs text-slate-400">kiểm tra lúc {when(status.checked_at)}</span>}
          </Row>
          <Row label="Trạng thái">
            <span className={tone}>
              {STATE_LABEL[status.state]}
              {target ? ` v${target}` : ''}
            </span>
            {status.message && status.state !== 'idle' && (
              <div className="mt-0.5 break-words text-xs text-slate-500">{status.message}</div>
            )}
            {status.check_error && (
              <div className="mt-0.5 break-words text-xs text-rose-600">Lần kiểm tra gần nhất lỗi: {status.check_error}</div>
            )}
            {!disabled && !status.running && (
              <div className="mt-0.5 text-xs text-rose-600">
                Tiến trình cập nhật chưa chạy — mở lại app hoặc khởi động lại máy.
              </div>
            )}
          </Row>
          {status.folder_url && (
            <Row label="Thư mục cập nhật">
              <a href={status.folder_url} target="_blank" rel="noreferrer"
                 className="inline-flex items-center gap-1 text-brand-600 hover:underline dark:text-brand-400">
                Mở trên Google Drive <ExternalLink className="h-3.5 w-3.5" />
              </a>
            </Row>
          )}
        </div>

        <div className="border-t border-slate-200 pt-4 dark:border-slate-800">
          <Checkbox
            label="Tự động cập nhật khi có bản mới (chờ render đang chạy xong rồi mới cập nhật)"
            checked={status.auto}
            onChange={(on) =>
              !disabled &&
              busy === null &&
              void run('auto', () => setAutoUpdate(on), on ? 'Đã bật tự động cập nhật.' : 'Đã tắt tự động cập nhật.')
            }
          />
          {!status.auto && (
            <p className="mt-1 pl-6 text-xs text-slate-500">
              Đang tắt: máy vẫn kiểm tra và báo có bản mới, chỉ cài khi bạn bấm <strong>Cập nhật ngay</strong>.
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <Button
            loading={busy === 'check'}
            disabled={disabled || inProgress || busy !== null}
            onClick={() => run('check', checkForUpdate, 'Đang kiểm tra bản mới…')}
          >
            <RefreshCw className="h-3.5 w-3.5" /> Kiểm tra ngay
          </Button>
          <Button
            variant="primary"
            loading={busy === 'install'}
            disabled={disabled || inProgress || !newer || busy !== null}
            onClick={() =>
              run('install', installUpdate, `Sẽ cập nhật lên v${status.latest} khi render đang chạy xong.`)
            }
          >
            <CloudDownload className="h-3.5 w-3.5" /> Cập nhật ngay
          </Button>
          {inProgress && <span className="text-sm text-amber-600 dark:text-amber-400">Đang cập nhật — giữ máy bật.</span>}
        </div>
      </div>
    </Card>
  )
}
