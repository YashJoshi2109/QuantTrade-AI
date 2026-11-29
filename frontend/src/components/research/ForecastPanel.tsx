'use client'

/**
 * Statistical price forecast: fan chart, per-horizon ranges, the selected model
 * and why, and the out-of-sample test against the ARIMA(0,1,0) benchmark.
 * Shared by the desktop research page and mobile research (same component, responsive):
 * full-width chart, four horizon cards in a row (2 on tablets, 1 on phones), model
 * choices, and the test table (cards below md).
 * Data: GET /api/v1/forecast/{ticker} (SARIMAX + baselines, GJR-GARCH bands).
 * Honesty rules live in lib/forecastHonesty: experimental label, and without a
 * tested edge over ARIMA(0,1,0) only the range is shown (no midpoint, no P(up)).
 */
import { useEffect, useId, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ChevronDown, FlaskConical, Info, LineChart } from 'lucide-react'
import { Skeleton } from '@/components/Skeleton'
import { ForecastRangeBar } from '@/components/forecast/ForecastBadge'
import { hitRateText, summarizeFullForecast, type ForecastHorizonSummary } from '@/lib/forecastSummary'
import {
  bandCalibration, BENCHMARK_NAME, CALIBRATION_TEXT, EDGE_TEXT, EXPERIMENTAL_LABEL, fmtP, horizonLabel,
  horizonReliability, mlStatusSentence, noEdgeReason,
  type CalibrationStatus, type HorizonEval, type MlModelStatus, type Reliability,
} from '@/lib/forecastHonesty'

const API_BASE = process.env.NEXT_PUBLIC_API_URL || ''

type Band = [number, number]
export interface ForecastPoint {
  h: number
  date: string
  point: number
  exp_return_pct: number
  prob_up: number
  bands: Record<'50' | '80' | '95', Band>
  reliability?: Reliability
  calibration?: { status?: CalibrationStatus }
  model?: {
    primary?: string | null
    primary_label?: string | null
    served?: string
    served_label?: string
    centre?: 'model' | 'random_walk'
    exog?: string[]
    why?: string | null
  }
  eval?: HorizonEval & {
    rmse_ratio?: number | null
    dm_pvalue?: number | null
    dir_acc?: number | null
    dir_pvalue?: number | null
    holdout_origins?: number
    coverage?: Record<string, number | null> | null
  }
}
export interface ForecastResponse {
  ticker: string
  as_of: string
  last_close: number
  horizons: ForecastPoint[]
  path: ForecastPoint[]
  models: { weights: Record<string, number>; arima_order: number[]; volatility: string }
  model?: { name?: string; order?: number[]; exog_used?: Record<string, string[]>; volatility?: string }
  benchmark?: { name: string; description?: string }
  model_state?: { mode?: 'refit' | 'filtered'; refit_reason?: string | null; fit_date?: string; bars_since_fit?: number }
  exog_sources?: string[]
  vol_annualized_pct: number
  backtest: {
    origins: number
    period: [string | null, string | null]
    mase_vs_naive: Record<string, number | null>
    directional_accuracy: Record<string, number | null>
    directional_pvalue: Record<string, number | null>
    band_coverage: Record<string, Record<string, number | null>>
    dm_pvalue_holm?: Record<string, number | null>
  }
  beats_naive: Record<string, boolean>
  method: string
  disclaimer: string
  status?: 'experimental'
  label?: string
  ml_model?: MlModelStatus
}

async function fetchForecast(symbol: string): Promise<ForecastResponse> {
  const res = await fetch(`${API_BASE}/api/v1/forecast/${encodeURIComponent(symbol)}`)
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new Error(typeof body?.detail === 'string' ? body.detail : `Forecast unavailable (${res.status})`)
  }
  return res.json()
}

const money = (v: number) => `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const pct = (v: number | null | undefined, d = 0) => (v == null ? '—' : `${(v * 100).toFixed(d)}%`)

/* ── Fan chart (inline SVG, no chart lib) ─────────────────────────────── */

export function buildFanGeometry(data: ForecastResponse, width: number, height: number, pad = 28, padRight = pad) {
  const pts = data.path
  const all = pts.flatMap((p) => [p.bands['95'][0], p.bands['95'][1]]).concat(data.last_close)
  const lo = Math.min(...all), hi = Math.max(...all)
  const span = hi - lo || 1
  const x = (i: number) => pad + (i / pts.length) * (width - pad - padRight) // i=0 → today
  const y = (v: number) => height - pad - ((v - lo) / span) * (height - pad * 2)
  const area = (lvl: '50' | '80' | '95') => {
    const top = [`${x(0)},${y(data.last_close)}`, ...pts.map((p, i) => `${x(i + 1)},${y(p.bands[lvl][1])}`)]
    const bot = pts.map((p, i) => `${x(i + 1)},${y(p.bands[lvl][0])}`).reverse()
    return [...top, ...bot].join(' ')
  }
  const line = [`${x(0)},${y(data.last_close)}`, ...pts.map((p, i) => `${x(i + 1)},${y(p.point)}`)].join(' ')
  return { area, line, x, y, lo, hi, naiveY: y(data.last_close) }
}

export function fanTicks(n: number): number[] {
  const t = n > 20 ? [0, 5, 20, 40, 60] : [0, 5, 10, 15, 20]
  return t.filter((i) => i <= n)
}

/** Width of an element, tracked with ResizeObserver (SVG is drawn at real size, so text never stretches). */
function useWidth<T extends HTMLElement>(fallback: number) {
  const [el, setEl] = useState<T | null>(null)
  const [w, setW] = useState(fallback)
  useEffect(() => {
    if (!el) return
    const ro = new ResizeObserver(([e]) => setW(Math.max(280, Math.round(e.contentRect.width))))
    ro.observe(el)
    return () => ro.disconnect()
  }, [el])
  return [setEl, w] as const
}

function FanChart({ data }: { data: ForecastResponse }) {
  const [ref, W] = useWidth<HTMLDivElement>(960)
  const H = W < 560 ? 200 : 270
  const uid = useId().replace(/:/g, '')
  const narrow = W < 560
  // right gutter keeps the price labels off the bands
  const g = useMemo(() => buildFanGeometry(data, W, H, 28, narrow ? 66 : 84), [data, W, H, narrow])
  const grid = [0, 1, 2, 3].map((k) => g.lo + ((g.hi - g.lo) * k) / 3)
  const marks = data.horizons.map((r) => r.h).filter((h) => h <= data.path.length)
  return (
    <div ref={ref} className="w-full">
      <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} className="block" role="img"
        aria-label={`${data.ticker} ${data.path.length}-day forecast fan chart: median with 80 and 95 percent ranges`}>
        <defs>
          <linearGradient id={`${uid}-95`} x1="0" x2="1" y1="0" y2="0">
            <stop offset="0%" stopColor="rgb(96 165 250)" stopOpacity="0.05" />
            <stop offset="100%" stopColor="rgb(96 165 250)" stopOpacity="0.16" />
          </linearGradient>
          <linearGradient id={`${uid}-80`} x1="0" x2="1" y1="0" y2="0">
            <stop offset="0%" stopColor="rgb(129 140 248)" stopOpacity="0.12" />
            <stop offset="100%" stopColor="rgb(129 140 248)" stopOpacity="0.32" />
          </linearGradient>
        </defs>
        {grid.map((v, i) => (
          <g key={i}>
            <line x1={g.x(0)} x2={g.x(data.path.length)} y1={g.y(v)} y2={g.y(v)} className="stroke-line-subtle" strokeWidth={1} />
            <text x={W - 6} y={g.y(v) + 4} textAnchor="end" className="fill-fg-muted font-mono" fontSize={11}>{money(v)}</text>
          </g>
        ))}
        <polygon points={g.area('95')} fill={`url(#${uid}-95)`} />
        <polygon points={g.area('80')} fill={`url(#${uid}-80)`} />
        {/* ARIMA(0,1,0) benchmark: price stays where it is */}
        <line x1={g.x(0)} x2={g.x(data.path.length)} y1={g.naiveY} y2={g.naiveY}
          className="stroke-fg-muted" strokeDasharray="4 5" strokeWidth={1} />
        {marks.map((h) => (
          <line key={h} x1={g.x(h)} x2={g.x(h)} y1={20} y2={H - 30} className="stroke-coral/25" strokeDasharray="2 4" strokeWidth={1} />
        ))}
        <polyline points={g.line} fill="none" className="stroke-coral" strokeWidth={2.25} strokeLinejoin="round" />
        <circle cx={g.x(0)} cy={g.naiveY} r={7} className="fill-coral/20" />
        <circle cx={g.x(0)} cy={g.naiveY} r={3.5} className="fill-coral" />
        {fanTicks(data.path.length).filter((i) => !(narrow && i > 0 && i < 10)).map((i) => (
          <text key={i} x={g.x(i)} y={H - 10} textAnchor={i === 0 ? 'start' : 'middle'} className="fill-fg-muted" fontSize={11}>
            {i === 0 ? 'Today' : `+${i}d`}
          </text>
        ))}
      </svg>
    </div>
  )
}

/* ── Panel ────────────────────────────────────────────────────────────── */

/** Same footprint as the loaded panel: full-width chart, then four horizon cards in a row. */
export function ForecastPanelSkeleton() {
  return (
    <div className="space-y-4" data-testid="forecast-panel-skeleton" aria-busy="true" aria-label="Loading forecast">
      <div className="rounded-2xl border border-line-subtle bg-surface-raised/30 p-4">
        <Skeleton className="h-[200px] w-full sm:h-[260px]" />
        <div className="mt-3 flex gap-3">
          {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-2.5 w-16" />)}
        </div>
      </div>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className="rounded-2xl border border-line-subtle bg-surface-raised/40 p-4 space-y-2.5">
            <div className="flex justify-between"><Skeleton className="h-3 w-20" /><Skeleton className="h-3 w-16" /></div>
            <Skeleton className="h-5 w-40" />
            <Skeleton className="h-1.5 w-full" />
            <Skeleton className="h-2.5 w-32" />
          </div>
        ))}
      </div>
    </div>
  )
}

function HorizonCard({ data, row, summary }: { data: ForecastResponse; row: ForecastPoint; summary?: ForecastHorizonSummary | null }) {
  // Without a tested edge the midpoint is noise: range only, no colour, no P(up).
  const rel = horizonReliability(data, row.h)
  const beats = rel === 'edge_in_backtest'
  const cal = CALIBRATION_TEXT[bandCalibration(data, row.h)]
  const dirTone = row.exp_return_pct >= 0 ? 'text-emerald-400' : 'text-red-400'
  return (
    <div className="group relative flex flex-col overflow-hidden rounded-2xl border border-line-subtle bg-surface-raised/40 p-4 transition-colors hover:border-coral/40"
      data-testid={`forecast-horizon-${row.h}`}>
      <span aria-hidden className="absolute inset-x-0 top-0 h-0.5 bg-gradient-to-r from-coral/70 via-coral/20 to-transparent opacity-60 transition-opacity group-hover:opacity-100" />
      <div className="flex items-start justify-between gap-2">
        <div>
          <div className="text-sm font-semibold text-fg-primary">{horizonLabel(row.h)}</div>
          <div className="whitespace-nowrap text-[11px] text-fg-muted font-mono">{row.date}</div>
        </div>
        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-medium ${beats
          ? 'border-emerald-400/30 bg-emerald-400/10 text-emerald-400'
          : 'border-amber-400/30 bg-amber-400/10 text-amber-400'}`}>
          {beats ? 'Edge' : 'No edge'}
        </span>
      </div>
      <div className="mt-3 text-[10px] uppercase tracking-wide text-fg-muted">80% range</div>
      <div className="whitespace-nowrap text-base font-semibold text-fg-primary font-mono tabular-nums sm:text-lg">
        {money(row.bands['80'][0])} <span className="text-fg-muted">–</span> {money(row.bands['80'][1])}
      </div>
      <div className="whitespace-nowrap text-[11px] text-fg-muted font-mono tabular-nums">
        95% {money(row.bands['95'][0])} – {money(row.bands['95'][1])}
      </div>
      {summary && <ForecastRangeBar row={summary} price={data.last_close} className="mt-3" />}
      {beats && (
        <div className="mt-2 text-[11px] text-fg-muted">
          Midpoint {money(row.point)} <span className={`font-mono ${dirTone}`}>({row.exp_return_pct >= 0 ? '+' : ''}{row.exp_return_pct.toFixed(2)}%)</span> · P(up) {pct(row.prob_up)}
        </div>
      )}
      <div className="mt-auto pt-3 text-[11px] leading-snug">
        <span className={cal.tone === 'warn' ? 'text-amber-400' : cal.tone === 'ok' ? 'text-fg-secondary' : 'text-fg-muted'}>{cal.label}</span>
        {summary && hitRateText(summary) && (
          <span className="text-fg-muted" title="Share of held-out walk-forward tests whose outcome landed inside the 80% range">
            {' '}· {hitRateText(summary)}
          </span>
        )}
        <div className="mt-0.5 text-fg-muted" title={EDGE_TEXT[rel]}>{EDGE_TEXT[rel]}</div>
      </div>
    </div>
  )
}

/** One horizon's model choice; long reasoning collapses to three lines. */
function ModelChoice({ row, bench }: { row: ForecastPoint; bench: string }) {
  const [open, setOpen] = useState(false)
  const why = row.model?.why
  return (
    <li className="rounded-xl border border-line-subtle bg-surface-raised/30 p-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="rounded-md bg-coral/10 px-1.5 py-0.5 text-[11px] font-semibold text-coral">{horizonLabel(row.h)}</span>
        <span className="text-[12px] font-medium text-fg-primary">{row.model?.primary_label ?? '—'}</span>
        {row.model?.centre === 'random_walk' && (
          <span className="rounded-md border border-line-subtle px-1.5 py-0.5 text-[10px] text-fg-muted">centred on {bench}</span>
        )}
      </div>
      {why && (
        <>
          <p className={`mt-2 text-[12px] leading-relaxed text-fg-muted ${open ? '' : 'line-clamp-3'}`}>{why}</p>
          <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
            className="mt-1 inline-flex items-center gap-1 text-[11px] font-medium text-coral hover:underline">
            {open ? 'Show less' : 'Show full reasoning'}
            <ChevronDown className={`h-3 w-3 transition-transform ${open ? 'rotate-180' : ''}`} aria-hidden />
          </button>
        </>
      )}
    </li>
  )
}

function ratioTone(m: number | null | undefined) {
  if (m == null) return 'text-fg-muted'
  if (m < 0.995) return 'bg-emerald-400/10 text-emerald-400'
  if (m > 1.005) return 'bg-coral/10 text-coral'
  return 'bg-surface-raised text-fg-secondary'
}

export default function ForecastPanel({ symbol }: { symbol: string }) {
  const { data, isLoading, error } = useQuery({
    queryKey: ['forecast', symbol],
    queryFn: () => fetchForecast(symbol),
    enabled: !!symbol,
    staleTime: 30 * 60 * 1000,
    retry: 1,
  })
  const bench = data?.benchmark?.name ?? BENCHMARK_NAME
  const summary = useMemo(() => summarizeFullForecast(data), [data])
  // Columns follow the panel's own width (it sits in a narrow column on some
  // layouts): 4 in a row when each card gets ~220px, else 2, else 1.
  const [setGridEl, gridW] = useWidth<HTMLDivElement>(960)
  const cardCols = gridW >= 920 ? 4 : gridW >= 440 ? 2 : 1

  return (
    <div className="col-span-12 hud-panel p-4 sm:p-5" data-testid="forecast-panel">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
        <div className="flex flex-wrap items-center gap-2">
          <LineChart className="w-4 h-4 text-blue-400" />
          <h3 className="font-bold text-sm text-white tracking-wide">Price Forecast Range</h3>
          <span className="text-[10px] px-1.5 py-0.5 rounded border border-line-subtle text-fg-muted">Statistical</span>
          <span
            className="flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded border border-amber-400/40 bg-amber-400/10 text-amber-300"
            data-testid="forecast-experimental-badge"
          >
            <FlaskConical className="w-3 h-3" />
            {data?.label ?? EXPERIMENTAL_LABEL}
          </span>
        </div>
        {data && <span className="text-[10px] text-fg-muted">As of close {data.as_of} · {data.vol_annualized_pct}% annualized volatility</span>}
      </div>

      {isLoading ? (
        <>
          <p className="mb-2 text-[11px] text-fg-muted">Testing models on 2 years of prices…</p>
          <ForecastPanelSkeleton />
        </>
      ) : error || !data ? (
        <div className="flex items-start gap-2 rounded-xl border border-line-subtle bg-surface-raised/40 p-4 text-xs text-fg-muted">
          <Info className="w-4 h-4 shrink-0 mt-0.5" />
          {(error as Error)?.message || 'Forecast unavailable for this symbol.'}
        </div>
      ) : (
        <>
          <div className="rounded-2xl border border-line-subtle bg-surface-raised/30 p-3 sm:p-4">
            <FanChart data={data} />
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 px-1 text-[11px] text-fg-muted">
              <span className="flex items-center gap-1.5"><span className="w-4 border-t-2 border-coral" />Median path</span>
              <span className="flex items-center gap-1.5"><span className="h-2.5 w-4 rounded-sm bg-indigo-400/30" />80% range</span>
              <span className="flex items-center gap-1.5"><span className="h-2.5 w-4 rounded-sm bg-blue-400/15" />95% range</span>
              <span className="flex items-center gap-1.5"><span className="w-4 border-t border-dashed border-fg-muted" />{bench} (no change)</span>
              <span className="flex items-center gap-1.5"><span className="h-3 border-l border-dashed border-coral/60" />Horizons below</span>
            </div>
          </div>

          <div ref={setGridEl} className="mt-3 grid gap-3" style={{ gridTemplateColumns: `repeat(${cardCols}, minmax(0, 1fr))` }}>
            {data.horizons.map((row) => (
              <HorizonCard key={row.h} data={data} row={row} summary={summary?.horizons.find((x) => x.h === row.h)} />
            ))}
          </div>

          {/* Selected model per horizon, and why */}
          <section className="mt-5" data-testid="forecast-model-selection">
            <h4 className="mb-2 text-[12px] font-semibold text-fg-secondary">
              Model chosen for each horizon{data.model?.name ? <span className="font-normal text-fg-muted"> · family {data.model.name}</span> : null}
            </h4>
            <ul className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {data.horizons.map((row) => <ModelChoice key={row.h} row={row} bench={bench} />)}
            </ul>
          </section>

          {/* Out-of-sample test vs the benchmark — shown, not hidden */}
          <section className="mt-5" data-testid="forecast-eval-table">
            <h4 className="text-[12px] font-semibold text-fg-secondary">Out-of-sample test vs {bench}</h4>
            <p className="mb-2 text-[11px] text-fg-muted">
              {data.backtest.origins} walk-forward origins ({data.backtest.period[0]} → {data.backtest.period[1]}); scores from the later half.
              Error below 1.00× beats {bench}.
            </p>
            {(() => {
              const rows = data.horizons.map((row) => {
                const k = String(row.h)
                const ev = row.eval
                const cov = ev?.coverage ?? data.backtest.band_coverage[k] ?? {}
                return {
                  row, k,
                  m: ev?.rel_mae ?? data.backtest.mase_vs_naive[k],
                  dm: fmtP(ev?.dm_pvalue_holm ?? data.backtest.dm_pvalue_holm?.[k]),
                  dir: pct(ev?.dir_acc ?? data.backtest.directional_accuracy[k]),
                  dirP: fmtP(ev?.dir_pvalue ?? data.backtest.directional_pvalue[k]),
                  cov: `${pct(cov?.['80'])} / ${pct(cov?.['95'])}`,
                  beats: horizonReliability(data, row.h) === 'edge_in_backtest',
                  reason: noEdgeReason(ev),
                }
              })
              const edge = (r: (typeof rows)[number]) => (
                <span className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-medium ${r.beats
                  ? 'border-emerald-400/30 bg-emerald-400/10 text-emerald-400'
                  : 'border-amber-400/30 bg-amber-400/10 text-amber-400'}`}>{r.beats ? 'Edge' : 'No edge'}</span>
              )
              const ratio = (r: (typeof rows)[number]) => (
                <span className={`rounded-md px-1.5 py-0.5 font-mono tabular-nums ${ratioTone(r.m)}`}>{r.m != null ? `${r.m.toFixed(2)}×` : '—'}</span>
              )
              return (
                <>
                  {/* md+: table */}
                  <div className="hidden overflow-hidden rounded-xl border border-line-subtle md:block">
                    <table className="w-full text-[12px]">
                      <thead className="bg-surface-raised/50 text-[11px] text-fg-muted">
                        <tr className="text-left">
                          <th scope="col" className="px-3 py-2 font-medium">Horizon</th>
                          <th scope="col" className="px-3 py-2 font-medium">Selected model</th>
                          <th scope="col" className="px-3 py-2 text-right font-medium" title={`Mean absolute error divided by ${bench}'s; below 1.00 is better`}>Error vs {bench}</th>
                          <th scope="col" className="px-3 py-2 text-right font-medium" title="Diebold-Mariano test vs the benchmark, Holm-adjusted across horizons">DM p</th>
                          <th scope="col" className="px-3 py-2 text-right font-medium" title="Direction hit rate; Pesaran-Timmermann p-value">Direction</th>
                          <th scope="col" className="px-3 py-2 text-right font-medium" title="Share of later outcomes inside the 80% / 95% range">Range 80 / 95</th>
                          <th scope="col" className="px-3 py-2 font-medium">Edge</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-line-subtle text-fg-secondary">
                        {rows.map((r) => (
                          <tr key={r.k} className="align-top transition-colors hover:bg-surface-raised/30">
                            <th scope="row" className="whitespace-nowrap px-3 py-2.5 text-left font-semibold text-fg-primary">{horizonLabel(r.row.h)}</th>
                            <td className="px-3 py-2.5">{r.row.model?.primary_label ?? '—'}</td>
                            <td className="px-3 py-2.5 text-right">{ratio(r)}</td>
                            <td className="px-3 py-2.5 text-right font-mono tabular-nums">{r.dm}</td>
                            <td className="whitespace-nowrap px-3 py-2.5 text-right font-mono tabular-nums">{r.dir} <span className="text-fg-muted">p={r.dirP}</span></td>
                            <td className="whitespace-nowrap px-3 py-2.5 text-right font-mono tabular-nums">{r.cov}</td>
                            <td className="px-3 py-2.5">
                              {edge(r)}
                              {r.reason && <div className="mt-1 text-[11px] text-fg-muted">{r.reason}</div>}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {/* < md: one card per horizon */}
                  <ul className="space-y-2 md:hidden">
                    {rows.map((r) => (
                      <li key={r.k} className="rounded-xl border border-line-subtle bg-surface-raised/30 p-3">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[13px] font-semibold text-fg-primary">{horizonLabel(r.row.h)}</span>
                          {edge(r)}
                        </div>
                        <div className="mt-0.5 text-[11px] text-fg-muted">{r.row.model?.primary_label ?? '—'}</div>
                        <div className="mt-2 space-y-1.5 text-[11px]">
                          {([
                            [`Error vs ${bench}`, ratio(r)],
                            ['DM p', <span key="dm" className="font-mono tabular-nums text-fg-secondary">{r.dm}</span>],
                            ['Direction', <span key="dir" className="font-mono tabular-nums text-fg-secondary">{r.dir} <span className="text-fg-muted">p={r.dirP}</span></span>],
                            ['Range 80 / 95', <span key="cov" className="font-mono tabular-nums text-fg-secondary">{r.cov}</span>],
                          ] as const).map(([k, v]) => (
                            <div key={k} className="flex items-center justify-between gap-3">
                              <span className="text-fg-muted">{k}</span>{v}
                            </div>
                          ))}
                        </div>
                        {r.reason && <p className="mt-2 text-[11px] text-fg-muted">{r.reason}</p>}
                      </li>
                    ))}
                  </ul>
                </>
              )
            })()}
          </section>

          <div className="mt-5 flex items-start gap-2.5 rounded-xl border border-amber-400/25 bg-amber-400/[0.06] p-3 text-[11px] leading-relaxed text-fg-muted">
            <AlertTriangle className="w-4 h-4 shrink-0 text-amber-400 mt-0.5" aria-hidden />
            <span>
              <strong className="text-fg-secondary">Experimental — not investment advice.</strong>{' '}
              {mlStatusSentence(data.ml_model)}{' '}
              {data.disclaimer} {data.method}
              {data.model_state?.fit_date && (
                <> Parameters fitted {data.model_state.fit_date}
                  {data.model_state.mode === 'filtered' ? `; ${data.model_state.bars_since_fit ?? 0} newer bars updated by Kalman filter, no refit.` : '.'}</>
              )}
            </span>
          </div>
        </>
      )}
    </div>
  )
}
