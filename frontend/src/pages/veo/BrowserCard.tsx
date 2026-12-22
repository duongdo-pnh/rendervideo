import { useState } from 'react'
import { AlertTriangle, CheckCircle2, Globe, LogIn, RefreshCw, XCircle } from 'lucide-react'
import { Card } from '../../components/Card'
import { CardHeader } from '../../components/CardHeader'
import { Badge } from '../../components/Badge'
import { Button } from '../../components/Button'
import { useNotify } from '../../components/notifications/NotificationProvider'
import { ApiError } from '../../api/client'
import { Checkbox } from '../../components/form/Checkbox'
import { checkVeoLogin, closeVeoBrowser, openVeoBrowser, setVeoAkali, type VeoStatus } from '../../api/veo'

/** Chrome riêng của Veo: người dùng tự đăng nhập Google một lần, app dùng lại phiên đó cho mọi job. */
export function BrowserCard({ status, onChanged }: { status: VeoStatus | null; onChanged: (s: VeoStatus) => void }) {
  const notify = useNotify()
  const [busy, setBusy] = useState<'open' | 'check' | 'close' | 'akali' | null>(null)
  const run = async (kind: 'open' | 'check' | 'close') => {
    setBusy(kind)
    try {
      const fn = kind === 'open' ? openVeoBrowser : kind === 'check' ? checkVeoLogin : closeVeoBrowser
      const s = await fn()
      onChanged(s)
      if (kind === 'open') notify.success('Đã mở Chrome ở trang Flow — đăng nhập Google rồi bấm “Kiểm tra đăng nhập”.')
      if (kind === 'check' && s.browser.logged_in) notify.success('Flow đã đăng nhập — Chrome chuyển sang chạy nền, sẵn sàng tạo video.')
      if (kind === 'check' && !s.browser.logged_in) notify.error('Flow chưa đăng nhập — bấm “Mở trình duyệt” và đăng nhập Google.')
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không thực hiện được.')
    } finally {
      setBusy(null)
    }
  }

  const toggleAkali = async (enabled: boolean) => {
    setBusy('akali')
    try {
      onChanged(await setVeoAkali(enabled))
      notify.success(enabled ? 'Đã bật: máy nhận job Veo từ akali khi đủ điều kiện.' : 'Đã tắt nhận job Veo từ akali.')
    } catch (err) {
      notify.error(err instanceof ApiError ? err.message : 'Không lưu được.')
    } finally {
      setBusy(null)
    }
  }

  const b = status?.browser
  const problems: string[] = []
  if (status && !status.playwright) problems.push('Máy chưa có thư viện Playwright — chờ app tự cập nhật xong (hoặc cài lại môi trường).')
  if (b && !b.chrome) problems.push('Máy chưa cài Google Chrome / Chromium.')
  if (status && !status.worker) problems.push('Worker Veo chưa chạy — mở lại app để khởi động.')

  return (
    <Card className="!p-0">
      <CardHeader icon={Globe} title="Kết nối Google Flow (Veo 3)" />
      <div className="space-y-3 p-5 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          {!b ? (
            <Badge>Đang kiểm tra…</Badge>
          ) : b.logged_in ? (
            <Badge tone="success" icon={CheckCircle2}>Đã đăng nhập Flow</Badge>
          ) : b.logged_in === false ? (
            <Badge tone="error" icon={XCircle}>Chưa đăng nhập Google</Badge>
          ) : (
            <Badge tone="warning" icon={AlertTriangle}>Chưa kiểm tra đăng nhập</Badge>
          )}
          {b && <Badge tone={b.running ? 'brand' : 'neutral'}>{b.running ? (b.mode === 'headless' ? 'Chrome chạy ẩn' : 'Chrome đang mở') : 'Chrome đang tắt'}</Badge>}
        </div>
        <p className="text-xs text-slate-500">
          Lần đầu: bấm <strong>Mở trình duyệt</strong>, đăng nhập tài khoản Google có gói dùng được Flow (Google AI Pro / Ultra),
          rồi bấm <strong>Kiểm tra đăng nhập</strong>. App tự lưu phiên đăng nhập trong hồ sơ Chrome riêng; job dùng credit
          Flow của tài khoản đó. Kiểm tra xong, cửa sổ tự đóng và Chrome chạy nền (ẩn) cho mọi job.
        </p>
        {problems.map((p) => (
          <p key={p} className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" /> {p}
          </p>
        ))}
        {b && !b.display && (
          <p className="text-xs text-slate-400">Không thấy màn hình đăng nhập Ubuntu: chỉ mở được cửa sổ đăng nhập khi có người đăng nhập vào máy.</p>
        )}
        {status?.akali && (
          <div className="space-y-1 rounded-lg border border-slate-200 p-3 dark:border-slate-800">
            <Checkbox label="Nhận job Veo từ akali" checked={status.akali.enabled}
              onChange={(v) => toggleAkali(v)} />
            <p className="text-xs text-slate-500">
              Job dùng credit Flow của tài khoản đang đăng nhập ở máy này; source tự đẩy lên Drive (folder veo__job&lt;id&gt;).
            </p>
            {status.akali.enabled && (
              status.akali.reason ? (
                <p className="flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" /> Chưa nhận được: {status.akali.reason}
                </p>
              ) : (
                <p className="flex items-center gap-1.5 text-xs text-emerald-600">
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0" /> Sẵn sàng — lần hỏi việc tới máy sẽ nhận job Veo
                </p>
              )
            )}
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <Button variant="primary" loading={busy === 'open'} disabled={!!busy || (b ? !b.chrome : false)} onClick={() => run('open')}>
            <LogIn className="h-3.5 w-3.5" /> Mở trình duyệt
          </Button>
          <Button loading={busy === 'check'} disabled={!!busy || (status ? !status.playwright : false)} onClick={() => run('check')}>
            <RefreshCw className="h-3.5 w-3.5" /> Kiểm tra đăng nhập
          </Button>
          {b?.running && (
            <Button variant="ghost" loading={busy === 'close'} disabled={!!busy} onClick={() => run('close')}>
              Đóng trình duyệt
            </Button>
          )}
        </div>
      </div>
    </Card>
  )
}
