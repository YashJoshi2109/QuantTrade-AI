'use client'

/**
 * Forecast chart: recent closes, then the statistical range ahead.
 *
 * - History: the last ~60 daily closes (solid line, soft fill) up to "Today".
 * - Forecast: 95 / 80 / 50% ranges (GJR-GARCH bands) and the centre path,
 *   with a dot at each card horizon (1D / 1W / 1M / 3M).
 * - Crosshair: pointer (mouse or touch drag) or arrow keys; a glass readout
 *   shows the close (history) or the three ranges (forecast) for that day.
 * - One load animation: history draws in, then the bands sweep out from Today.
 *   Skipped under prefers-reduced-motion.
 * Drawn at its measured pixel size, so text never stretches.
 */
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { motion, useReducedMotion } from 'framer-motion'
import type { ForecastResponse } from './ForecastPanel'
import { EASE } from '@/lib/motion'

export interface HistoryPoint { date: string; close: number }

const money = (v: number) => `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const shortDate = (iso: string) => {
  const d = new Date(`${iso.slice(0, 10)}T12:00:00Z`)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
}
const TIP_W = 216
/** Readout to the right of the crosshair, flipped left near the edge, kept inside. */
export const tipLeft = (hx: number, W: number) =>
  Math.max(8, hx + 14 + TIP_W <= W - 8 ? hx + 14 : hx - 14 - TIP_W)

const HORIZON_TAG: Record<number, string> = { 1: '1D', 5: '1W', 20: '1M', 60: '3M' }

/** Keep labels at least `gap` px apart, in priority order (earlier entries win). */
export function spaced<T extends { px: number }>(items: T[], gap: number): T[] {
  const kept: T[] = []
  for (const it of items) if (kept.every((k) => Math.abs(k.px - it.px) >= gap)) kept.push(it)
  return kept.sort((a, b) => a.px - b.px)
}

/** Scales for history (index -n+1..0) followed by the forecast path (1..P). */
export function buildForecastChart(data: ForecastResponse, history: HistoryPoint[], W: number, H: number,
                                   pad = { l: 16, r: 76, t: 26, b: 28 }) {
  const P = data.path.length
  const past = history.length ? history : [{ date: data.as_of, close: data.last_close }]
  const n = past.length - 1                              // history indices -n..0
  const vals = [
    ...past.map((p) => p.close), data.last_close,
    ...data.path.flatMap((p) => [p.bands['95'][0], p.bands['95'][1]]),
  ]
  const lo0 = Math.min(...vals), hi0 = Math.max(...vals)
  const m = (hi0 - lo0 || hi0 * 0.05 || 1) * 0.06            // headroom
  const lo = lo0 - m, hi = hi0 + m
  const x = (i: number) => pad.l + ((i + n) / Math.max(1, n + P)) * (W - pad.l - pad.r)
  const y = (v: number) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b)
  const pts = (arr: [number, number][]) => arr.map(([i, v]) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ')
  const histPts: [number, number][] = past.map((p, k) => [k - n, k === n ? data.last_close : p.close])
  const band = (lvl: '50' | '80' | '95') => pts([
    [0, data.last_close], ...data.path.map((p, k) => [k + 1, p.bands[lvl][1]] as [number, number]),
    ...data.path.map((p, k) => [k + 1, p.bands[lvl][0]] as [number, number]).reverse(),
  ])
  const centre = pts([[0, data.last_close], ...data.path.map((p, k) => [k + 1, p.point] as [number, number])])
  const histLine = pts(histPts)
  const histArea = `${histLine} ${x(0).toFixed(1)},${(H - pad.b).toFixed(1)} ${x(-n).toFixed(1)},${(H - pad.b).toFixed(1)}`
  /** Nearest index for a pixel x. */
  const indexAt = (px: number) => Math.max(-n, Math.min(P, Math.round(((px - pad.l) / (W - pad.l - pad.r)) * (n + P) - n)))
  return { x, y, lo, hi, n, P, band, centre, histLine, histArea, indexAt, past, pad }
}

/** Width of an element (ResizeObserver). */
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

export default function ForecastChart({ data, history }: { data: ForecastResponse; history: HistoryPoint[] }) {
  const [ref, W] = useWidth(960)
  const narrow = W < 560
  const H = narrow ? 230 : 300
  const g = useMemo(() => buildForecastChart(data, history, W, H, { l: 12, r: narrow ? 62 : 76, t: 26, b: 28 }), [data, history, W, H, narrow])
  const uid = useId().replace(/:/g, '')
  const reduce = useReducedMotion()
  const [hover, setHover] = useState<number | null>(null)
  const svgRef = useRef<SVGSVGElement>(null)

  const grid = [0, 1, 2, 3, 4].map((k) => g.lo + ((g.hi - g.lo) * (k + 0.5)) / 5)
  const marks = data.horizons.map((r) => r.h).filter((h) => h <= g.P)
  // Axis labels by priority: Today, last horizon, history start, then the rest.
  const xTicks = spaced([
    { i: 0, label: 'Today' },
    ...[...marks].reverse().map((h) => ({ i: h, label: shortDate(data.path[h - 1].date) })),
    ...(g.n > 0 ? [{ i: -g.n, label: shortDate(g.past[0].date) }] : []),
    ...(g.n > 30 ? [{ i: -Math.round(g.n / 2), label: shortDate(g.past[Math.round(g.n / 2)].date) }] : []),
  ].map((t) => ({ ...t, px: g.x(t.i) })), narrow ? 56 : 64)
  // Horizon tags above the bands: the longest horizons first, 26px apart.
  const tags = new Set(spaced([...marks].reverse().map((h) => ({ h, px: g.x(h) })), 26).map((t) => t.h))
  const onMove = (clientX: number) => {
    const r = svgRef.current?.getBoundingClientRect()
    if (r) setHover(g.indexAt(clientX - r.left))
  }
  const readout = hover == null ? null : hover <= 0
    ? { kind: 'hist' as const, date: hover === 0 ? data.as_of : g.past[hover + g.n].date, close: hover === 0 ? data.last_close : g.past[hover + g.n].close }
    : { kind: 'fc' as const, p: data.path[hover - 1], h: hover }
  const hx = hover == null ? 0 : g.x(hover)
  const hy = readout == null ? 0 : readout.kind === 'hist' ? g.y(readout.close) : g.y(readout.p.point)

  const sweep = reduce ? { initial: false as const } : { initial: { width: 0 }, animate: { width: W }, transition: { duration: 0.9, delay: 0.45, ease: EASE.emphasized } }
  const draw = reduce ? { initial: false as const } : { initial: { pathLength: 0 }, animate: { pathLength: 1 }, transition: { duration: 0.6, ease: EASE.standard } }

  return (
    <div ref={ref} className="relative w-full select-none">
      <svg
        ref={svgRef}
        width={W} height={H} viewBox={`0 0 ${W} ${H}`}
        className="block touch-pan-y outline-none focus-visible:ring-2 focus-visible:ring-coral/50 rounded-lg"
        role="img" tabIndex={0}
        aria-label={`${data.ticker}: last ${g.n + 1} closes and the ${g.P}-day forecast range. Use left and right arrow keys to read values.`}
        onPointerMove={(e) => onMove(e.clientX)}
        onPointerDown={(e) => onMove(e.clientX)}
        onPointerLeave={(e) => { if (e.pointerType === 'mouse') setHover(null) }}
        onBlur={() => setHover(null)}
        onKeyDown={(e) => {
          if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
          e.preventDefault()
          const step = e.shiftKey ? 5 : 1
          setHover((h) => Math.max(-g.n, Math.min(g.P, (h ?? 0) + (e.key === 'ArrowRight' ? step : -step))))
        }}
      >
        <defs>
          <linearGradient id={`${uid}-hist`} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0%" stopColor="currentColor" stopOpacity="0.14" />
            <stop offset="100%" stopColor="currentColor" stopOpacity="0" />
          </linearGradient>
          <linearGradient id={`${uid}-fan`} x1="0" x2="1" y1="0" y2="0">
            <stop offset="0%" stopColor="rgb(129 140 248)" stopOpacity="0.9" />
            <stop offset="100%" stopColor="rgb(96 165 250)" stopOpacity="1" />
          </linearGradient>
          <clipPath id={`${uid}-sweep`}>
            <motion.rect x={0} y={0} height={H} width={W} {...sweep} />
          </clipPath>
        </defs>

        {/* price grid */}
        {grid.map((v, k) => (
          <g key={k}>
            <line x1={g.pad.l} x2={W - g.pad.r + 6} y1={g.y(v)} y2={g.y(v)} className="stroke-line-subtle" strokeWidth={1} />
            <text x={W - 4} y={g.y(v) + 4} textAnchor="end" className="fill-fg-muted font-mono" fontSize={10.5}>{money(v)}</text>
          </g>
        ))}

        {/* forecast zone tint + today divider */}
        <rect x={g.x(0)} y={g.pad.t - 14} width={g.x(g.P) - g.x(0)} height={H - g.pad.b - g.pad.t + 14} className="fill-coral/[0.035]" />
        <text x={g.x(0) + 8} y={g.pad.t - 4} className="fill-fg-muted" fontSize={10.5} letterSpacing="0.04em">FORECAST RANGE</text>
        {g.n > 0 && <text x={g.x(0) - 8} y={g.pad.t - 4} textAnchor="end" className="fill-fg-muted" fontSize={10.5} letterSpacing="0.04em">PAST {g.n + 1} SESSIONS</text>}

        {/* history */}
        <g className="text-fg-secondary">
          <polygon points={g.histArea} fill={`url(#${uid}-hist)`} />
          <motion.polyline points={g.histLine} fill="none" stroke="currentColor" strokeWidth={1.75} strokeLinejoin="round" {...draw} />
        </g>

        {/* forecast bands sweep out from Today */}
        <g clipPath={`url(#${uid}-sweep)`}>
          <polygon points={g.band('95')} fill={`url(#${uid}-fan)`} opacity={0.14} />
          <polygon points={g.band('80')} fill={`url(#${uid}-fan)`} opacity={0.24} />
          <polygon points={g.band('50')} fill={`url(#${uid}-fan)`} opacity={0.34} />
          <line x1={g.x(0)} x2={g.x(g.P)} y1={g.y(data.last_close)} y2={g.y(data.last_close)}
            className="stroke-fg-muted" strokeDasharray="3 5" strokeWidth={1} />
          <polyline points={g.centre} fill="none" className="stroke-coral" strokeWidth={2} strokeLinejoin="round" />
          {marks.map((h) => (
            <g key={h}>
              <line x1={g.x(h)} x2={g.x(h)} y1={g.y(data.path[h - 1].bands['95'][1])} y2={g.y(data.path[h - 1].bands['95'][0])}
                className="stroke-coral/40" strokeDasharray="2 3" strokeWidth={1} />
              <circle cx={g.x(h)} cy={g.y(data.path[h - 1].point)} r={3.5} className="fill-chrome stroke-coral" strokeWidth={1.75} />
              {tags.has(h) && (
                <text x={g.x(h)} y={g.y(data.path[h - 1].bands['95'][1]) - 6} textAnchor="middle" className="fill-coral font-semibold" fontSize={10.5}>
                  {HORIZON_TAG[h] ?? `${h}d`}
                </text>
              )}
            </g>
          ))}
        </g>

        {/* today divider + price pill */}
        <line x1={g.x(0)} x2={g.x(0)} y1={g.pad.t - 14} y2={H - g.pad.b} className="stroke-line-strong" strokeWidth={1} />
        <circle cx={g.x(0)} cy={g.y(data.last_close)} r={8} className="fill-coral/20">
          {!reduce && <animate attributeName="r" values="5;10;5" dur="2.4s" repeatCount="indefinite" />}
        </circle>
        <circle cx={g.x(0)} cy={g.y(data.last_close)} r={3.75} className="fill-coral" />
        <g transform={`translate(${W - g.pad.r + 6}, ${g.y(data.last_close) - 10})`}>
          <rect width={g.pad.r - 8} height={20} rx={6} className="fill-coral" />
          <text x={(g.pad.r - 8) / 2} y={14} textAnchor="middle" className="fill-white font-mono font-semibold" fontSize={10.5}>{money(data.last_close)}</text>
        </g>

        {/* x axis */}
        {xTicks.map((t) => (
          <text key={`${t.i}-${t.label}`} x={g.x(t.i)} y={H - 8} fontSize={10.5}
            textAnchor={t.i === -g.n ? 'start' : t.i === g.P ? 'end' : 'middle'}
            className={t.i === 0 ? 'fill-fg-secondary font-semibold' : 'fill-fg-muted'}>{t.label}</text>
        ))}

        {/* crosshair */}
        {readout && (
          <g pointerEvents="none">
            <line x1={hx} x2={hx} y1={g.pad.t - 14} y2={H - g.pad.b} className="stroke-fg-secondary" strokeWidth={1} strokeDasharray="2 3" />
            {readout.kind === 'fc' && (['95', '80'] as const).map((lvl) => (
              <g key={lvl}>
                <circle cx={hx} cy={g.y(readout.p.bands[lvl][1])} r={2.5} className="fill-indigo-300" />
                <circle cx={hx} cy={g.y(readout.p.bands[lvl][0])} r={2.5} className="fill-indigo-300" />
              </g>
            ))}
            <circle cx={hx} cy={hy} r={4.5} className={readout.kind === 'fc' ? 'fill-coral' : 'fill-fg-primary'} />
          </g>
        )}
      </svg>

      {readout && (
        <div
          className="qt-tip-glass pointer-events-none absolute top-2 z-10 w-[13.5rem] rounded-xl px-3 py-2 text-[11px]"
          style={{ left: tipLeft(hx, W) }}
          role="status" aria-live="polite"
        >
          {readout.kind === 'hist' ? (
            <>
              <div className="text-fg-muted">{hover === 0 ? `Today · close ${shortDate(readout.date)}` : shortDate(readout.date)}</div>
              <div className="mt-0.5 font-mono text-[13px] font-semibold text-fg-primary">{money(readout.close)}</div>
            </>
          ) : (
            <>
              <div className="flex justify-between text-fg-muted">
                <span>{shortDate(readout.p.date)}</span><span>+{readout.h} trading days</span>
              </div>
              {(['50', '80', '95'] as const).map((lvl) => (
                <div key={lvl} className="mt-1 flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 text-fg-muted">
                    <span className="h-2 w-2 rounded-sm bg-indigo-400" style={{ opacity: lvl === '50' ? 0.9 : lvl === '80' ? 0.6 : 0.3 }} />{lvl}%
                  </span>
                  <span className="font-mono tabular-nums text-fg-primary">{money(readout.p.bands[lvl][0])} – {money(readout.p.bands[lvl][1])}</span>
                </div>
              ))}
            </>
          )}
        </div>
      )}
    </div>
  )
}
