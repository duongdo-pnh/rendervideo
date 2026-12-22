import { useEffect, useMemo, useRef, useState, type PointerEvent } from 'react'
import { BoxSelect, X } from 'lucide-react'
import { Button } from '../../components/Button'

/** [x0, y0, x1, y1] in whole % of the 5:9 frame (the job's person_box as akali sends it). */
export type PersonBox = [number, number, number, number]

/** Each side at least this many % (database.PERSON_BOX_MIN). */
const MIN_SIDE = 5

const clamp = (v: number) => Math.min(100, Math.max(0, v))

/** The box spanned by two corners, at least MIN_SIDE % each way and inside the frame. */
function span(a: [number, number], b: [number, number]): PersonBox {
  const side = (p: number, q: number): [number, number] => {
    let lo = Math.round(Math.min(p, q))
    let hi = Math.round(Math.max(p, q))
    if (hi - lo < MIN_SIDE) {
      hi = lo + MIN_SIDE
      if (hi > 100) [lo, hi] = [100 - MIN_SIDE, 100]
    }
    return [lo, hi]
  }
  const [x0, x1] = side(a[0], b[0])
  const [y0, y1] = side(a[1], b[1])
  return [x0, y0, x1, y1]
}

/**
 * Optional step: drag a box around the person to animate. The frame is the image as the model sees it
 * (center-cropped to 5:9, like wan2's ImageOps.fit and TableLineModal); a mannequin, a statue or another
 * person outside the box stays still, exactly as in the image. No box = automatic (the whole picture).
 */
export function PersonBoxModal({
  image,
  initialBox,
  tablePercent,
  onConfirm,
  onCancel,
}: {
  image: File
  initialBox: PersonBox | null
  /** the table line already set (0 = automatic), drawn for reference */
  tablePercent: number
  onConfirm: (box: PersonBox | null) => void
  onCancel: () => void
}) {
  const [box, setBox] = useState<PersonBox | null>(initialBox)
  const [anchor, setAnchor] = useState<[number, number] | null>(null)
  const frameRef = useRef<HTMLDivElement>(null)
  const url = useMemo(() => URL.createObjectURL(image), [image])
  useEffect(() => () => URL.revokeObjectURL(url), [url])

  const point = (e: PointerEvent<HTMLDivElement>): [number, number] | null => {
    const r = frameRef.current?.getBoundingClientRect()
    if (!r) return null
    return [clamp(((e.clientX - r.left) / r.width) * 100), clamp(((e.clientY - r.top) / r.height) * 100)]
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-2 sm:p-4">
      <div className="flex max-h-[95vh] w-full max-w-xl flex-col rounded-2xl border border-slate-200 bg-white shadow-card dark:border-slate-800 dark:bg-slate-900">
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 px-4 py-3 sm:px-5 sm:py-4 dark:border-slate-800">
          <div>
            <h2 className="flex items-center gap-1.5 text-sm font-semibold text-slate-800 dark:text-slate-100">
              <BoxSelect className="h-4 w-4 text-brand-600 dark:text-brand-400" /> Khoanh vùng nhân vật
            </h2>
            <p className="mt-0.5 text-xs text-slate-500">
              Kéo một khung quanh người cần cử động. Ma-nơ-canh, tượng hay người khác nằm ngoài khung sẽ đứng yên như
              ảnh gốc. Ảnh chỉ có một người thì chọn <strong>Tự động</strong>.
            </p>
          </div>
          <button onClick={onCancel} className="text-slate-400 hover:text-slate-600" aria-label="Đóng">
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
          <div
            ref={frameRef}
            onPointerDown={(e) => {
              const p = point(e)
              if (!p) return
              e.currentTarget.setPointerCapture(e.pointerId)
              setAnchor(p)
              setBox(span(p, p))
            }}
            onPointerMove={(e) => {
              const p = anchor && point(e)
              if (anchor && p) setBox(span(anchor, p))
            }}
            onPointerUp={() => setAnchor(null)}
            className="relative mx-auto aspect-[640/1152] h-[55vh] max-w-full cursor-crosshair touch-none select-none overflow-hidden rounded-lg bg-slate-100 dark:bg-slate-800"
          >
            <img src={url} alt="" draggable={false} className="h-full w-full object-cover" />
            {tablePercent > 0 && (
              <div className="pointer-events-none absolute inset-x-0 border-t-2 border-dashed border-rose-500/70" style={{ top: `${tablePercent}%` }} />
            )}
            {box ? (
              <div
                className="pointer-events-none absolute border-2 border-brand-500 shadow-[0_0_0_9999px_rgba(0,0,0,0.45)]"
                style={{ left: `${box[0]}%`, top: `${box[1]}%`, width: `${box[2] - box[0]}%`, height: `${box[3] - box[1]}%` }}
              >
                <span className="absolute -top-6 left-0 whitespace-nowrap rounded bg-brand-600 px-1.5 py-0.5 text-[11px] font-medium text-white">
                  [{box.join(', ')}]
                </span>
              </div>
            ) : (
              <span className="pointer-events-none absolute inset-x-0 bottom-2 mx-auto w-fit rounded bg-black/60 px-2 py-1 text-xs text-white">
                Tự động — kéo trên ảnh để khoanh nhân vật
              </span>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 px-4 py-3 sm:px-5 dark:border-slate-800">
          <Button variant="ghost" onClick={() => setBox(null)} disabled={!box}>
            Tự động
          </Button>
          <div className="ml-auto flex gap-2">
            <Button onClick={onCancel}>Huỷ</Button>
            <Button variant="primary" onClick={() => onConfirm(box)}>
              Xác nhận{box ? '' : ' (tự động)'}
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}
