'use client'

import { useState, useEffect, useRef, useCallback, useMemo } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  X, TrendingUp, TrendingDown, Star, StarOff, BarChart2, LineChart,
  Activity, Zap, ExternalLink, RefreshCw, BookmarkPlus, Bell,
  ChevronDown, ChevronUp, ArrowUpRight, ArrowDownRight, Info,
} from 'lucide-react'
import Link from 'next/link'
import { ChartContainer, ChartTooltip, type ChartConfig } from '@/components/ui/line-charts-1'
import { Area, ComposedChart, XAxis, YAxis } from 'recharts'
import { useThemeTokens } from '@/hooks/useThemeTokens'
import { useMarketPhase } from '@/hooks/useMarketRefresh'
import { TONE_TEXT } from '@/lib/toneClasses'

// ── Types ─────────────────────────────────────────────────────────────────────
export interface SnapshotStock {
  symbol: string
  name?: string
  price?: number
  change?: number
  change_percent?: number
  exchange?: string
  currency?: string
  market_cap?: number
  pe_ratio?: number
  volume?: number
  avg_volume?: number
  week_52_high?: number
  week_52_low?: number
  country?: string
  flag?: string
}

interface Props {
  stock: SnapshotStock | null
  onClose: () => void
  onAddToWatchlist?: (symbol: string) => void
}

// ── Helpers ───────────────────────────────────────────────────────────────────
function fmt(n: number | undefined, digits = 2, prefix = '$') {
  if (n == null || !Number.isFinite(n)) return '—'
  if (n >= 1e12) return `${prefix}${(n / 1e12).toFixed(2)}T`
  if (n >= 1e9) return `${prefix}${(n / 1e9).toFixed(2)}B`
  if (n >= 1e6) return `${prefix}${(n / 1e6).toFixed(2)}M`
  return `${prefix}${n.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits })}`
}
function fmtVol(n: number | undefined) {
  if (n == null || !Number.isFinite(n)) return '—'
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`
  return String(n)
}

/** "Live · 2:41 PM ET" while open, else "As of Fri 4:00 PM ET" (quote/bar time, not the clock). */
function asOfLabel(ms: number | undefined, live: boolean): string {
  if (!ms) return live ? 'Live' : 'Delayed'
  const d = new Date(ms)
  const time = d.toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' })
  if (live) return `Live · ${time} ET`
  const day = d.toLocaleDateString('en-US', { timeZone: 'America/New_York', weekday: 'short' })
  return `As of ${day} ${time} ET`
}

// ── Recharts-based stock area chart ──────────────────────────────────────────
function StockAreaChart({ positive, prices }: { positive: boolean; prices: number[] }) {
  const t = useThemeTokens()
  const color = positive ? '#34d399' : '#f87171'
  const gradId = positive ? 'stockGradGreen' : 'stockGradRed'

  const chartConfig: ChartConfig = {
    price: { label: 'Price', color },
  }

  const data = useMemo(() => {
    const raw = prices.length >= 2 ? prices : [1, 1]
    // Sample down to ~80 points for performance
    const step = Math.max(1, Math.floor(raw.length / 80))
    return raw
      .filter((_, i) => i % step === 0 || i === raw.length - 1)
      .map((v, i) => ({ idx: i, price: v }))
  }, [prices])

  const [minPrice, maxPrice] = useMemo(() => {
    if (!data.length) return [0, 1]
    const vals = data.map(d => d.price)
    const min = Math.min(...vals)
    const max = Math.max(...vals)
    const pad = (max - min) * 0.08 || 1
    return [min - pad, max + pad]
  }, [data])

  if (data.length < 2) return null

  return (
    <ChartContainer
      config={chartConfig}
      className="h-full w-full !aspect-auto [&_.recharts-curve.recharts-tooltip-cursor]:stroke-initial"
    >
      <ComposedChart data={data} margin={{ top: 4, right: 4, left: 4, bottom: 4 }}>
        <defs>
          <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={color} stopOpacity={0.30} />
            <stop offset="100%" stopColor={color} stopOpacity={0.02} />
          </linearGradient>
        </defs>
        <XAxis dataKey="idx" hide />
        <YAxis domain={[minPrice, maxPrice]} hide />
        <ChartTooltip
          content={({ active, payload }) => {
            if (!active || !payload?.length) return null
            const val = payload[0].value as number
            return (
              <div className="rounded-lg border border-line-subtle bg-surface-raised px-3 py-1.5 text-xs shadow-xl">
                <span className="font-mono font-bold" style={{ color }}>
                  ${val.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </span>
              </div>
            )
          }}
          cursor={{ stroke: 'rgba(255,255,255,0.15)', strokeWidth: 1 }}
        />
        <Area
          type="monotone"
          dataKey="price"
          stroke={color}
          strokeWidth={1.5}
          fill={`url(#${gradId})`}
          dot={false}
          activeDot={{ r: 3, fill: color, stroke: t.surfaceBase, strokeWidth: 2 }}
        />
      </ComposedChart>
    </ChartContainer>
  )
}

// ── Chart tab → Yahoo Finance range/interval ───────────────────────────────────
function chartRangeParam(tab: ChartTab): string {
  switch (tab) {
    case '1D': return '1d'
    case '5D': return '5d'
    case '1M': return '1mo'
    case '3M': return '3mo'
    case '1Y': return '1y'
  }
}

// ── Quick Stat Row ─────────────────────────────────────────────────────────────
function StatRow({ label, value, highlight }: { label: string; value: string; highlight?: 'green' | 'red' | 'blue' }) {
  const cls = highlight === 'green' ? TONE_TEXT.positive : highlight === 'red' ? TONE_TEXT.negative : highlight === 'blue' ? TONE_TEXT.info : 'text-fg-primary'
  return (
    <div className="flex items-center justify-between gap-3 py-2.5 border-b border-line-subtle last:border-0">
      <span className="shrink-0 text-[11px] text-fg-muted font-medium">{label}</span>
      <span className={`min-w-0 text-right text-[12px] font-bold font-mono tabular-nums ${cls}`}>{value}</span>
    </div>
  )
}

// ── Chart Tab ─────────────────────────────────────────────────────────────────
type ChartTab = '1D' | '5D' | '1M' | '3M' | '1Y'
const CHART_TABS: ChartTab[] = ['1D', '5D', '1M', '3M', '1Y']

// ── Main Modal ────────────────────────────────────────────────────────────────
export default function StockSnapshotModal({ stock, onClose, onAddToWatchlist }: Props) {
  const [chartTab, setChartTab] = useState<ChartTab>('1D')
  const [chartType, setChartType] = useState<'line' | 'candle'>('line')
  const [inWatchlist, setInWatchlist] = useState(false)
  const [alertSet, setAlertSet] = useState(false)

  // Live quote + candle data
  const [liveStock, setLiveStock] = useState<SnapshotStock | null>(null)
  const [sparkPrices, setSparkPrices] = useState<number[]>([])
  const [dataLoading, setDataLoading] = useState(false)
  // Volume and quote time: Finnhub /quote has no volume, so the session volume
  // is summed from the 1D bars; the "as of" time is the quote's own timestamp.
  const [sessionVolume, setSessionVolume] = useState<number | undefined>(undefined)
  const [quoteTime, setQuoteTime] = useState<number | undefined>(undefined)
  const [lastBarTime, setLastBarTime] = useState<number | undefined>(undefined)
  const phase = useMarketPhase()

  // Merge prop with live quote (live takes precedence when available)
  const s = liveStock ?? stock
  const up = (s?.change_percent ?? 0) >= 0
  const neon = up ? '#34d399' : '#f87171'
  const neonBg = up ? 'rgba(52,211,153,' : 'rgba(248,113,113,'

  // Escape key
  useEffect(() => {
    const handler = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [onClose])

  // Fetch live quote + basic-financials whenever modal opens on a new symbol
  useEffect(() => {
    if (!stock?.symbol) return
    setLiveStock(null)
    setSparkPrices([])
    setSessionVolume(undefined)
    setQuoteTime(undefined)
    setLastBarTime(undefined)
    let cancelled = false

    async function fetchLiveData() {
      setDataLoading(true)
      try {
        // Parallel: Finnhub quote (price) + basic-financials (52W, market cap, P/E) + profile (exchange, name)
        const [quoteRes, metricsRes, profileRes] = await Promise.allSettled([
          fetch(`/api/finnhub?type=quote&symbol=${encodeURIComponent(stock!.symbol)}`),
          fetch(`/api/finnhub?type=basic-financials&symbol=${encodeURIComponent(stock!.symbol)}`),
          fetch(`/api/finnhub?type=profile&symbol=${encodeURIComponent(stock!.symbol)}`),
        ])

        if (cancelled) return

        let livePrice: number | undefined
        let liveChange: number | undefined
        let liveChangePct: number | undefined
        let liveVolume: number | undefined

        if (quoteRes.status === 'fulfilled' && quoteRes.value.ok) {
          const q = await quoteRes.value.json()
          // Finnhub quote: c=current, d=change, dp=change%, v=volume
          if (q?.c) {
            livePrice = q.c
            liveChange = q.d
            liveChangePct = q.dp
            liveVolume = q.v || undefined
            if (q.t) setQuoteTime(Number(q.t) * 1000)
          }
        }

        let metricPatch: Partial<SnapshotStock> = {}
        if (metricsRes.status === 'fulfilled' && metricsRes.value.ok) {
          const m = await metricsRes.value.json()
          const mt = m?.metric ?? {}
          // Finnhub basic-financials metric keys:
          // 52WeekHigh, 52WeekLow, marketCapitalization (in millions),
          // peBasicExclExtraItemsTTM, 10DayAverageTradingVolume (in millions shares)
          metricPatch = {
            week_52_high: mt['52WeekHigh'] ? Number(mt['52WeekHigh']) : undefined,
            week_52_low: mt['52WeekLow'] ? Number(mt['52WeekLow']) : undefined,
            market_cap: mt['marketCapitalization'] ? Number(mt['marketCapitalization']) * 1e6 : undefined,
            pe_ratio: mt['peBasicExclExtraItemsTTM'] ? Number(mt['peBasicExclExtraItemsTTM']) : (mt['peTTM'] ? Number(mt['peTTM']) : undefined),
            avg_volume: mt['10DayAverageTradingVolume'] ? Number(mt['10DayAverageTradingVolume']) * 1e6 : undefined,
          }
        }

        // Profile: company name, exchange, currency, country
        let profilePatch: Partial<SnapshotStock> = {}
        if (profileRes.status === 'fulfilled' && profileRes.value.ok) {
          const p = await profileRes.value.json()
          if (p && p.name) {
            profilePatch = {
              name: p.name || stock!.name,
              exchange: p.exchange || stock!.exchange,
              currency: p.currency || stock!.currency,
              country: p.country || stock!.country,
            }
          }
        }

        setLiveStock({
          ...(stock as SnapshotStock),
          ...profilePatch,
          ...metricPatch,
          ...(livePrice ? {
            price: livePrice,
            change: liveChange,
            change_percent: liveChangePct,
            volume: liveVolume,
          } : {}),
        })
      } catch { /* non-fatal */ } finally {
        if (!cancelled) setDataLoading(false)
      }
    }
    fetchLiveData()
    return () => { cancelled = true }
  }, [stock?.symbol])

  // Fetch chart data whenever symbol or chart tab changes (Yahoo Finance)
  useEffect(() => {
    if (!stock?.symbol) return
    let cancelled = false
    const range = chartRangeParam(chartTab)

    async function fetchChart() {
      try {
        const res = await fetch(
          `/api/quotes/chart?symbol=${encodeURIComponent(stock!.symbol)}&range=${range}`
        )
        if (!res.ok || cancelled) return
        const data = await res.json()
        if (Array.isArray(data.closes) && data.closes.length > 1) {
          setSparkPrices(data.closes.filter((v: number) => v > 0))
        } else {
          setSparkPrices([])
        }
        if (range === '1d' && Array.isArray(data.volumes)) {
          const v = data.volumes.reduce((a: number, b: number) => a + (Number.isFinite(b) ? b : 0), 0)
          setSessionVolume(v > 0 ? v : undefined)
          const ts: number[] = Array.isArray(data.timestamps) ? data.timestamps : []
          if (ts.length) setLastBarTime(ts[ts.length - 1] * 1000)
        }
      } catch { /* non-fatal */ }
    }
    fetchChart()
    return () => { cancelled = true }
  }, [stock?.symbol, chartTab])

  const handleWatchlist = useCallback(() => {
    setInWatchlist(v => !v)
    if (stock) onAddToWatchlist?.(stock.symbol)
  }, [stock, onAddToWatchlist])

  if (!stock) return null

  const aiSignal = up ? 'Bullish' : (s?.change_percent ?? 0) < -2 ? 'Bearish' : 'Neutral'
  const aiColor = aiSignal === 'Bullish' ? TONE_TEXT.positive : aiSignal === 'Bearish' ? TONE_TEXT.negative : TONE_TEXT.caution
  const volume = s?.volume ?? sessionVolume
  const rangeHigh = sparkPrices.length ? Math.max(...sparkPrices) : undefined
  const rangeLow = sparkPrices.length ? Math.min(...sparkPrices) : undefined
  const sessionLabel = chartTab === '1D' && phase !== 'open' && lastBarTime
    ? `Last session · ${new Date(lastBarTime).toLocaleDateString('en-US', { timeZone: 'America/New_York', weekday: 'short', month: 'short', day: 'numeric' })}`
    : chartTab === '1D' ? 'Today · 1D' : `${chartTab} range`

  return (
    <AnimatePresence>
      {stock && (
        <>
          {/* Backdrop */}
          <motion.div
            key="backdrop"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            // Dim + blur the page so the busy heatmap behind cannot bleed into the card
            // (colour via .qt-modal-backdrop: inline backgrounds lose to a global rule).
            className="qt-modal-backdrop fixed inset-0 z-[999] cursor-pointer"
            style={{ backdropFilter: 'blur(10px)', WebkitBackdropFilter: 'blur(10px)' }}
            onClick={onClose}
          />

          {/* Modal */}
          <motion.div
            key="modal"
            initial={{ opacity: 0, scale: 0.93, y: 32 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.93, y: 32 }}
            transition={{ type: 'spring', stiffness: 340, damping: 28 }}
            className="fixed inset-0 z-[1000] flex items-center justify-center p-4"
            style={{ pointerEvents: 'none' }}
          >
            <div
              role="dialog"
              aria-modal="true"
              aria-label={`${stock.name || stock.symbol} (${stock.symbol}) snapshot`}
              // Opaque chrome surface (.qt-modal-surface): --surface-raised is ~13% white
              // in dark mode, which let the heatmap tiles show through every stat.
              className="qt-modal-surface relative w-full max-w-3xl max-h-[90vh] overflow-hidden flex flex-col"
              style={{
                pointerEvents: 'auto',
                border: '1px solid var(--border-default)',
                borderTop: '1px solid var(--border-strong)',
                borderRadius: 24,
                boxShadow: [
                  'inset 0 1px 0 rgba(255,255,255,0.10)',
                  'inset 1px 0 0 rgba(255,255,255,0.05)',
                  `0 0 0 1px ${neonBg}0.12)`,
                  `0 24px 80px rgba(0,0,0,0.7)`,
                  `0 8px 32px rgba(0,0,0,0.5)`,
                ].join(', '),
              }}
            >
              {/* Neon top accent */}
              <div className="absolute inset-x-0 top-0 h-[2px] rounded-t-3xl" style={{ background: `linear-gradient(90deg, transparent, ${neon}, transparent)` }} />

              {/* ── HEADER ──────────────────────────────────────────────────── */}
              <div className="px-5 pt-5 pb-4 border-b border-line-subtle shrink-0">
                <div className="flex items-start justify-between gap-4">
                  <div className="flex-1 min-w-0">
                    {/* Company row */}
                    <div className="flex items-center gap-3 mb-1.5">
                      {stock.flag && (
                        <span className="text-2xl leading-none">{stock.flag}</span>
                      )}
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <h2 className="text-lg font-black text-fg-primary tracking-tight truncate">{stock.name || stock.symbol}</h2>
                          <span className="text-fg-muted font-mono text-sm font-bold">({stock.symbol})</span>
                          {stock.exchange && (
                            <span className="px-1.5 py-0.5 rounded-md bg-surface-raised border border-line-default text-[9px] font-bold text-fg-secondary font-mono uppercase tracking-wide">
                              {stock.exchange}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>

                    {/* Price row */}
                    <div className="flex items-center gap-3 flex-wrap">
                      <span className="text-3xl font-black font-mono tabular-nums text-fg-primary">
                        {s?.currency === 'JPY' ? '¥' : s?.currency === 'EUR' ? '€' : s?.currency === 'GBP' ? '£' : '$'}
                        {(s?.price ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      </span>
                      {dataLoading && <RefreshCw className="w-3.5 h-3.5 text-fg-muted animate-spin" />}
                      <div className="flex items-center gap-1.5">
                        <div className="flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-bold"
                          style={{ background: neonBg + '0.12)', border: `1px solid ${neonBg}0.4)`, color: neon }}>
                          {up ? <ArrowUpRight className="w-3 h-3" /> : <ArrowDownRight className="w-3 h-3" />}
                          {up ? '+' : ''}{(s?.change ?? 0).toFixed(2)} ({up ? '+' : ''}{(s?.change_percent ?? 0).toFixed(2)}%)
                        </div>
                      </div>
                    </div>

                    {/* AI signal strip */}
                    {/* Status strip: chips wrap as whole units on narrow screens. */}
                    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] font-semibold">
                      <span className="flex items-center gap-1 whitespace-nowrap" title="Today's move: above 0% bullish, below -2% bearish">
                        <Zap className="w-3 h-3 text-amber-500" aria-hidden />
                        <span className="text-fg-muted">Momentum</span>
                        <span className={aiColor}>{aiSignal}</span>
                      </span>
                      <span className="flex items-center gap-1.5 whitespace-nowrap text-fg-muted">
                        <span className={`h-1.5 w-1.5 rounded-full ${phase === 'open' ? 'bg-emerald-500 motion-safe:animate-pulse' : phase === 'extended' ? 'bg-amber-500' : 'bg-slate-400'}`} aria-hidden />
                        {phase === 'open' ? 'Market open' : phase === 'extended' ? 'Extended hours' : 'Market closed'}
                      </span>
                      <span className="whitespace-nowrap text-fg-muted">
                        {dataLoading ? 'Updating…' : asOfLabel(quoteTime ?? lastBarTime, phase === 'open')}
                      </span>
                    </div>
                  </div>

                  {/* Actions */}
                  <div className="flex items-center gap-2 shrink-0">
                    <motion.button
                      whileHover={{ scale: 1.08 }} whileTap={{ scale: 0.92 }}
                      onClick={handleWatchlist}
                      className="mac-btn mac-btn-icon"
                      title={inWatchlist ? 'Remove from watchlist' : 'Add to watchlist'}
                    >
                      {inWatchlist ? <Star className="w-4 h-4 text-amber-400" fill="#fbbf24" /> : <StarOff className="w-4 h-4" />}
                    </motion.button>
                    <motion.button
                      whileHover={{ scale: 1.08 }} whileTap={{ scale: 0.92 }}
                      onClick={() => setAlertSet(v => !v)}
                      className={`mac-btn mac-btn-icon ${alertSet ? 'mac-btn-active' : ''}`}
                      title="Set alert"
                    >
                      <Bell className="w-4 h-4" />
                    </motion.button>
                    <motion.button
                      whileHover={{ scale: 1.08 }} whileTap={{ scale: 0.92 }}
                      onClick={onClose}
                      className="mac-btn mac-btn-icon"
                    >
                      <X className="w-4 h-4" />
                    </motion.button>
                  </div>
                </div>
              </div>

              {/* ── BODY ────────────────────────────────────────────────────── */}
              <div className="flex flex-col md:flex-row flex-1 overflow-y-auto md:overflow-hidden">

                {/* LEFT: Chart */}
                <div className="flex-1 shrink-0 md:shrink min-w-0 flex flex-col md:min-h-0 border-b md:border-b-0 md:border-r border-line-subtle">

                  {/* Chart toolbar */}
                  <div className="flex items-center justify-between gap-3 px-4 py-2 border-b border-line-subtle shrink-0 overflow-x-auto mac-scrollbar">
                    {/* Time tabs (Segmented Style) */}
                    <div className="flex items-center p-1 rounded-xl border border-line-subtle shadow-inner shrink-0">
                      {CHART_TABS.map(tab => (
                        <button key={tab} onClick={() => setChartTab(tab)}
                          className={`relative flex items-center justify-center min-w-[34px] px-2 h-7 rounded-lg text-[10px] font-mono font-black transition-all ${
                            chartTab === tab
                              ? 'bg-surface-raised text-fg-primary shadow-theme-sm border border-line-default'
                              : 'text-fg-muted hover:text-fg-secondary border border-transparent'
                          }`}>
                          {chartTab === tab && (
                            <div className="absolute inset-x-0 bottom-0 h-px bg-gradient-to-r from-transparent via-[#00D4FF] to-transparent opacity-80" />
                          )}
                          {tab}
                        </button>
                      ))}
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      {/* Chart type (Segmented Style) */}
                      <div className="flex items-center p-1 rounded-xl border border-line-subtle shadow-inner">
                        <button onClick={() => setChartType('line')}
                          className={`relative flex items-center justify-center w-[34px] h-7 rounded-lg transition-all ${
                            chartType === 'line'
                               ? 'bg-surface-raised text-[#00D4FF] shadow-theme-sm border border-line-default'
                              : 'text-fg-muted hover:text-fg-secondary border border-transparent'
                          }`}>
                          {chartType === 'line' && <div className="absolute inset-x-0 bottom-0 h-px bg-gradient-to-r from-transparent via-[#00D4FF] to-transparent opacity-80" />}
                          <LineChart className="w-3.5 h-3.5" />
                        </button>
                        <button onClick={() => setChartType('candle')}
                          className={`relative flex items-center justify-center w-[34px] h-7 rounded-lg transition-all ${
                            chartType === 'candle'
                               ? 'bg-surface-raised text-[#00D4FF] shadow-theme-sm border border-line-default'
                              : 'text-fg-muted hover:text-fg-secondary border border-transparent'
                          }`}>
                          {chartType === 'candle' && <div className="absolute inset-x-0 bottom-0 h-px bg-gradient-to-r from-transparent via-[#00D4FF] to-transparent opacity-80" />}
                          <BarChart2 className="w-3.5 h-3.5" />
                        </button>
                      </div>

                      {/* Open in Research */}
                      <Link prefetch={false} href={`/research?symbol=${stock.symbol}`}
                        className="flex items-center justify-center w-8 h-8 rounded-xl bg-surface-raised border border-line-default text-fg-secondary hover:text-[#00D4FF] hover:border-[#00D4FF]/30 transition-all shadow-theme-sm"
                        title="Open in Research">
                        <ExternalLink className="w-3.5 h-3.5" />
                      </Link>
                    </div>
                  </div>

                  {/* Chart area */}
                  {/* Explicit height: inside the scrolling phone layout a flex-1/h-full
                      chain resolved to 0px and Recharts drew nothing. */}
                  <div className="relative shrink-0 h-60 md:h-auto md:flex-1 md:min-h-[16rem]">
                    <div className="absolute inset-4 rounded-2xl overflow-hidden"
                      style={{ background: 'var(--surface-base)', border: '1px solid var(--border-subtle)' }}>
                      {sparkPrices.length >= 2 ? (
                        <StockAreaChart positive={up} prices={sparkPrices} />
                      ) : (
                        <div className="flex h-full items-center justify-center text-xs text-fg-muted" role="status">
                          {dataLoading ? 'Loading chart…' : 'No price history for this range'}
                        </div>
                      )}

                      {/* High/low of the range actually on screen (was 52W labels pinned to
                          any range, plus a price line at a fixed 22%/78% height). */}
                      {rangeHigh != null && (
                        <div className="pointer-events-none absolute top-2 left-3 text-[10px] font-mono text-fg-muted font-bold">H {fmt(rangeHigh)}</div>
                      )}
                      {rangeLow != null && (
                        <div className="pointer-events-none absolute bottom-2 left-3 text-[10px] font-mono text-fg-muted font-bold">L {fmt(rangeLow)}</div>
                      )}
                      <div className={`pointer-events-none absolute top-2 right-3 text-[10px] font-mono font-bold ${up ? TONE_TEXT.positive : TONE_TEXT.negative}`}>
                        {sessionLabel}
                      </div>
                    </div>
                  </div>

                  {/* Volume bar */}
                  <div className="px-4 pb-3 shrink-0">
                    <div className="flex items-center justify-between mb-1">
                      <span className="text-[9px] text-fg-muted font-mono uppercase tracking-widest">Volume</span>
                      <span className="text-[10px] text-fg-secondary font-mono font-bold">{fmtVol(volume)}</span>
                    </div>
                    <div className="h-1.5 rounded-full overflow-hidden" style={{ background: 'rgba(255,255,255,0.06)' }}>
                      <motion.div className="h-full rounded-full"
                        initial={{ width: 0 }}
                        animate={{ width: `${volume && s?.avg_volume ? Math.min(100, (volume / s.avg_volume) * 60) : 0}%` }}
                        transition={{ duration: 0.8, ease: 'easeOut' }}
                        style={{ background: neon }}
                      />
                    </div>
                    <div className="text-[9px] text-fg-muted mt-0.5 font-mono">Avg: {fmtVol(s?.avg_volume)}</div>
                  </div>
                </div>

                {/* RIGHT: Quick Stats */}
                <div className="w-full md:w-52 shrink-0 flex flex-col">
                  <div className="px-4 py-3 border-b border-line-subtle shrink-0">
                    <span className="text-[9px] font-bold uppercase tracking-[0.18em] text-fg-muted">Quick Stats</span>
                  </div>
                  <div className="flex-1 overflow-y-auto px-4 py-1 mac-scrollbar">
                    <StatRow label="Market Cap"  value={fmt(s?.market_cap, 2, '')} />
                    <StatRow label="P/E Ratio"   value={s?.pe_ratio?.toFixed(2) ?? '—'} />
                    <StatRow label="Volume"      value={fmtVol(volume)} highlight="blue" />
                    <StatRow label="Avg Volume"  value={fmtVol(s?.avg_volume)} />
                    <StatRow label="52W High"    value={fmt(s?.week_52_high)} highlight="green" />
                    <StatRow label="52W Low"     value={fmt(s?.week_52_low)}  highlight="red" />
                    <StatRow label="Currency"    value={s?.currency ?? 'USD'} />
                    <StatRow label="Exchange"    value={s?.exchange ?? '—'} />

                    {/* 52W Range bar */}
                    {s?.week_52_high && s?.week_52_low && s?.price && (
                      <div className="mt-3">
                        <div className="flex items-center justify-between mb-1.5">
                          <span className="text-[9px] text-fg-muted font-mono">52W Range</span>
                          <span className="text-[9px] text-fg-muted font-mono font-bold">
                            {Math.round(((s.price - s.week_52_low!) / (s.week_52_high! - s.week_52_low!)) * 100)}%
                          </span>
                        </div>
                        <div className="h-1.5 rounded-full overflow-hidden" style={{ background: 'rgba(255,255,255,0.06)' }}>
                          <motion.div className="h-full rounded-full"
                            initial={{ width: 0 }}
                            animate={{ width: `${Math.min(100, Math.max(0, ((s.price - s.week_52_low!) / (s.week_52_high! - s.week_52_low!)) * 100))}%` }}
                            transition={{ duration: 0.9, ease: 'easeOut', delay: 0.2 }}
                            style={{ background: 'linear-gradient(90deg, #34d399, #fbbf24, #f87171)' }}
                          />
                        </div>
                        <div className="flex justify-between mt-1">
                          <span className="text-[8px] font-mono text-red-400">{fmt(s.week_52_low)}</span>
                          <span className="text-[8px] font-mono text-emerald-400">{fmt(s.week_52_high)}</span>
                        </div>
                      </div>
                    )}
                  </div>

                  {/* CTA */}
                  <div className="p-4 border-t border-line-subtle shrink-0 space-y-2">
                    <Link prefetch={false} href={`/research?symbol=${stock.symbol}`}
                      className="mac-btn mac-btn-lg w-full flex items-center justify-center gap-2 text-[11px]"
                      style={{ background: 'linear-gradient(135deg, rgba(0,122,255,0.3), rgba(0,212,255,0.2))', borderColor: 'rgba(0,122,255,0.5)', color: '#60b0ff' }}
                      onClick={onClose}>
                      <ExternalLink className="w-3.5 h-3.5" />
                      Full Analysis
                    </Link>
                    <button onClick={handleWatchlist}
                      className={`mac-btn w-full text-[11px] ${inWatchlist ? 'mac-btn-active' : ''}`}>
                      <BookmarkPlus className="w-3.5 h-3.5" />
                      {inWatchlist ? 'In Watchlist' : 'Add to Watchlist'}
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  )
}
