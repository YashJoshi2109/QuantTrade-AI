'use client'

/**
 * US Treasury par yield curve (Markets page, desktop + mobile).
 *
 * Full-width glass card: an interactive curve on the left (today vs 30 days
 * and 1 year ago; hover, tap or arrow keys read every tenor), and on the right
 * the curve's shape in plain words, the two recession-watch spreads, and a
 * tenor table with 30-day and 1-year changes in basis points.
 * One load animation (the curve draws in); none under reduced motion.
 */
import { useEffect, useId, useMemo, useState } from 'react'
import { motion, useReducedMotion } from 'framer-motion'
import { Landmark } from 'lucide-react'
import { Skeleton } from '@/components/Skeleton'
import { SourceLine } from '@/components/research/SourceLine'
import { InfoTip } from '@/components/ui/info-tip'
import { EASE } from '@/lib/motion'
import { useYieldCurve, type CurvePoint, type YieldCurvePayload } from '@/lib/publicData'
import { changesBp, curveShape, fmtBp, SHAPE_TEXT } from '@/lib/yieldCurve'
import { cn } from '@/lib/utils'

const TONE: Record<'positive' | 'caution' | 'negative', string> = {
  positive: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400',
  caution: 'border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-400',
  negative: 'border-red-500/30 bg-red-500/10 text-red-600 dark:text-red-400',
}
const SPREAD_HINT = {
  '10Y–2Y': '10-year yield minus 2-year yield. Below zero (inverted) has often come before recessions.',
  '10Y–3M': '10-year minus 3-month yield, the spread the Fed watches most. Below zero is a classic recession warning.',
}
const COMPARE = [
  { key: '30d ago', label: '30 days ago', cls: 'stroke-slate-400 dark:stroke-slate-500', dot: 'bg-slate-400' },
  { key: '365d ago', label: '1 year ago', cls: 'stroke-amber-500/80', dot: 'bg-amber-500' },
]

export default function YieldCurveCard({ className }: { className?: string }) {
  const { data, isLoading, isError, refetch } = useYieldCurve()
  const ok = data?.status === 'ok' && data.points.length > 1
  const shape = ok ? curveShape(data!.points, data!.spreads?.['10y_2y_bp'], data!.spreads?.['10y_3m_bp']) : null

  return (
    <section
      className={cn('qt-glass relative overflow-hidden rounded-2xl p-4 sm:p-5', className)}
      aria-label="US Treasury yield curve"
      aria-busy={isLoading || undefined}
      data-testid="yield-curve-card"
    >
      <span aria-hidden className="pointer-events-none absolute inset-x-8 top-0 h-px bg-gradient-to-r from-transparent via-coral/50 to-transparent" />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <h2 className="flex items-center gap-2 text-[15px] font-semibold text-fg-primary">
          <span className="grid h-8 w-8 place-items-center rounded-lg bg-blue-500/10 text-blue-500"><Landmark className="h-4 w-4" aria-hidden /></span>
          Treasury yield curve
          <InfoTip title="Yield curve" meaning="The interest rate the US government pays to borrow for different lengths of time, from 1 month to 30 years. Its shape shows what markets expect for growth and rates." />
          {data?.date && <span className="text-[11px] font-normal text-fg-muted">as of {data.date}</span>}
        </h2>
        {ok && (
          <div className="flex flex-wrap items-center gap-2 text-[11px] tabular-nums">
            {shape && <span className={cn('rounded-full border px-2.5 py-0.5 font-semibold', TONE[SHAPE_TEXT[shape].tone])}>{SHAPE_TEXT[shape].label} curve</span>}
            {data!.spreads?.['10y_2y_bp'] !== undefined && <Spread label="10Y–2Y" bp={data!.spreads['10y_2y_bp']!} />}
            {data!.spreads?.['10y_3m_bp'] !== undefined && <Spread label="10Y–3M" bp={data!.spreads['10y_3m_bp']!} />}
          </div>
        )}
      </div>

      {isLoading || (data?.syncing && !ok) ? (
        <div className="grid gap-4 lg:grid-cols-12" data-testid="yield-curve-skeleton">
          <Skeleton className="h-[260px] w-full lg:col-span-8" />
          <div className="space-y-2 lg:col-span-4">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-8 w-full" />)}</div>
        </div>
      ) : isError ? (
        <p className="text-[13px] text-fg-muted">
          Yield curve could not be loaded.{' '}
          <button type="button" className="text-blue-500 underline" onClick={() => refetch()}>Retry</button>
        </p>
      ) : !ok ? (
        <p className="text-[13px] text-fg-muted">No Treasury yield-curve data loaded yet.</p>
      ) : (
        <div className="grid gap-4 lg:grid-cols-12">
          <div className="min-w-0 lg:col-span-8"><CurveChart data={data!} /></div>
          <div className="min-w-0 lg:col-span-4"><CurveRead data={data!} shape={shape} /></div>
        </div>
      )}
      <SourceLine attribution={data?.attribution} extra="daily par yield curve rates" testId="yield-curve-source" />
    </section>
  )
}

function Spread({ label, bp }: { label: '10Y–2Y' | '10Y–3M'; bp: number }) {
  return (
    <span className={cn('flex items-center gap-1 rounded-full border px-2 py-0.5', bp < 0 ? TONE.negative : TONE.positive)}>
      {label} {bp > 0 ? '+' : ''}{bp.toFixed(0)}bp
      <InfoTip title={`${label} spread`} meaning={SPREAD_HINT[label]} />
    </span>
  )
}

/* ── Right panel: what the curve says + tenor table ─────────────────────── */

function CurveRead({ data, shape }: { data: YieldCurvePayload; shape: ReturnType<typeof curveShape> }) {
  const m30 = data.comparisons?.find((c) => c.label === '30d ago')
  const y1 = data.comparisons?.find((c) => c.label === '365d ago')
  const d30 = changesBp(data.points, m30?.points)
  const d1y = changesBp(data.points, y1?.points)
  const tenors = ['1M', '3M', '6M', '1Y', '2Y', '5Y', '10Y', '30Y'].filter((t) => data.points.some((p) => p.tenor === t))
  const by = Object.fromEntries(data.points.map((p) => [p.tenor, p.yield_pct]))
  const maxAbs = Math.max(10, ...Object.values(d30).map(Math.abs), ...Object.values(d1y).map(Math.abs))
  return (
    <div className="flex h-full flex-col gap-3">
      {shape && (
        <div className="rounded-xl border border-line-subtle bg-surface-raised/40 p-3">
          <div className="text-[11px] font-medium text-fg-muted">What the curve says</div>
          <p className="mt-1 text-[12.5px] leading-relaxed text-fg-secondary">{SHAPE_TEXT[shape].read}</p>
        </div>
      )}
      <div className="overflow-hidden rounded-xl border border-line-subtle">
        <table className="w-full text-[12px]">
          <thead className="bg-surface-raised/50 text-[11px] text-fg-muted">
            <tr>
              <th scope="col" className="px-3 py-1.5 text-left font-medium">Maturity</th>
              <th scope="col" className="px-3 py-1.5 text-right font-medium">Yield</th>
              {m30 && <th scope="col" className="px-3 py-1.5 text-right font-medium">30 days</th>}
              {y1 && <th scope="col" className="px-3 py-1.5 text-right font-medium">1 year</th>}
            </tr>
          </thead>
          <tbody className="divide-y divide-line-subtle">
            {tenors.map((t) => (
              <tr key={t}>
                <th scope="row" className="px-3 py-1.5 text-left font-medium text-fg-secondary">{t}</th>
                <td className="px-3 py-1.5 text-right font-mono font-semibold tabular-nums text-fg-primary">{by[t].toFixed(2)}%</td>
                {m30 && <td className="px-3 py-1.5"><BpCell bp={d30[t]} max={maxAbs} /></td>}
                {y1 && <td className="px-3 py-1.5"><BpCell bp={d1y[t]} max={maxAbs} /></td>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** Signed bp change with a small bar (green = yields down, coral = up). */
function BpCell({ bp, max }: { bp: number | undefined; max: number }) {
  if (bp == null) return <span className="block text-right text-fg-muted">—</span>
  const w = Math.max(2, (Math.abs(bp) / max) * 100)
  return (
    <div className="flex items-center justify-end gap-2">
      <span className="hidden h-1.5 w-10 overflow-hidden rounded-full bg-slate-500/15 sm:block" aria-hidden>
        <span className={cn('block h-full rounded-full', bp > 0 ? 'ml-auto bg-coral/80' : 'bg-emerald-500/80')} style={{ width: `${w}%` }} />
      </span>
      <span className={cn('w-12 text-right font-mono tabular-nums', bp > 0 ? 'text-coral' : bp < 0 ? 'text-emerald-600 dark:text-emerald-400' : 'text-fg-muted')}>{fmtBp(bp)}</span>
    </div>
  )
}

/* ── Interactive chart ──────────────────────────────────────────────────── */

function useWidth(fallback: number) {
  const [el, setEl] = useState<HTMLDivElement | null>(null)
  const [w, setW] = useState(fallback)
  useEffect(() => {
    if (!el) return
    const ro = new ResizeObserver(([e]) => setW(Math.max(280, Math.round(e.contentRect.width))))
    ro.observe(el)
    return () => ro.disconnect()
  }, [el])
  return [setEl, w] as const
}

function CurveChart({ data }: { data: YieldCurvePayload }) {
  const [ref, W] = useWidth(720)
  const H = W < 520 ? 220 : 280
  const pad = { l: 44, r: 14, t: 14, b: 26 }
  const uid = useId().replace(/:/g, '')
  const reduce = useReducedMotion()
  const [hover, setHover] = useState<number | null>(null)
  const tenors = data.points.map((p) => p.tenor)
  const comps = COMPARE.map((c) => ({ ...c, data: data.comparisons?.find((x) => x.label === c.key) })).filter((c) => c.data)

  const g = useMemo(() => {
    const all = [data.points, ...comps.map((c) => c.data!.points)].flat().map((p) => p.yield_pct)
    const lo = Math.floor((Math.min(...all) - 0.1) * 4) / 4
    const hi = Math.ceil((Math.max(...all) + 0.1) * 4) / 4
    const x = (i: number) => pad.l + (i / Math.max(1, tenors.length - 1)) * (W - pad.l - pad.r)
    const y = (v: number) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b)
    const line = (pts: CurvePoint[]) => tenors
      .map((t, i) => { const p = pts.find((q) => q.tenor === t); return p ? `${x(i).toFixed(1)},${y(p.yield_pct).toFixed(1)}` : null })
      .filter(Boolean).join(' ')
    const ticks = Array.from({ length: Math.round((hi - lo) / 0.25) + 1 }, (_, k) => lo + k * 0.25)
    const step = Math.ceil(ticks.length / 5)
    return { lo, hi, x, y, line, ticks: ticks.filter((_, k) => k % step === 0) }
  }, [data, W, H, tenors.join(), comps.length]) // eslint-disable-line react-hooks/exhaustive-deps

  const today = g.line(data.points)
  const area = `${today} ${g.x(tenors.length - 1)},${H - pad.b} ${g.x(0)},${H - pad.b}`
  const labelTenors = new Set(['1M', '3M', '6M', '1Y', '2Y', '5Y', '10Y', '30Y'].filter((t) => W >= 520 || ['1M', '1Y', '5Y', '10Y', '30Y'].includes(t)))
  const at = hover == null ? null : {
    t: tenors[hover], now: data.points[hover].yield_pct,
    cmp: comps.map((c) => ({ ...c, v: c.data!.points.find((p) => p.tenor === tenors[hover])?.yield_pct })),
  }
  const hx = hover == null ? 0 : g.x(hover)
  const tipLeft = Math.max(4, hx + 12 + 200 <= W - 4 ? hx + 12 : hx - 12 - 200)

  return (
    <div ref={ref} className="relative select-none">
      <svg
        width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="img" tabIndex={0}
        className="block touch-pan-y rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-coral/50"
        aria-label={`Par yields on ${data.date}: ${data.points.map((p) => `${p.tenor} ${p.yield_pct}%`).join(', ')}. Use left and right arrow keys to read each maturity.`}
        onPointerMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect()
          const i = Math.round(((e.clientX - r.left - pad.l) / (W - pad.l - pad.r)) * (tenors.length - 1))
          setHover(Math.max(0, Math.min(tenors.length - 1, i)))
        }}
        onPointerLeave={(e) => { if (e.pointerType === 'mouse') setHover(null) }}
        onBlur={() => setHover(null)}
        onKeyDown={(e) => {
          if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
          e.preventDefault()
          setHover((h) => Math.max(0, Math.min(tenors.length - 1, (h ?? -1) + (e.key === 'ArrowRight' ? 1 : -1))))
        }}
      >
        <defs>
          <linearGradient id={`${uid}-area`} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="rgb(59 130 246)" stopOpacity="0.22" />
            <stop offset="100%" stopColor="rgb(59 130 246)" stopOpacity="0" />
          </linearGradient>
        </defs>
        {g.ticks.map((v) => (
          <g key={v}>
            <line x1={pad.l} x2={W - pad.r} y1={g.y(v)} y2={g.y(v)} className="stroke-line-subtle" strokeWidth={1} />
            <text x={pad.l - 8} y={g.y(v) + 4} textAnchor="end" className="fill-fg-muted font-mono" fontSize={10.5}>{v.toFixed(2)}%</text>
          </g>
        ))}
        {comps.map((c) => (
          <polyline key={c.key} points={g.line(c.data!.points)} fill="none" strokeWidth={1.5} strokeDasharray="5 4" className={c.cls} />
        ))}
        <motion.polygon points={area} fill={`url(#${uid}-area)`}
          initial={reduce ? false : { opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.6, delay: 0.35 }} />
        <motion.polyline points={today} fill="none" strokeWidth={2.5} strokeLinejoin="round" className="stroke-blue-600 dark:stroke-blue-400"
          initial={reduce ? false : { pathLength: 0 }} animate={{ pathLength: 1 }} transition={{ duration: 0.8, ease: EASE.emphasized }} />
        {data.points.map((p, i) => (
          <circle key={p.tenor} cx={g.x(i)} cy={g.y(p.yield_pct)} r={hover === i ? 5 : 3}
            className={cn('stroke-blue-600 dark:stroke-blue-400 transition-[r]', hover === i ? 'fill-blue-500' : 'fill-chrome')} strokeWidth={1.75} />
        ))}
        {tenors.map((t, i) => labelTenors.has(t) && (
          <text key={t} x={g.x(i)} y={H - 8} textAnchor={i === 0 ? 'start' : i === tenors.length - 1 ? 'end' : 'middle'}
            className={hover === i ? 'fill-fg-primary font-semibold' : 'fill-fg-muted'} fontSize={10.5}>{t}</text>
        ))}
        {hover != null && <line x1={hx} x2={hx} y1={pad.t} y2={H - pad.b} className="stroke-fg-secondary" strokeDasharray="2 3" strokeWidth={1} pointerEvents="none" />}
      </svg>

      {at && (
        <div className="qt-tip-glass pointer-events-none absolute top-2 z-10 w-[200px] rounded-xl px-3 py-2 text-[11px]" style={{ left: tipLeft }} role="status" aria-live="polite">
          <div className="flex items-baseline justify-between">
            <span className="font-semibold text-fg-primary">{at.t} Treasury</span>
            <span className="font-mono text-[13px] font-semibold text-fg-primary">{at.now.toFixed(2)}%</span>
          </div>
          {at.cmp.map((c) => c.v != null && (
            <div key={c.key} className="mt-1 flex items-center justify-between gap-2 text-fg-muted">
              <span className="flex items-center gap-1.5"><span className={cn('h-2 w-2 rounded-full', c.dot)} />{c.label}</span>
              <span className="font-mono tabular-nums">
                {c.v.toFixed(2)}%{' '}
                <span className={cn(at.now - c.v > 0 ? 'text-coral' : at.now - c.v < 0 ? 'text-emerald-600 dark:text-emerald-400' : '')}>
                  ({fmtBp(Math.round((at.now - c.v) * 100))})
                </span>
              </span>
            </div>
          ))}
        </div>
      )}

      <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-fg-muted">
        <span className="flex items-center gap-1.5"><span className="h-0.5 w-4 rounded bg-blue-600 dark:bg-blue-400" />Today ({data.date})</span>
        {comps.map((c) => (
          <span key={c.key} className="flex items-center gap-1.5">
            <span className={cn('w-4 border-t border-dashed', c.key === '365d ago' ? 'border-amber-500' : 'border-slate-400')} />{c.label} ({c.data!.date})
          </span>
        ))}
        <span className="ml-auto hidden sm:inline">Hover or use ← → to compare maturities</span>
      </div>
    </div>
  )
}
