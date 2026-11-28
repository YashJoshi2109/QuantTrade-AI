'use client'

/**
 * Scrubbing for the server-rendered /stocks/{SYMBOL} page. The price header
 * and the 1-year sparkline stay in the HTML a crawler receives; these small
 * client islands add a crosshair over the sparkline that rolls the header
 * price to the close under the finger or cursor.
 */
import { createContext, useContext, useRef, useState, type PointerEvent, type ReactNode } from 'react'
import { createScrubStore, indexAtX, scrubDateLabel, useScrub, type ScrubStore } from '@/lib/chartScrub'
import { tapFeedback } from '@/lib/motion'
import { ScrubPrice } from '@/components/motion/ChartScrub'

const Ctx = createContext<ScrubStore | null>(null)

export function StockScrubScope({ children }: { children: ReactNode }) {
  const [store] = useState(createScrubStore)
  return <Ctx.Provider value={store}>{children}</Ctx.Provider>
}

const fmtMoney = (v: number) =>
  `${v < 0 ? '-' : ''}$${Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`

export function StockScrubPrice({ price, className }: { price: number; className?: string }) {
  const store = useContext(Ctx)
  if (!store) return <span className={className}>{fmtMoney(price)}</span>
  return <ScrubPrice store={store} live={price} format={fmtMoney} className={className} />
}

/** Replaces its children (the static caption) with the scrubbed date while scrubbing. */
export function StockScrubCaption({ children, className }: { children: ReactNode; className?: string }) {
  const store = useContext(Ctx)
  const p = useScrub(store)
  return <div className={className}>{p ? <span className="w-full text-center text-fg-secondary">{scrubDateLabel(p.time, false)} close</span> : children}</div>
}

/**
 * Transparent layer over the sparkline SVG (same viewBox, preserveAspectRatio
 * none) that tracks the pointer and draws a crosshair at the nearest close.
 */
export function SparklineScrubLayer({
  closes,
  times,
  width,
  height,
  pad,
  up,
}: {
  up: boolean
  closes: number[]
  /** Bar times (ms since epoch). */
  times: number[]
  width: number
  height: number
  pad: number
}) {
  const store = useContext(Ctx)
  const p = useScrub(store)
  const ref = useRef<HTMLDivElement>(null)
  const min = Math.min(...closes)
  const max = Math.max(...closes)
  const span = max - min || 1
  const xAt = (i: number) => pad + (i * (width - pad * 2)) / (closes.length - 1)
  const yAt = (c: number) => pad + (1 - (c - min) / span) * (height - pad * 2)

  const pick = (e: PointerEvent) => {
    const el = ref.current
    if (!el || !store) return
    const r = el.getBoundingClientRect()
    const x = ((e.clientX - r.left) / r.width) * width
    const i = indexAtX(x, width, closes.length, pad)
    store.set({ price: closes[i], time: times[i], index: i })
  }

  const i = p?.index
  return (
    <div
      ref={ref}
      className="absolute inset-0 cursor-crosshair"
      style={{ touchAction: 'pan-y' }}
      onPointerDown={(e) => {
        if (e.pointerType === 'touch') tapFeedback()
        pick(e)
      }}
      onPointerMove={pick}
      onPointerLeave={() => store?.set(null)}
      onPointerUp={(e) => e.pointerType === 'touch' && store?.set(null)}
      onPointerCancel={() => store?.set(null)}
      aria-hidden
      data-testid="sparkline-scrub"
    >
      {i !== undefined && i >= 0 && i < closes.length && (
        <>
          <span className="absolute inset-y-0 w-px border-l border-dashed border-slate-400/70" style={{ left: `${(xAt(i) / width) * 100}%` }} />
          {/* HTML dot: an SVG circle would be squashed by preserveAspectRatio="none". */}
          <span
            className={`absolute h-2.5 w-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full ring-2 ring-white dark:ring-slate-900 ${up ? 'bg-emerald-500' : 'bg-rose-500'}`}
            style={{ left: `${(xAt(i) / width) * 100}%`, top: `${(yAt(closes[i]) / height) * 100}%` }}
          />
        </>
      )}
    </div>
  )
}
