import { useCallback, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { FileText, ListVideo, Sparkles } from 'lucide-react'
import { usePolling } from '../../hooks/usePolling'
import { getVeoStatus, type VeoStatus } from '../../api/veo'
import { BrowserCard } from './BrowserCard'
import { CreateVeoTab } from './CreateVeoTab'
import { VeoJobsTab } from './VeoJobsTab'
import { PromptsTab } from './PromptsTab'

const TABS = [
  { key: 'create', label: 'Tạo source', icon: Sparkles },
  { key: 'jobs', label: 'Danh sách', icon: ListVideo },
  { key: 'prompts', label: 'Mẫu prompt', icon: FileText },
] as const
type TabKey = (typeof TABS)[number]['key']

/** Tạo source người mẫu bằng Veo 3 trên Google Flow: ảnh -> nhiều clip 8s -> nối tiếp hoặc đảo chiều thành source dài. */
export default function VeoPage() {
  const [params, setParams] = useSearchParams()
  const tab: TabKey = (TABS.find((t) => t.key === params.get('tab'))?.key ?? 'create') as TabKey
  const [status, setStatus] = useState<VeoStatus | null>(null)
  const loadStatus = useCallback(() => getVeoStatus().then(setStatus).catch(() => undefined), [])
  usePolling(loadStatus, 10_000)
  const go = (key: TabKey) => setParams(key === 'create' ? {} : { tab: key })

  return (
    <div className="flex h-full flex-col">
      <div className="mb-4 flex shrink-0 gap-1 overflow-x-auto border-b border-slate-200 dark:border-slate-800">
        {TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            title={t.label}
            onClick={() => go(t.key)}
            className={`-mb-px flex shrink-0 items-center gap-1.5 whitespace-nowrap border-b-2 px-3 sm:px-4 py-2.5 text-sm font-medium transition-colors ${
              tab === t.key
                ? 'border-brand-500 text-brand-600 dark:text-brand-400'
                : 'border-transparent text-slate-500 hover:text-slate-700 dark:hover:text-slate-300'
            }`}
          >
            <t.icon className="h-4 w-4 shrink-0" />
            <span className="hidden sm:inline">{t.label}</span>
          </button>
        ))}
      </div>
      <div className="min-h-0 flex-1 space-y-4">
        {tab === 'create' && (
          <>
            <BrowserCard status={status} onChanged={setStatus} />
            <CreateVeoTab status={status} onCreated={() => go('jobs')} />
          </>
        )}
        {tab === 'jobs' && <VeoJobsTab />}
        {tab === 'prompts' && <PromptsTab />}
      </div>
    </div>
  )
}
