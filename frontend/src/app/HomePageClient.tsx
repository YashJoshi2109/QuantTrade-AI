'use client'

import Link from 'next/link'
import { useQuery, keepPreviousData } from '@tanstack/react-query'
import { useState, useEffect, useMemo, useCallback, useRef } from 'react'
import AppLayout from '@/components/AppLayout'
import MobileLayout from '@/components/layout/MobileLayout'
import MobileDashboard from '@/components/layout/MobileDashboard'
import { useNewsFeed } from '@/hooks/useNewsFeed'
import { feedItemToNewsArticle } from '@/lib/newsFeed'
import { useClientNow } from '@/lib/use-client-now'
import { alertBadgeLabel, alertSummary, alertsEmptyText, alertsHeading, isSessionMove, moveText } from '@/lib/predictionAlertCopy'
import { useAuth } from '@/contexts/AuthContext'
import { HOME_HEADING } from '@/lib/seo'
import { motion, AnimatePresence } from 'framer-motion'
import {
  TrendingUp,
  TrendingDown,
  Sparkles,
  Zap,
  ArrowRight,
  Activity,
  BarChart3,
  RefreshCw,
  Globe,
  Target,
  ShieldAlert,
  Minus,
  Eye,
  Clock,
  Signal,
  Layers,
  MapPin,
  DollarSign,
} from 'lucide-react'
import {
  fetchSectorPerformance,
  fetchMarketMovers,
  fetchPredictionAlerts,
  fetchQuote,
  fetchFinnhubQuote,
  getWatchlist,
  SectorPerformance,
  QuoteData,
  StockPerformance,
} from '@/lib/api'
import { fetchContinentNews, type ContinentNewsData } from '@/lib/monitor-extended-api'
import {
  collectRegionalDashboardNews,
  buildWireNewsItems,
  mergeGlobalDashboardNews,
} from '@/lib/dashboard-continent-news'
import DashboardMagicNewsPanel from '@/components/dashboard/DashboardMagicNewsPanel'
import { useExchangeHeatmap } from '@/hooks/useExchangeHeatmap'
import type { ExchangeSector } from '@/app/api/exchange/heatmap/route'
import MarketNewsGrid from '@/components/MarketNewsGrid'
import MarketIntelligence from '@/components/dashboard/intel/MarketIntelligence'
import TickerLogo from '@/components/TickerLogo'
import { formatNumber, formatPercent, isNumber } from '@/lib/format'
import { computeBreadth, classifyChange } from '@/lib/marketBreadth'
import { isIndexLevel, formatLevelOrPrice, displaySymbol } from '@/lib/quoteDisplay'
import { normalizeMoverRows } from '@/lib/movers'
import { MoversCoverageNote } from '@/components/MoversCoverageNote'
import { SkeletonMoversSection, SkeletonSectorPerformance } from '@/components/Skeleton'
import IndicesBarSkeleton from '@/components/loading/IndicesBarSkeleton'
import { ProCard } from '@/components/ui/pro'
import IpoRadarWidget from '@/components/IpoRadarWidget'
import EconomicCalendarStrip from '@/components/EconomicCalendarStrip'
import MoversHeatmap from '@/components/MoversHeatmap'
import {
  CONTINENTS,
  type Continent,
  DISPLAY_CURRENCIES,
  ALWAYS_ON_MACRO_SYMBOLS,
  CONTINENT_DASHBOARD_INDEX_SYMBOLS,
  getExchangeById,
  getExchangesByContinent,
  type Exchange,
} from '@/lib/world-exchanges'
import type { IndexQuote } from '@/app/api/quotes/indices/route'
import { buildMarketTape, type MarketTapeItem } from '@/lib/market-tape'
import { QuoteActivityFlash, moversActivityFingerprint } from '@/components/QuoteActivityFlash'
import { GlassMoversPanel } from '@/components/continent-dashboard'
import { useMarketMovers, useSectorPerformance } from '@/lib/marketQueries'
import { LivePrice } from '@/components/motion/PriceFlash'
import { TabGroup, TabIndicator } from '@/components/motion/TabIndicator'

/** Local clock: morning 5–11, afternoon 12–16, evening otherwise. */
function getTimeBasedGreeting(d = new Date()): string {
  const h = d.getHours()
  if (h >= 5 && h < 12) return 'Good morning'
  if (h >= 12 && h < 17) return 'Good afternoon'
  return 'Good evening'
}

// ─── World Indices Hook ───────────────────────────────────────────────────────
function useWorldIndices(continent: Continent) {
  return useQuery({
    queryKey: ['worldIndices', continent],
    queryFn: async (): Promise<IndexQuote[]> => {
      const res = await fetch(`/api/quotes/indices?continent=${continent}`)
      if (!res.ok) return []
      return res.json()
    },
    refetchInterval: 120_000,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  })
}

// ─── Region / exchange movers (merged continents; optional exchange filter) ───
function useDashboardRegionMovers(continent: Continent, exchangeId: string | null) {
  return useQuery({
    queryKey: ['dashboardRegionMovers', continent, exchangeId ?? ''],
    queryFn: async (): Promise<{
      gainers: GlobalMover[]
      losers: GlobalMover[]
      actives: GlobalMover[]
    }> => {
      const p = new URLSearchParams({ count: '300' })
      if (exchangeId) p.set('exchange', exchangeId)
      else p.set('continent', continent)
      const res = await fetch(`/api/quotes/movers?${p}`)
      if (!res.ok) return { gainers: [], losers: [], actives: [] }
      const j = await res.json()
      return {
        gainers: j.gainers ?? [],
        losers: j.losers ?? [],
        actives: j.actives ?? [],
      }
    },
    refetchInterval: 60_000,  // 1 minute for movers
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  })
}

function useMajorDashboardQuotes(continent: Continent, exchangeId: string | null) {
  const symbolList = useMemo(() => {
    if (exchangeId) {
      const ex = getExchangeById(exchangeId)
      const idx = ex ? ex.indices.map((i) => i.symbol) : []
      return [...idx, ...ALWAYS_ON_MACRO_SYMBOLS]
    }
    const majors = CONTINENT_DASHBOARD_INDEX_SYMBOLS[continent] ?? []
    return [...majors, ...ALWAYS_ON_MACRO_SYMBOLS]
  }, [continent, exchangeId])

  return useQuery({
    queryKey: ['dashboardMajorQuotes', symbolList.join('|')],
    queryFn: async (): Promise<IndexQuote[]> => {
      const res = await fetch(
        `/api/quotes/indices?symbols=${encodeURIComponent(symbolList.join(','))}`
      )
      if (!res.ok) return []
      return res.json()
    },
    refetchInterval: 90_000,
    staleTime: 45_000,
    placeholderData: keepPreviousData,
  })
}

interface GlobalMover {
  symbol: string
  name: string
  price: number
  change: number
  change_percent: number
  volume: number
  market_cap: number
  exchange: string
  currency: string
}

// ─── Currency Hook ────────────────────────────────────────────────────────────
function useCurrencyRates() {
  return useQuery({
    queryKey: ['currencyRates'],
    queryFn: async (): Promise<Record<string, number>> => {
      const res = await fetch('/api/currencies')
      if (!res.ok) return {}
      const data = await res.json()
      return data.rates ?? {}
    },
    staleTime: 3_600_000, // 1 hour
    gcTime: 7_200_000,
  })
}

// ─── Market tape: indices + regional gainers / losers / volume (marquee) ─────
function WorldIndicesBar({
  items,
  currency,
  rates,
  continent,
  selectedExchangeId,
  onToggleExchange,
}: {
  items: MarketTapeItem[]
  currency: string
  rates: Record<string, number>
  continent: Continent
  selectedExchangeId: string | null
  onToggleExchange: (exchangeId: string) => void
}) {
  const currencyInfo = DISPLAY_CURRENCIES.find((c) => c.code === currency)
  const currSymbol = currencyInfo?.symbol ?? '$'
  const continentLabel = CONTINENTS.find((c) => c.id === continent)?.label ?? 'Global'

  function convertPrice(price: number, fromCurrency: string): number {
    if (!price || currency === fromCurrency) return price
    const toUSD = fromCurrency === 'USD' ? price : price / (rates[fromCurrency] ?? 1)
    return currency === 'USD' ? toUSD : toUSD * (rates[currency] ?? 1)
  }

  const visible = useMemo(() => {
    if (!selectedExchangeId) return items
    return items.filter((it) => {
      if (it.kind === 'index') return it.q.exchangeId === selectedExchangeId
      return true
    })
  }, [items, selectedExchangeId])

  const rows = visible.length > 0 ? visible : items
  const loop = rows.length > 1 ? [...rows, ...rows] : rows

  const roleLabel = (role: 'gainer' | 'loser' | 'volume') =>
    role === 'volume' ? 'VOL' : role === 'gainer' ? '↑' : '↓'

  return (
    <div className="relative w-full min-h-[3.25rem] bg-chrome/95 border-b border-[rgba(0,122,255,0.12)] overflow-hidden">
      <div className="pointer-events-none absolute left-0 top-0 bottom-0 w-16 z-10 bg-gradient-to-r from-[#0D1117] via-[#0D1117]/90 to-transparent" />
      <div className="pointer-events-none absolute right-0 top-0 bottom-0 w-16 z-10 bg-gradient-to-l from-[#0D1117] via-[#0D1117]/90 to-transparent" />

      <div className="flex items-stretch">
        <div className="shrink-0 flex items-center gap-1.5 px-3 py-2 border-r border-[rgba(0,122,255,0.15)] bg-[#007AFF]/8 z-20">
          <Signal className="w-3 h-3 text-[#007AFF]" />
          <span className="text-[9px] font-black uppercase tracking-[0.12em] text-[#007AFF] font-mono whitespace-nowrap leading-tight">
            {continent === 'global' ? 'WORLD' : continentLabel.toUpperCase()}
            <br />
            <span className="text-[8px] text-fg-muted font-bold tracking-normal">TAPE</span>
          </span>
        </div>

        <div className="flex-1 min-w-0 overflow-hidden flex items-center">
          <div className="flex items-center h-full animate-marquee-slow hover:[animation-play-state:paused] min-w-full">
            <div className="flex items-center gap-px shrink-0">
              {loop.map((it, i) => {
                if (it.kind === 'stock') {
                  const m = it.m
                  const up = m.change_percent >= 0
                  const displayPrice = convertPrice(m.price, m.currency || 'USD')
                  return (
                    <Link prefetch={false}
                      key={`${m.symbol}-${it.role}-${i}`}
                      href={`/research?symbol=${encodeURIComponent(m.symbol)}`}
                      className="shrink-0 flex items-center gap-2 px-3 py-2 border-r border-line-subtle text-left transition-colors hover:bg-emerald-500/5 group"
                    >
                      <TickerLogo symbol={m.symbol} companyName={m.name} size={22} />
                      <div>
                        <div className="flex items-center gap-1.5">
                          <span className="text-[10px] font-bold text-fg-primary font-mono group-hover:text-[#007AFF]">
                            {m.symbol}
                          </span>
                          <span className="text-[9px] text-fg-muted hidden sm:block max-w-[72px] truncate">
                            {m.exchange}
                          </span>
                        </div>
                        <div className="flex items-center gap-1 mt-0.5">
                          <span className="text-[11px] font-mono font-bold text-fg-primary">
                            {displayPrice > 0
                              ? `${currSymbol}${formatNumber(displayPrice, displayPrice > 100 ? 0 : 2)}`
                              : '—'}
                          </span>
                          <span
                            className={`text-[9px] font-mono font-bold flex items-center gap-0.5 ${
                              up ? 'text-emerald-400' : 'text-red-400'
                            }`}
                          >
                            {up ? <TrendingUp className="w-2 h-2" /> : <TrendingDown className="w-2 h-2" />}
                            {up ? '+' : ''}
                            {formatPercent(m.change_percent, 2)}
                          </span>
                        </div>
                      </div>
                    </Link>
                  )
                }

                const q = it.q
                const up = q.change_percent >= 0
                const level = isIndexLevel(q)
                const displayPrice = level ? q.price : convertPrice(q.price, q.currency)
                const active = selectedExchangeId === q.exchangeId
                return (
                  <button
                    key={`${q.symbol}-${i}`}
                    type="button"
                    onClick={() => onToggleExchange(q.exchangeId)}
                    className={`shrink-0 flex items-center gap-2 px-3 py-2 border-r border-line-subtle text-left transition-colors group ${
                      active ? 'bg-[#007AFF]/15 ring-1 ring-inset ring-[#007AFF]/40' : 'hover:bg-[#007AFF]/5'
                    }`}
                  >
                    <div className="w-1.5 h-1.5 rounded-full shrink-0" style={{ background: q.color }} />
                    <div>
                      <div className="flex items-center gap-1.5">
                        <span className="text-[10px] font-bold text-fg-primary font-mono group-hover:text-[#007AFF] transition-colors">
                          {q.shortName}
                        </span>
                        <span className="text-[8px] font-bold text-cyan-500/80 uppercase hidden sm:inline">
                          {level ? 'IDX' : q.is_proxy ? 'ETF' : ''}
                        </span>
                        <span className="text-[9px] text-fg-muted hidden sm:block max-w-[56px] truncate">
                          {q.exchangeName}
                        </span>
                      </div>
                      <div className="flex items-center gap-1 mt-0.5">
                        <span className="text-[11px] font-mono font-bold text-fg-primary">
                          {formatLevelOrPrice(displayPrice, level, currSymbol, displayPrice > 100 ? 0 : 2)}
                        </span>
                        <span
                          className={`text-[9px] font-mono font-bold flex items-center gap-0.5 ${
                            up ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {up ? <TrendingUp className="w-2 h-2" /> : <TrendingDown className="w-2 h-2" />}
                          {up ? '+' : ''}
                          {formatPercent(q.change_percent, 2)}
                        </span>
                      </div>
                    </div>
                  </button>
                )
              })}
            </div>
          </div>
        </div>
      </div>
      <p className="sr-only">
        Indices filter the venue; stock chips open research. Marquee pauses on hover.
      </p>
    </div>
  )
}

// ─── Continent Tab Bar ────────────────────────────────────────────────────────
function ContinentTabBar({
  active,
  onChange,
}: {
  active: Continent
  onChange: (c: Continent) => void
}) {
  // Rendered twice (desktop / phone rows); each copy gets its own TabGroup so
  // the indicators never try to glide between the two.
  const tabs = () =>
    CONTINENTS.map((c) => (
      <button
        key={c.id}
        type="button"
        onClick={() => onChange(c.id)}
        aria-pressed={active === c.id}
        className={`relative shrink-0 flex items-center gap-1.5 px-3 py-1.5 rounded-md text-[11px] font-semibold transition-colors ${
          active === c.id ? 'text-[#fff]' : 'text-fg-muted hover:text-fg-primary hover:bg-surface-hover'
        }`}
      >
        {active === c.id && <TabIndicator className="rounded-md bg-[#007AFF] shadow-lg shadow-[rgba(0,122,255,0.25)]" />}
        <span className="relative">{c.emoji}</span>
        <span className="relative">{c.label}</span>
      </button>
    ))

  return (
    <div className="border-b border-line-subtle">
      <TabGroup>
        <div className="hidden md:flex flex-wrap items-center justify-center gap-1.5 py-2.5 px-4">{tabs()}</div>
      </TabGroup>
      <TabGroup>
        <div className="flex md:hidden items-center gap-1 overflow-x-auto scrollbar-none px-4 py-2 justify-center">{tabs()}</div>
      </TabGroup>
    </div>
  )
}

// ─── Currency Selector ────────────────────────────────────────────────────────
function CurrencySelector({
  value,
  onChange,
}: {
  value: string
  onChange: (c: string) => void
}) {
  const [open, setOpen] = useState(false)
  const curr = DISPLAY_CURRENCIES.find((c) => c.code === value) ?? DISPLAY_CURRENCIES[0]

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1.5 px-2.5 py-1.5 rounded border border-line-subtle bg-surface-raised hover:border-[rgba(0,122,255,0.4)] transition-colors text-[11px] text-fg-primary font-medium"
      >
        <DollarSign className="w-3 h-3 text-[#007AFF]" />
        <span>{curr.flag} {curr.code}</span>
      </button>
      <AnimatePresence>
        {open && (
          <motion.div
            initial={{ opacity: 0, y: -4, scale: 0.95 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: -4, scale: 0.95 }}
            className="absolute right-0 top-full mt-1 z-50 w-44 rounded-xl border border-line-subtle bg-surface-raised shadow-2xl overflow-hidden"
          >
            <div className="max-h-64 overflow-y-auto py-1">
              {DISPLAY_CURRENCIES.map((c) => (
                <button
                  key={c.code}
                  type="button"
                  onClick={() => { onChange(c.code); setOpen(false) }}
                  className={`w-full flex items-center gap-2 px-3 py-2 text-[11px] transition-colors ${
                    c.code === value
                      ? 'text-[#007AFF] bg-[#007AFF]/10'
                      : 'text-fg-primary hover:bg-surface-hover'
                  }`}
                >
                  <span>{c.flag}</span>
                  <span className="font-bold font-mono">{c.code}</span>
                  <span className="text-fg-muted truncate">{c.name}</span>
                </button>
              ))}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

function sessionLabelForExchange(ex: Exchange, now: Date): { open: boolean; line: string } {
  try {
    const tz = ex.timezone
    const tStr = now.toLocaleTimeString('en-GB', {
      timeZone: tz,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
    const wd = now.toLocaleDateString('en-US', { timeZone: tz, weekday: 'short' })
    const weekend = wd === 'Sat' || wd === 'Sun'
    if (weekend) {
      return { open: false, line: `${ex.shortName} · ${tStr} · weekend` }
    }
    const [oh, om] = ex.openTime.split(':').map(Number)
    const [ch, cm] = ex.closeTime.split(':').map(Number)
    const [h, m] = tStr.split(':').map(Number)
    const mins = h * 60 + m
    const o = oh * 60 + om
    const c = ch * 60 + cm
    const open = mins >= o && mins < c
    return {
      open,
      line: `${ex.shortName} · local ${tStr} · session ${ex.openTime}–${ex.closeTime}`,
    }
  } catch {
    return { open: false, line: ex.shortName }
  }
}

function ExchangeSessionsPopover({ continent }: { continent: Continent }) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const list = useMemo(() => {
    if (continent === 'global') return getExchangesByContinent('americas').slice(0, 6)
    return getExchangesByContinent(continent)
  }, [continent])
  // Client-only clock: SSR time/zone differs from the browser's (hydration #418).
  const now = useClientNow(60_000)
  const openCount = useMemo(
    () => (now ? list.filter((ex) => sessionLabelForExchange(ex, now).open).length : null),
    [list, now]
  )

  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [open])

  return (
    <div className="relative" ref={rootRef}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-2 px-3 py-1.5 rounded-xl border border-line-default bg-surface-raised text-[10px] font-mono text-fg-primary hover:border-cyan-500/40 transition-colors"
      >
        <Clock className="w-3.5 h-3.5 text-cyan-500 dark:text-cyan-400" />
        <span className="hidden sm:inline font-bold tracking-wide">Sessions</span>
        <span
          className={`px-1.5 py-0.5 rounded-md text-[9px] font-black ${
            (openCount ?? 0) > 0 ? 'bg-emerald-500/20 text-emerald-700 dark:text-emerald-300' : 'bg-line-default text-fg-muted'
          }`}
        >
          {openCount ?? '–'}/{list.length} OPEN
        </span>
      </button>
      {open && (
      <div className="absolute right-0 top-full mt-2 w-[min(100vw-2rem,22rem)] max-h-[min(70vh,420px)] overflow-y-auto rounded-2xl border border-line-default bg-surface-overlay backdrop-blur-xl px-3 py-3 text-[10px] shadow-theme-lg z-[60]">
        <div className="text-[9px] font-black uppercase tracking-[0.2em] text-cyan-600 dark:text-cyan-400 mb-2 px-1">
          Exchange local time
        </div>
        <div className="space-y-1.5">
          {list.map((ex) => {
            const s = sessionLabelForExchange(ex, now ?? new Date())
            return (
              <div
                key={ex.id}
                className="flex items-start justify-between gap-2 rounded-lg border border-line-subtle bg-surface-raised px-2.5 py-2"
              >
                <div className="min-w-0">
                  <div className="font-bold text-fg-primary text-[11px]">{ex.shortName}</div>
                  <div className="text-fg-muted truncate">{ex.country}</div>
                  <div className="text-fg-muted mt-0.5 leading-snug">{s.line}</div>
                </div>
                <div
                  className={`shrink-0 px-2 py-1 rounded-md text-[9px] font-black uppercase ${
                    s.open
                      ? 'bg-emerald-100 text-emerald-700 border border-emerald-300 dark:bg-emerald-500/15 dark:text-emerald-300 dark:border-emerald-500/25'
                      : 'bg-surface-raised text-fg-muted border border-line-subtle'
                  }`}
                >
                  {s.open ? 'Open' : 'Shut'}
                </div>
              </div>
            )
          })}
        </div>
      </div>
      )}
    </div>
  )
}

// ─── Alerts widget (big moves today; model signals only when a model is promoted) ─────────────────────────────────────────────────
function PredictionAlertsWidget({ contextSymbols }: { contextSymbols?: Set<string> }) {
  const alertDirectionUp = (d: string | undefined) =>
    String(d ?? '')
      .trim()
      .toLowerCase() === 'up'

  const { data: alerts = [], isLoading } = useQuery({
    queryKey: ['predictionAlerts'],
    queryFn: () => fetchPredictionAlerts(0.65, 2.0),
    refetchInterval: 90_000,
    staleTime: 45_000,
    placeholderData: keepPreviousData,
  })

  const severityColor = (s: string) =>
    s === 'high' ? 'text-red-400 bg-red-500/10 border-red-500/20' :
    s === 'medium' ? 'text-yellow-400 bg-yellow-500/10 border-yellow-500/20' :
    'text-fg-muted bg-line-default border-line-subtle'

  return (
    <div className="hud-panel h-full flex flex-col">
      <div className="p-4 border-b border-line-subtle flex items-center justify-between shrink-0">
        <div className="flex items-center gap-2">
          <Target className="w-4 h-4 text-violet-400" />
          <h3 className="font-bold text-fg-primary text-sm">{alertsHeading(alerts)}</h3>
          <span className="px-1.5 py-0.5 text-[9px] bg-violet-500/20 text-violet-400 rounded font-bold">
            LIVE
          </span>
        </div>
        <Link
          href="/research"
          className="text-[10px] text-violet-400 hover:text-fg-primary font-medium transition-colors"
        >
          Research →
        </Link>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-line-subtle">
        {isLoading ? (
          <div className="p-4 space-y-3">
            {[1, 2, 3].map((i) => (
              <div key={i} className="h-10 rounded bg-surface-hover animate-pulse" />
            ))}
          </div>
        ) : (() => {
            const scoped =
              contextSymbols?.size && contextSymbols.size > 0
                ? alerts.filter((a) => contextSymbols.has(a.symbol))
                : alerts
            const display =
              contextSymbols?.size && contextSymbols.size > 0 && scoped.length === 0 ? alerts : scoped
            if (display.length === 0) {
              return (
                <div className="flex flex-col items-center justify-center h-full py-8 text-center px-4">
                  <Target className="w-8 h-8 text-fg-muted mb-2" />
                  <p className="text-fg-muted text-xs">{alertsEmptyText(alerts)}</p>
                </div>
              )
            }
            return display.slice(0, 6).map((alert, idx) => (
            <Link prefetch={false}
              key={`${alert.symbol}-${idx}`}
              href={`/research?symbol=${alert.symbol}`}
              className="flex items-start gap-2.5 p-3 hover:bg-surface-hover transition-colors group"
            >
              <TickerLogo
                symbol={alert.symbol}
                companyName={alert.name}
                size={24}
                className="mt-0.5 shrink-0"
              />
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="font-bold text-fg-primary text-xs group-hover:text-violet-400 transition-colors font-mono">
                    {alert.symbol}
                  </span>
                  <span
                    className={`px-1 py-0.5 text-[8px] font-bold rounded border ${severityColor(
                      alert.severity
                    )}`}
                  >
                    {alertBadgeLabel(alert).toUpperCase()}
                  </span>
                  <span
                    className={`text-[9px] font-bold ${
                      alertDirectionUp(alert.direction) ? 'text-emerald-400' : 'text-red-400'
                    }`}
                  >
                    {alertDirectionUp(alert.direction) ? '▲' : '▼'}{' '}
                    {isSessionMove(alert)
                      ? moveText(alert).replace(/^[+-]/, '')
                      : formatPercent(alert.expected_return, 1)}
                  </span>
                </div>
                <p className="text-[10px] text-fg-muted line-clamp-1 mt-0.5">
                  {isSessionMove(alert) ? `${alert.symbol} ${alertSummary(alert)}` : alert.message}
                </p>
              </div>
              {!isSessionMove(alert) && typeof alert.confidence === 'number' && (
                <div className="text-right shrink-0">
                  <div className="text-xs font-bold font-mono text-violet-400">
                    {Math.round(alert.confidence * 100)}%
                  </div>
                  <div className="text-[9px] text-fg-muted">conf</div>
                </div>
              )}
            </Link>
          ))
          })()}
      </div>
    </div>
  )
}

// ─── Watchlist Snapshot ───────────────────────────────────────────────────────
function WatchlistSnapshot({ toolbarClassName }: { toolbarClassName?: string }) {
  const { isAuthenticated } = useAuth()

  const { data: watchlist = [], isLoading: wlLoading } = useQuery({
    queryKey: ['watchlist'],
    queryFn: () => getWatchlist(),
    enabled: isAuthenticated,
    staleTime: 60_000,
    refetchInterval: 120_000,
  })

  // Live quotes for every watchlist symbol — use Finnhub for real-time accuracy
  const symbols = watchlist.map((w) => w.symbol)
  const { data: quotes = [], isLoading: quotesLoading } = useQuery({
    queryKey: ['watchlistQuotes', symbols.join('|')],
    queryFn: async (): Promise<QuoteData[]> => {
      if (symbols.length === 0) return []
      const BATCH = 4
      const merged: QuoteData[] = []
      for (let i = 0; i < symbols.length; i += BATCH) {
        const chunk = symbols.slice(i, i + BATCH)
        // Try Finnhub first (real-time), fall back to generic quote
        const settled = await Promise.allSettled(
          chunk.map(async (s) => {
            try {
              return await fetchFinnhubQuote(s, 'high')
            } catch {
              return await fetchQuote(s, 'normal')
            }
          })
        )
        for (const r of settled) {
          if (r.status === 'fulfilled') merged.push(r.value)
        }
        // Small delay between batches to avoid rate limiting
        if (i + BATCH < symbols.length) await new Promise((r) => setTimeout(r, 200))
      }
      return merged
    },
    enabled: symbols.length > 0,
    refetchInterval: 30_000,  // 30s instead of 2min
    staleTime: 15_000,
  })

  const quoteMap = Object.fromEntries(quotes.map((q) => [q.symbol, q]))
  const isLoading = wlLoading || quotesLoading

  return (
    <div className="flex h-full min-h-0 flex-col hud-panel">
      <div
        className={
          toolbarClassName ??
          'flex h-12 shrink-0 items-center justify-between gap-2 border-b border-line-subtle px-4'
        }
      >
        <div className="flex min-w-0 items-center gap-2">
          <Eye className="h-4 w-4 shrink-0 text-cyan-500 dark:text-cyan-400" />
          <h3 className="truncate text-sm font-bold text-fg-primary">
            Watchlist
            {watchlist.length > 0 && (
              <span className="ml-1.5 text-[10px] font-mono font-normal text-fg-muted">
                ({watchlist.length})
              </span>
            )}
          </h3>
        </div>
        <Link
          href="/watchlist"
          className="shrink-0 text-[10px] font-medium text-cyan-600 dark:text-cyan-400 transition-colors hover:text-fg-primary"
        >
          View All →
        </Link>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        {!isAuthenticated ? (
          <div className="flex flex-col items-center justify-center h-full py-6 text-center px-4">
            <Eye className="w-7 h-7 text-fg-muted mb-2" />
            <p className="text-fg-muted text-xs">Sign in to see your watchlist</p>
            <Link
              href="/auth"
              className="mt-3 px-3 py-1.5 text-xs bg-cyan-50 text-cyan-700 border border-cyan-300 rounded hover:bg-cyan-100 dark:bg-cyan-500/20 dark:text-cyan-400 dark:border-cyan-500/30 dark:hover:bg-cyan-500/30 transition-colors"
            >
              Sign In
            </Link>
          </div>
        ) : isLoading ? (
          <div className="p-3 space-y-2">
            {[1, 2, 3].map((i) => (
              <div key={i} className="h-9 rounded bg-surface-hover animate-pulse" />
            ))}
          </div>
        ) : watchlist.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-full py-6 text-center px-4">
            <Eye className="w-7 h-7 text-fg-muted mb-2" />
            <p className="text-fg-muted text-xs">No symbols in watchlist</p>
            <Link
              href="/research"
              className="mt-3 px-3 py-1.5 text-xs bg-cyan-50 text-cyan-700 border border-cyan-300 rounded hover:bg-cyan-100 dark:bg-cyan-500/20 dark:text-cyan-400 dark:border-cyan-500/30 dark:hover:bg-cyan-500/30 transition-colors"
            >
              Add symbols
            </Link>
          </div>
        ) : (
          <div className="divide-y divide-line-subtle">
            {watchlist.map((item) => {
              const q = quoteMap[item.symbol]
              const up = q ? q.change_percent >= 0 : null
              return (
                <Link prefetch={false}
                  key={item.symbol}
                  href={`/research?symbol=${item.symbol}`}
                  className="flex items-center justify-between p-3 hover:bg-cyan-500/5 transition-colors group"
                >
                  <div className="flex items-center gap-2.5">
                    <TickerLogo symbol={item.symbol} companyName={item.name} size={28} />
                    <div>
                      <div className="font-bold text-fg-primary text-xs font-mono group-hover:text-cyan-400 transition-colors">
                        {item.symbol}
                      </div>
                      {item.name && (
                        <div className="text-[10px] text-fg-muted truncate max-w-[min(11rem,42vw)] sm:max-w-[13rem]">
                          {item.name}
                        </div>
                      )}
                    </div>
                  </div>
                  <div className="text-right">
                    {q ? (
                      <>
                        <div className="text-xs font-mono text-fg-primary font-bold">
                          {q.price > 0 ? `$${formatNumber(q.price, 2)}` : '—'}
                        </div>
                        <div
                          className={`text-[10px] font-mono font-bold flex items-center justify-end gap-0.5 ${
                            up ? 'text-emerald-400' : 'text-red-400'
                          }`}
                        >
                          {up ? '+' : ''}{formatPercent(q.change_percent, 2)}
                          {up ? (
                            <TrendingUp className="w-2.5 h-2.5" />
                          ) : (
                            <TrendingDown className="w-2.5 h-2.5" />
                          )}
                        </div>
                      </>
                    ) : (
                      <div className="text-[10px] text-fg-muted">—</div>
                    )}
                  </div>
                </Link>
              )
            })}
          </div>
        )}
      </div>
    </div>
  )
}

function mapExchangeHeatmapToSectors(raw: ExchangeSector[]): SectorPerformance[] {
  return raw.map((sec) => ({
    sector: sec.sector,
    change_percent: sec.change_percent,
    stocks: sec.stocks.map(
      (st): StockPerformance => ({
        symbol: st.symbol,
        name: st.name,
        price: st.price,
        change: st.change,
        change_percent: st.change_percent,
        volume: st.volume,
        market_cap: st.market_cap > 0 ? st.market_cap : undefined,
        sector: sec.sector,
      })
    ),
  }))
}

// ─── Sector Heatmap Widget ────────────────────────────────────────────────────
function SectorHeatmap({
  sectors,
  loading,
  emptyLabel = 'No sector performance data yet.',
}: {
  sectors: SectorPerformance[]
  loading: boolean
  emptyLabel?: string
}) {
  if (loading) return null

  if (sectors.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center gap-2 px-2 py-8 text-center">
        <BarChart3 className="mx-auto h-8 w-8 text-fg-muted" />
        <p className="text-[11px] leading-snug text-fg-muted">{emptyLabel}</p>
      </div>
    )
  }

  const sorted = [...sectors].sort(
    (a, b) => (b.change_percent || 0) - (a.change_percent || 0)
  )
  const max = Math.max(...sorted.map((s) => Math.abs(s.change_percent || 0)), 1)
  const compact = sorted.length > 10

  return (
    <div className="grid grid-cols-2 gap-1.5">
      {sorted.map((s, i) => {
        const pct = s.change_percent || 0
        const up = pct >= 0
        const intensity = Math.min(Math.abs(pct) / max, 1)
        return (
          <div
            key={s.sector || i}
            className={`relative flex flex-col justify-center overflow-hidden rounded px-2.5 ${
              compact ? 'h-10' : 'h-12'
            }`}
            style={{
              background: up
                ? `rgba(34,197,94,${0.06 + intensity * 0.18})`
                : `rgba(239,68,68,${0.06 + intensity * 0.18})`,
              border: `1px solid ${up ? 'rgba(34,197,94,0.2)' : 'rgba(239,68,68,0.2)'}`,
            }}
          >
            <div className="text-[9px] text-fg-muted truncate">{s.sector}</div>
            <div
              className={`text-xs font-bold font-mono ${up ? 'text-emerald-400' : 'text-red-400'}`}
            >
              {up ? '+' : ''}{formatPercent(pct, 2)}
            </div>
          </div>
        )
      })}
    </div>
  )
}

// ─── Continent Exchange Indices Grid (click = drill into that venue) ─────────
function ContinentIndicesGrid({
  continent,
  currency,
  rates,
  selectedExchangeId,
  onSelectExchange,
}: {
  continent: Continent
  currency: string
  rates: Record<string, number>
  selectedExchangeId: string | null
  onSelectExchange: (id: string | null) => void
}) {
  const { data: indices = [], isLoading } = useWorldIndices(continent)

  const currencyInfo = DISPLAY_CURRENCIES.find((c) => c.code === currency)
  const currSymbol = currencyInfo?.symbol ?? '$'

  function convertPrice(price: number, fromCurrency: string): number {
    if (!price || currency === fromCurrency) return price
    const toUSD = fromCurrency === 'USD' ? price : price / (rates[fromCurrency] ?? 1)
    return currency === 'USD' ? toUSD : toUSD * (rates[currency] ?? 1)
  }

  if (isLoading) {
    return (
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2">
        {Array.from({ length: 8 }).map((_, i) => (
          <div key={i} className="h-16 rounded-lg bg-surface-hover animate-pulse" />
        ))}
      </div>
    )
  }

  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-2">
      {indices.filter((q) => q.price > 0).map((q) => {
        const up = q.change_percent >= 0
        const level = isIndexLevel(q)
        const displayPrice = level ? q.price : convertPrice(q.price, q.currency)
        const active = selectedExchangeId === q.exchangeId
        return (
          <div key={q.symbol} className="relative">
            <button
              type="button"
              onClick={() => onSelectExchange(active ? null : q.exchangeId)}
              className={`w-full text-left group hud-panel p-3 transition-all rounded-xl border ${
                active
                  ? 'border-[#007AFF]/50 bg-[#007AFF]/10 ring-1 ring-[#007AFF]/30'
                  : 'border-transparent hover:border-[rgba(0,122,255,0.3)]'
              }`}
            >
              <div className="flex items-center justify-between mb-1">
                <div className="flex items-center gap-1.5">
                  <div className="w-2 h-2 rounded-full shrink-0" style={{ background: q.color }} />
                  <span className="text-[10px] font-bold text-fg-muted group-hover:text-fg-primary transition-colors">
                    {q.exchangeName}
                  </span>
                </div>
                <span
                  className={`text-[9px] font-mono font-bold px-1 py-0.5 rounded ${
                    up ? 'text-emerald-400 bg-emerald-500/10' : 'text-red-400 bg-red-500/10'
                  }`}
                >
                  {up ? '+' : ''}
                  {formatPercent(q.change_percent, 2)}
                </span>
              </div>
              <div className="text-sm font-bold font-mono text-fg-primary group-hover:text-[#007AFF] transition-colors">
                {formatLevelOrPrice(displayPrice, level, currSymbol, displayPrice > 1000 ? 0 : 2)}
              </div>
              <div className="text-[10px] text-fg-muted truncate mt-0.5">{q.shortName}</div>
            </button>
            <Link prefetch={false}
              href={`/research?symbol=${encodeURIComponent(q.symbol)}`}
              className="absolute top-2 right-2 p-1 rounded-md text-[9px] text-fg-muted hover:text-[#007AFF] hover:bg-surface-raised/80"
              title="Open in Research"
              onClick={(e) => e.stopPropagation()}
            >
              ↗
            </Link>
          </div>
        )
      })}
    </div>
  )
}

// ─── Major indices + macro strip (continent or selected exchange + always-on macros)
function MajorIndicesMacroGrid({
  continent,
  exchangeId,
  currency,
  rates,
}: {
  continent: Continent
  exchangeId: string | null
  currency: string
  rates: Record<string, number>
}) {
  const { data: quotes = [], isLoading } = useMajorDashboardQuotes(continent, exchangeId)
  const currencyInfo = DISPLAY_CURRENCIES.find((c) => c.code === currency)
  const currSymbol = currencyInfo?.symbol ?? '$'

  function convertPrice(price: number, fromCurrency: string): number {
    if (!price || currency === fromCurrency) return price
    const toUSD = fromCurrency === 'USD' ? price : price / (rates[fromCurrency] ?? 1)
    return currency === 'USD' ? toUSD : toUSD * (rates[currency] ?? 1)
  }

  const title =
    exchangeId && getExchangeById(exchangeId)
      ? `${getExchangeById(exchangeId)!.shortName} + macro`
      : continent === 'global'
        ? 'Key benchmarks & macro'
        : `${CONTINENTS.find((c) => c.id === continent)?.label ?? ''} benchmarks & macro`

  if (isLoading) {
    return (
      <div className="mb-4 grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-3 sm:gap-4">
        {Array.from({ length: 10 }).map((_, i) => (
          <div key={i} className="h-24 rounded-xl bg-surface-hover animate-pulse" />
        ))}
      </div>
    )
  }

  return (
    <div className="mb-6">
      <div className="flex items-center gap-2 mb-3 px-1">
        <BarChart3 className="w-4 h-4 text-amber-400" />
        <h3 className="text-sm font-bold text-fg-primary">1-Day performance</h3>
        <span className="text-[10px] text-fg-muted font-mono truncate">{title}</span>
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-3 sm:gap-4">
        {quotes
          .filter((q) => {
            const macro = (ALWAYS_ON_MACRO_SYMBOLS as readonly string[]).includes(q.symbol)
            return macro || q.price > 0
          })
          .map((q) => {
            const up = q.change_percent >= 0
            const level = isIndexLevel(q)
            const displayPrice = level ? q.price : convertPrice(q.price, q.currency)
            const isMacro = q.exchangeId === 'macro'
            return (
              <Link prefetch={false}
                key={q.symbol}
                href={`/research?symbol=${encodeURIComponent(displaySymbol(q))}`}
                title={q.name}
                className={`group hud-panel p-3 sm:p-4 rounded-xl border transition-all hover:border-[rgba(0,122,255,0.35)] ${
                  isMacro ? 'border-amber-500/20 bg-amber-500/[0.04]' : 'border-line-subtle/50'
                }`}
              >
                <div className="flex items-center justify-between gap-2 mb-1">
                  <span className="text-[10px] font-bold text-fg-muted font-mono group-hover:text-fg-primary">
                    {q.shortName}
                  </span>
                  <span
                    className={`text-[9px] font-mono font-bold px-1.5 py-0.5 rounded ${
                      up ? 'text-emerald-400 bg-emerald-500/10' : 'text-red-400 bg-red-500/10'
                    }`}
                  >
                    {up ? '+' : ''}
                    {formatPercent(q.change_percent, 2)}
                  </span>
                </div>
                <div className="text-lg sm:text-xl font-bold font-mono text-fg-primary group-hover:text-[#007AFF] transition-colors">
                  <LivePrice
                    value={displayPrice}
                    format={(v) => formatLevelOrPrice(v, level, currSymbol, v > 10_000 ? 0 : 2)}
                  />
                </div>
                <div className="text-[10px] text-fg-muted truncate mt-0.5">
                  {q.is_proxy ? q.name : q.exchangeName}
                </div>
              </Link>
            )
          })}
      </div>
    </div>
  )
}

// ─── Continent / exchange Movers Panel ───────────────────────────────────────
function ContinentMoversPanel({
  continent,
  exchangeId,
}: {
  continent: Continent
  exchangeId: string | null
}) {
  const { data, isLoading } = useDashboardRegionMovers(continent, exchangeId)
  const rawGainers = data?.gainers ?? []
  const rawLosers = data?.losers ?? []
  const actives = data?.actives ?? []

  const gainers = useMemo(() => {
    if (rawGainers.length > 0) return rawGainers
    return actives
      .filter((m) => m.change_percent > 0)
      .sort((a, b) => b.change_percent - a.change_percent)
  }, [rawGainers, actives]).slice(0, 15)

  const losers = useMemo(() => {
    if (rawLosers.length > 0) return rawLosers
    return actives
      .filter((m) => m.change_percent < 0)
      .sort((a, b) => a.change_percent - b.change_percent)
  }, [rawLosers, actives]).slice(0, 15)

  const scopeLabel = exchangeId
    ? getExchangeById(exchangeId)?.shortName ?? exchangeId
    : continent === 'global'
      ? 'US'
      : continent

  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
      {/* Gainers */}
      <div className="hud-panel flex flex-col">
        <div className="px-4 py-3 border-b border-line-subtle flex items-center gap-2 shrink-0">
          <TrendingUp className="w-4 h-4 text-emerald-400" />
          <h3 className="font-bold text-fg-primary text-sm">Top Gainers</h3>
          <span className="text-[9px] px-1.5 py-0.5 bg-emerald-500/10 text-emerald-400 rounded font-bold uppercase">
            {scopeLabel}
          </span>
        </div>
        <div className="flex-1 overflow-y-auto divide-y divide-line-subtle">
          {isLoading ? (
            <SkeletonMoversSection count={6} />
          ) : gainers.length === 0 ? (
            <div className="flex items-center justify-center h-20 text-fg-muted text-xs">No data</div>
          ) : (
            gainers.map((s, i) => (
              <Link prefetch={false}
                key={s.symbol}
                href={`/research?symbol=${s.symbol}`}
                className="flex items-center justify-between px-4 py-2.5 hover:bg-emerald-500/5 transition-all group"
              >
                <div className="flex items-center gap-2">
                  <span className="w-4 text-[10px] text-fg-muted font-mono text-right">{i + 1}</span>
                  <TickerLogo symbol={s.symbol} companyName={s.name} size={24} />
                  <div>
                    <span className="font-bold text-fg-primary group-hover:text-emerald-400 transition-colors text-xs font-mono">{s.symbol}</span>
                    <div className="text-[10px] text-fg-muted truncate max-w-[110px]">{s.name}</div>
                  </div>
                </div>
                <div className="text-right">
                  <div className="font-mono text-xs text-fg-primary">{s.price > 0 ? `$${formatNumber(s.price, 2)}` : '—'}</div>
                  <div className="font-mono text-[10px] text-emerald-400 font-bold">+{formatPercent(s.change_percent, 2)}</div>
                </div>
              </Link>
            ))
          )}
        </div>
      </div>

      {/* Losers */}
      <div className="hud-panel flex flex-col">
        <div className="px-4 py-3 border-b border-line-subtle flex items-center gap-2 shrink-0">
          <TrendingDown className="w-4 h-4 text-red-400" />
          <h3 className="font-bold text-fg-primary text-sm">Top Losers</h3>
          <span className="text-[9px] px-1.5 py-0.5 bg-red-500/10 text-red-400 rounded font-bold uppercase">
            {scopeLabel}
          </span>
        </div>
        <div className="flex-1 overflow-y-auto divide-y divide-line-subtle">
          {isLoading ? (
            <SkeletonMoversSection count={6} />
          ) : losers.length === 0 ? (
            <div className="flex items-center justify-center h-20 text-fg-muted text-xs">No data</div>
          ) : (
            losers.map((s, i) => (
              <Link prefetch={false}
                key={s.symbol}
                href={`/research?symbol=${s.symbol}`}
                className="flex items-center justify-between px-4 py-2.5 hover:bg-red-500/5 transition-all group"
              >
                <div className="flex items-center gap-2">
                  <span className="w-4 text-[10px] text-fg-muted font-mono text-right">{i + 1}</span>
                  <TickerLogo symbol={s.symbol} companyName={s.name} size={24} />
                  <div>
                    <span className="font-bold text-fg-primary group-hover:text-red-400 transition-colors text-xs font-mono">{s.symbol}</span>
                    <div className="text-[10px] text-fg-muted truncate max-w-[110px]">{s.name}</div>
                  </div>
                </div>
                <div className="text-right">
                  <div className="font-mono text-xs text-fg-primary">{s.price > 0 ? `$${formatNumber(s.price, 2)}` : '—'}</div>
                  <div className="font-mono text-[10px] text-red-400 font-bold">{formatPercent(s.change_percent, 2)}</div>
                </div>
              </Link>
            ))
          )}
        </div>
      </div>
    </div>
  )
}

// ─── Desktop Dashboard ────────────────────────────────────────────────────────
function DesktopHome() {
  const { user, isAuthenticated } = useAuth()
  const clientNow = useClientNow(60_000)
  const [activeContinent, setActiveContinent] = useState<Continent>('global')
  const [displayCurrency, setDisplayCurrency] = useState('USD')
  const [selectedExchangeId, setSelectedExchangeId] = useState<string | null>(null)

  useEffect(() => {
    setSelectedExchangeId(null)
  }, [activeContinent])

  const toggleExchange = useCallback((id: string) => {
    setSelectedExchangeId((prev) => (prev === id ? null : id))
  }, [])

  const {
    data: regionMovers,
    isLoading: regionMoversLoading,
    refetch: refetchRegionMovers,
  } = useDashboardRegionMovers(activeContinent, selectedExchangeId)

  // Shared app-wide sector query (one poll interval for every observer).
  const { data: sectors = [], isLoading: sectorsLoading } = useSectorPerformance()

  const {
    data: exchangeHeatmapData,
    isLoading: exchangeHeatmapLoading,
  } = useExchangeHeatmap(activeContinent, selectedExchangeId)

  const continentalSectorHeatmap = useMemo(
    () => mapExchangeHeatmapToSectors(exchangeHeatmapData?.sectors ?? []),
    [exchangeHeatmapData]
  )

  // Unified model-classified feed: same cache entry as MarketNewsGrid / mobile home (limit 50, latest).
  const {
    items: newsFeedItems,
    isLoading: newsPending,
    isError: newsError,
    isFetching: newsFetching,
    refetch: refetchNews,
  } = useNewsFeed({ limit: 50 })
  const liveNews = useMemo(() => newsFeedItems.slice(0, 20).map(feedItemToNewsArticle), [newsFeedItems])
  const { data: continentNewsData, isLoading: continentNewsLoading } = useQuery<ContinentNewsData>({
    queryKey: ['monitor-continent-news'],
    queryFn: fetchContinentNews,
    refetchInterval: 120_000,
    staleTime: 60_000,
    enabled: activeContinent !== 'global',
  })

  const { data: worldIndices = [], isLoading: indicesLoading } = useWorldIndices(activeContinent)
  const { data: currencyRates = {} } = useCurrencyRates()

  /** Global + no venue: same backend movers query (and cache key) as mobile home and /markets. */
  const useSharedUsMovers = activeContinent === 'global' && !selectedExchangeId
  const { data: usMovers, isLoading: usMoversLoading } = useMarketMovers({ enabled: useSharedUsMovers })
  const moverSource = useSharedUsMovers ? usMovers : regionMovers
  const moverCardsLoading = useSharedUsMovers ? usMoversLoading : regionMoversLoading
  const topGainers = normalizeMoverRows(moverSource?.gainers).slice(0, 10)
  const topLosers = normalizeMoverRows(moverSource?.losers).slice(0, 10)
  const alertContextSymbols = useMemo(() => {
    const s = new Set<string>()
    if (selectedExchangeId) {
      for (const m of [...(regionMovers?.gainers ?? []), ...(regionMovers?.losers ?? [])]) {
        if (m.symbol) s.add(m.symbol)
      }
      return s
    }
    if (activeContinent === 'global' && sectors.length > 0) {
      for (const sec of sectors) {
        for (const st of sec.stocks) {
          if (st.symbol) s.add(st.symbol)
        }
      }
      return s
    }
    for (const m of [...(regionMovers?.gainers ?? []), ...(regionMovers?.losers ?? [])]) {
      if (m.symbol) s.add(m.symbol)
    }
    return s
  }, [regionMovers, sectors, selectedExchangeId, activeContinent])
  /** Full-universe breadth from the sector heatmap — same data, classifier and ±0.1% flat band as /markets. */
  const sectorBreadth = useMemo(() => computeBreadth(sectors), [sectors])
  const sectorAdvancers = sectorBreadth.gainers
  const sectorDecliners = sectorBreadth.losers
  const sectorFlat = sectorBreadth.flat
  const sectorTotal = sectorBreadth.total
  /** US heatmap sectors are global-only; avoid mixing US breadth with regional mover tabs */
  const useSectorBreadth = activeContinent === 'global' && sectorTotal > 0

  /** Regional tabs: Yahoo often fills actives while gainers/losers stay empty — count from merged quotes. */
  const regionalMoverBreadth = useMemo(() => {
    if (useSectorBreadth) return null
    const seen = new Set<string>()
    const rows: GlobalMover[] = []
    const push = (m: GlobalMover) => {
      if (!m?.symbol || seen.has(m.symbol)) return
      seen.add(m.symbol)
      rows.push(m)
    }
    for (const m of regionMovers?.gainers ?? []) push(m)
    for (const m of regionMovers?.losers ?? []) push(m)
    for (const m of regionMovers?.actives ?? []) push(m)
    let up = 0
    let down = 0
    for (const m of rows) {
      const dir = classifyChange(m.change_percent)
      if (dir === 'up') up++
      else if (dir === 'down') down++
    }
    return { up, down, total: rows.length }
  }, [regionMovers, useSectorBreadth])

  const breadth = useSectorBreadth
    ? sectorAdvancers - sectorDecliners
    : (regionalMoverBreadth ? regionalMoverBreadth.up - regionalMoverBreadth.down : 0)

  const pulseBreadthUp = useSectorBreadth
    ? sectorAdvancers
    : (regionalMoverBreadth?.up ?? regionMovers?.gainers?.length ?? 0)
  const pulseBreadthDown = useSectorBreadth
    ? sectorDecliners
    : (regionalMoverBreadth?.down ?? regionMovers?.losers?.length ?? 0)
  const pulseBreadthTotal = pulseBreadthUp + pulseBreadthDown

  /** All heatmap-quoted names for Market Pulse (same universe as sector tiles) */
  const breadthTone = breadth > 0 ? 'Risk-On' : breadth < 0 ? 'Risk-Off' : 'Balanced'
  const breadthColor = breadth > 0 ? 'text-emerald-400' : breadth < 0 ? 'text-red-400' : 'text-yellow-400'

  const continentInfo = CONTINENTS.find((c) => c.id === activeContinent)
  const regionalDashboardNews = useMemo(
    () => collectRegionalDashboardNews(activeContinent, continentNewsData),
    [activeContinent, continentNewsData]
  )
  const wireDashboardNews = useMemo(
    () =>
      activeContinent === 'global' ? [] : buildWireNewsItems(liveNews, regionalDashboardNews, 28),
    [activeContinent, liveNews, regionalDashboardNews]
  )
  const globalDashboardNews = useMemo(() => mergeGlobalDashboardNews(liveNews, 20), [liveNews])

  /** Align Live News / Gainers / Losers toolbars and equal column height on large screens */
  const dashToolbar =
    'h-12 px-4 border-b border-line-subtle flex items-center justify-between shrink-0 gap-2'
  const topRowTripleHeight =
    'h-full w-full flex flex-col min-h-[min(380px,62vh)] lg:h-[520px] lg:max-h-[min(520px,78vh)]'

  /** Watchlist · Heatmap: same width (6+6) and height on large screens */
  const midRowTripleHeight =
    'flex h-full w-full min-h-[280px] flex-col lg:h-[550px] lg:max-h-[min(550px,82vh)]'

  const tapeItems = useMemo(
    () =>
      buildMarketTape({
        continent: activeContinent,
        indices: worldIndices,
        gainers: regionMovers?.gainers,
        losers: regionMovers?.losers,
        actives: regionMovers?.actives,
      }),
    [activeContinent, worldIndices, regionMovers]
  )

  const dashboardActivityFingerprint = useMemo(() => {
    const m = moversActivityFingerprint(regionMovers)
    const idx = worldIndices.slice(0, 16).reduce((a, q) => a + (Number.isFinite(q.change_percent) ? q.change_percent : 0), 0)
    return Math.round((m + idx) * 1000) / 1000
  }, [regionMovers, worldIndices])

  const newsActivityFingerprint = useMemo(
    () =>
      liveNews.slice(0, 12).reduce((a, n) => a + (n.title?.length ?? 0) + (n.related_tickers?.length ?? 0), 0),
    [liveNews]
  )

  const benchmarkPulse = useMemo(() => {
    return worldIndices.filter((q) => q.price > 0).slice(0, 5)
  }, [worldIndices])

  const benchmarkPulseMaxAbs = useMemo(() => {
    const v = benchmarkPulse.map((q) => Math.abs(q.change_percent ?? 0))
    return Math.max(0.35, ...v, 1)
  }, [benchmarkPulse])

  const regionalHeatRows = useMemo(() => {
    const seen = new Set<string>()
    const out: { symbol: string; name: string; change_percent: number; price: number }[] = []
    const push = (m: GlobalMover) => {
      if (!m?.symbol || seen.has(m.symbol)) return
      seen.add(m.symbol)
      out.push({
        symbol: m.symbol,
        name: m.name,
        change_percent: m.change_percent,
        price: m.price,
      })
    }
    for (const m of regionMovers?.gainers ?? []) push(m)
    for (const m of regionMovers?.losers ?? []) push(m)
    for (const m of regionMovers?.actives ?? []) push(m)
    out.sort((a, b) => Math.abs(b.change_percent) - Math.abs(a.change_percent))
    return out
  }, [regionMovers])

  return (
    <AppLayout>
      <div className="min-h-full flex flex-col">
        {/* Market tape (indices + regional movers) */}
        {indicesLoading && tapeItems.length === 0 ? (
          <IndicesBarSkeleton />
        ) : tapeItems.length > 0 ? (
          <WorldIndicesBar
            items={tapeItems}
            currency={displayCurrency}
            rates={currencyRates}
            continent={activeContinent}
            selectedExchangeId={selectedExchangeId}
            onToggleExchange={toggleExchange}
          />
        ) : null}

        {/* Continent tabs */}
        <ContinentTabBar active={activeContinent} onChange={setActiveContinent} />

        {/* Dashboard header */}
        <div className="px-4 pt-4 pb-2 flex items-center justify-between">
          <div>
            <h1 className="text-[10px] font-semibold uppercase tracking-[0.14em] text-[#007AFF] mb-0.5">{HOME_HEADING}</h1>
            <div className="text-lg font-bold text-fg-primary flex items-center gap-2">
              <Layers className="w-4 h-4 text-[#007AFF]" aria-hidden />
              {isAuthenticated && user ? (
                <>
                  {clientNow ? getTimeBasedGreeting(clientNow) : 'Welcome back'},{' '}
                  <span className="text-[#007AFF] font-semibold text-sm capitalize">
                    {(user as { full_name?: string; username?: string; email?: string }).full_name?.split(' ')[0] ||
                     (user as { full_name?: string; username?: string; email?: string }).username ||
                     user.email?.split('@')[0] ||
                     'there'}
                  </span>
                </>
              ) : (
                <>Dashboard</>
              )}
              {activeContinent !== 'global' && (
                <span className="flex items-center gap-1 px-2 py-0.5 bg-[#007AFF]/10 border border-[rgba(0,122,255,0.2)] rounded text-sm text-[#007AFF]">
                  <MapPin className="w-3 h-3" />
                  {continentInfo?.label}
                </span>
              )}
            </div>
            <p className="text-[11px] text-fg-muted mt-0.5 font-mono">
              {clientNow
                ? clientNow.toLocaleDateString('en-US', { weekday: 'long', month: 'short', day: 'numeric' })
                : '\u00a0'}
              {(activeContinent === 'global' || selectedExchangeId) && (
                <>
                  {' · '}
                  <span className={breadthColor + ' font-bold'}>{breadthTone}</span>
                  {(useSectorBreadth || !regionMoversLoading) && (
                    <>
                      {' · '}
                      <span className="text-emerald-400">{pulseBreadthUp}↑</span>{' '}
                      <span className="text-red-400">{pulseBreadthDown}↓</span>
                      {useSectorBreadth && (
                        <span className="text-fg-muted"> {sectorFlat} flat /{sectorTotal}</span>
                      )}
                    </>
                  )}
                </>
              )}
            </p>
          </div>
          <div className="flex items-center gap-2 sm:gap-3 flex-wrap justify-end">
            <ExchangeSessionsPopover continent={activeContinent} />
            <CurrencySelector value={displayCurrency} onChange={setDisplayCurrency} />
            <div className="flex items-center gap-2" title="Quote activity on refresh">
              <QuoteActivityFlash fingerprint={dashboardActivityFingerprint} />
              <span className="text-[10px] text-fg-muted font-mono hidden sm:inline">Quotes</span>
            </div>
          </div>
        </div>

        {/* Major benchmarks + macro (continent or selected venue) */}
        <div className="px-4">
          <MajorIndicesMacroGrid
            continent={activeContinent}
            exchangeId={selectedExchangeId}
            currency={displayCurrency}
            rates={currencyRates}
          />
        </div>

        {/* Economic calendar — today's macro events */}
        <div className="px-4 mt-3">
          <EconomicCalendarStrip />
        </div>

        {/* Main bento grid */}
        <div className="flex-1 p-4 pt-2">

          {/* ── Non-global: Glass Movers Panel ── */}
          {activeContinent !== 'global' && (
            <div className="mb-4" key={`glass-movers-${activeContinent}-${selectedExchangeId ?? ''}`}>
              <GlassMoversPanel
                gainers={regionMovers?.gainers ?? []}
                losers={regionMovers?.losers ?? []}
                isLoading={regionMoversLoading}
                scopeLabel={
                  selectedExchangeId
                    ? getExchangeById(selectedExchangeId)?.shortName ?? selectedExchangeId
                    : continentInfo?.label ?? activeContinent
                }
              />
            </div>
          )}

          <div className="grid grid-cols-12 gap-3 lg:gap-4 items-stretch auto-rows-min">

            {/* ── Row 1 ── */}

            {/* Live News — responsive height + scroll */}
            <div
              className={`col-span-12 ${
                activeContinent === 'global' ? 'md:col-span-6 lg:col-span-4' : 'lg:col-span-12'
              } flex min-h-0`}
            >
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3 }}
                className={activeContinent === 'global' ? topRowTripleHeight : 'h-full min-h-[min(420px,70vh)] w-full flex flex-col'}
              >
                <DashboardMagicNewsPanel
                  mode={activeContinent === 'global' ? 'global' : 'regional'}
                  continentLabel={continentInfo?.label ?? activeContinent}
                  globalItems={globalDashboardNews}
                  regionalItems={regionalDashboardNews}
                  wireItems={wireDashboardNews}
                  isPending={newsPending}
                  isError={newsError}
                  isFetching={newsFetching}
                  continentNewsLoading={activeContinent !== 'global' && continentNewsLoading}
                  onRefresh={refetchNews}
                  newsActivityFingerprint={newsActivityFingerprint}
                  shellClassName="h-full w-full flex flex-col min-h-0"
                />
              </motion.div>
            </div>

            {/* Top Gainers / Losers — US & global dashboard only (continent view uses panel above) */}
            {activeContinent === 'global' && (
            <div className="col-span-12 sm:col-span-6 lg:col-span-4 flex min-h-0">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.05 }}
                className={topRowTripleHeight}
              >
                <div className="hud-panel h-full flex flex-col overflow-hidden min-h-0">
                  <div className={dashToolbar}>
                    <div className="flex items-center gap-2 min-w-0">
                      <TrendingUp className="w-4 h-4 text-emerald-400 shrink-0" />
                      <h3 className="font-bold text-fg-primary text-sm truncate">Top Gainers</h3>
                      {useSharedUsMovers && <MoversCoverageNote movers={usMovers} className="hidden sm:inline" />}
                      {selectedExchangeId && (
                        <span className="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 font-mono shrink-0 truncate max-w-[72px]">
                          {getExchangeById(selectedExchangeId)?.shortName ?? selectedExchangeId}
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      <span className="text-[10px] text-emerald-400 font-mono font-bold tabular-nums">
                        {topGainers.length > 0 ? `+${formatPercent(topGainers[0]?.change_percent, 1)}` : ''}
                      </span>
                      <button
                        type="button"
                        onClick={() => refetchRegionMovers()}
                        className="p-1.5 rounded text-fg-muted hover:text-fg-primary hover:bg-surface-hover transition-colors"
                        aria-label="Refresh movers"
                      >
                        <RefreshCw className="w-3 h-3" />
                      </button>
                    </div>
                  </div>
                  <div className="flex-1 min-h-0 overflow-y-auto">
                    {moverCardsLoading ? (
                      <SkeletonMoversSection count={8} />
                    ) : topGainers.length > 0 ? (
                      topGainers.map((stock, idx: number) => (
                        <Link prefetch={false}
                          key={stock.symbol || `gainer-${idx}`}
                          href={`/research?symbol=${stock.symbol}`}
                          className="flex items-center justify-between px-4 py-2.5 hover:bg-emerald-500/5 border-b border-line-subtle/30 transition-all group"
                        >
                          <div className="flex items-center gap-2.5">
                            <span className="w-4 text-[10px] text-fg-muted font-mono text-right shrink-0">
                              {idx + 1}
                            </span>
                            <div className="w-7 h-7 rounded-md overflow-hidden bg-surface-raised shrink-0 flex items-center justify-center text-[10px] font-bold text-emerald-400">
                              <img
                                src={`https://assets.parqet.com/logos/symbol/${stock.symbol}?format=png`}
                                alt={stock.symbol}
                                className="w-full h-full object-contain"
                                onError={(e) => {
                                  const el = e.currentTarget
                                  el.style.display = 'none'
                                  if (el.parentElement) el.parentElement.textContent = stock.symbol.charAt(0)
                                }}
                              />
                            </div>
                            <div>
                              <span className="font-bold text-fg-primary group-hover:text-emerald-400 transition-colors text-xs font-mono">
                                {stock.symbol}
                              </span>
                              <div className="text-[10px] text-fg-muted truncate max-w-[90px]">
                                {stock.name}
                              </div>
                            </div>
                          </div>
                          <div className="text-right">
                            <div className="font-mono text-xs text-fg-primary">
                              {isNumber(stock.price) ? `$${formatNumber(stock.price, 2)}` : '—'}
                            </div>
                            <div className="font-mono text-[10px] text-emerald-400 font-bold">
                              +{formatPercent(stock.change_percent, 2)}
                            </div>
                          </div>
                        </Link>
                      ))
                    ) : (
                      <div className="flex items-center justify-center h-24 text-fg-muted text-xs">
                        No data
                      </div>
                    )}
                  </div>
                  <div className="px-4 py-2.5 border-t border-line-subtle shrink-0">
                    <Link
                      href="/markets"
                      className="flex items-center justify-center gap-1.5 text-xs text-emerald-400 hover:text-fg-primary font-medium transition-colors"
                    >
                      All Gainers <ArrowRight className="w-3.5 h-3.5" />
                    </Link>
                  </div>
                </div>
              </motion.div>
            </div>
            )}

            {activeContinent === 'global' && (
            <div className="col-span-12 sm:col-span-6 lg:col-span-4 flex min-h-0">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.08 }}
                className={topRowTripleHeight}
              >
                <div className="hud-panel h-full flex flex-col overflow-hidden min-h-0">
                  <div className={dashToolbar}>
                    <div className="flex items-center gap-2 min-w-0">
                      <TrendingDown className="w-4 h-4 text-red-400 shrink-0" />
                      <h3 className="font-bold text-fg-primary text-sm truncate">Top Losers</h3>
                    </div>
                    <div className="flex items-center justify-end gap-2 shrink-0 min-w-[4.5rem]">
                      {topLosers.length > 0 ? (
                        <span className="text-[10px] text-red-400 font-mono font-bold tabular-nums">
                          {formatPercent(topLosers[0]?.change_percent, 1)}
                        </span>
                      ) : (
                        <span className="text-[10px] text-fg-muted font-mono w-8" aria-hidden />
                      )}
                    </div>
                  </div>
                  <div className="flex-1 min-h-0 overflow-y-auto">
                    {moverCardsLoading ? (
                      <SkeletonMoversSection count={8} />
                    ) : topLosers.length > 0 ? (
                      topLosers.map((stock, idx: number) => (
                        <Link prefetch={false}
                          key={stock.symbol || `loser-${idx}`}
                          href={`/research?symbol=${stock.symbol}`}
                          className="flex items-center justify-between px-4 py-2.5 hover:bg-red-500/5 border-b border-line-subtle/30 transition-all group"
                        >
                          <div className="flex items-center gap-2.5">
                            <span className="w-4 text-[10px] text-fg-muted font-mono text-right shrink-0">
                              {idx + 1}
                            </span>
                            <div className="w-7 h-7 rounded-md overflow-hidden bg-surface-raised shrink-0 flex items-center justify-center text-[10px] font-bold text-red-400">
                              <img
                                src={`https://assets.parqet.com/logos/symbol/${stock.symbol}?format=png`}
                                alt={stock.symbol}
                                className="w-full h-full object-contain"
                                onError={(e) => {
                                  const el = e.currentTarget
                                  el.style.display = 'none'
                                  if (el.parentElement) el.parentElement.textContent = stock.symbol.charAt(0)
                                }}
                              />
                            </div>
                            <div>
                              <span className="font-bold text-fg-primary group-hover:text-red-400 transition-colors text-xs font-mono">
                                {stock.symbol}
                              </span>
                              <div className="text-[10px] text-fg-muted truncate max-w-[80px] sm:max-w-[90px]">
                                {stock.name}
                              </div>
                            </div>
                          </div>
                          <div className="text-right">
                            <div className="font-mono text-xs text-fg-primary">
                              {isNumber(stock.price) ? `$${formatNumber(stock.price, 2)}` : '—'}
                            </div>
                            <div className="font-mono text-[10px] text-red-400 font-bold">
                              {formatPercent(stock.change_percent, 2)}
                            </div>
                          </div>
                        </Link>
                      ))
                    ) : (
                      <div className="flex items-center justify-center h-24 text-fg-muted text-xs">
                        No data
                      </div>
                    )}
                  </div>
                  <div className="px-4 py-2.5 border-t border-line-subtle shrink-0">
                    <Link
                      href="/markets"
                      className="flex items-center justify-center gap-1.5 text-xs text-red-400 hover:text-fg-primary font-medium transition-colors"
                    >
                      All Losers <ArrowRight className="w-3.5 h-3.5" />
                    </Link>
                  </div>
                </div>
              </motion.div>
            </div>
            )}

            {/* ── Row 2 supplement (fills row next to live news) ── */}

            {/* Market intelligence: the six live panels from the retired Global Monitor */}
            <div className="col-span-12 min-w-0">
              <MarketIntelligence />
            </div>

            {/* Watchlist Snapshot */}
            <div className="col-span-12 sm:col-span-6 flex min-h-0">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.12 }}
                className={midRowTripleHeight}
              >
                <WatchlistSnapshot toolbarClassName={dashToolbar} />
              </motion.div>
            </div>

            {/* Sector heatmap (US) or regional 1D movers map */}
            <div className="col-span-12 sm:col-span-6 flex min-h-0">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.14 }}
                className={midRowTripleHeight}
              >
                <div className="hud-panel flex h-full min-h-0 flex-1 flex-col overflow-hidden">
                  <div className={dashToolbar}>
                    <div className="flex min-w-0 items-center gap-2">
                      <BarChart3 className="h-4 w-4 shrink-0 text-blue-400" />
                      <h3 className="truncate text-sm font-bold text-fg-primary">Sector heatmap</h3>
                      {activeContinent === 'global' ? (
                        <span className="max-w-[72px] truncate font-mono text-[9px] text-fg-muted">
                          US
                        </span>
                      ) : (
                        <span className="max-w-[100px] truncate font-mono text-[9px] text-fg-muted">
                          {selectedExchangeId
                            ? getExchangeById(selectedExchangeId)?.shortName ?? selectedExchangeId
                            : continentInfo?.label}
                        </span>
                      )}
                    </div>
                    <Link
                      href="/markets"
                      className="shrink-0 text-[10px] font-medium text-blue-400 transition-colors hover:text-fg-primary"
                    >
                      Markets →
                    </Link>
                  </div>
                  <div className="min-h-0 flex-1 overflow-y-auto px-3 pb-3 pt-2">
                    {activeContinent === 'global' ? (
                      sectorsLoading ? (
                        <SkeletonSectorPerformance count={4} />
                      ) : (
                        <SectorHeatmap
                          sectors={sectors}
                          loading={false}
                          emptyLabel="No US sector data yet. Confirm the backend is running and sector quotes are available, then refresh."
                        />
                      )
                    ) : exchangeHeatmapLoading ? (
                      <SkeletonSectorPerformance count={4} />
                    ) : continentalSectorHeatmap.length > 0 ? (
                      <SectorHeatmap
                        sectors={continentalSectorHeatmap}
                        loading={false}
                        emptyLabel="No sector breakdown for this region."
                      />
                    ) : regionMoversLoading ? (
                      <SkeletonSectorPerformance count={4} />
                    ) : regionalHeatRows.length > 0 ? (
                      <div className="space-y-2">
                        <p className="px-0.5 text-[9px] leading-snug text-fg-muted">
                          Sector quotes unavailable — showing movers until FMP/Yahoo data loads.
                        </p>
                        <MoversHeatmap rows={regionalHeatRows} emptyLabel="No regional movers" />
                      </div>
                    ) : (
                      <SectorHeatmap
                        sectors={[]}
                        loading={false}
                        emptyLabel="No sector heatmap for this region yet (configure FMP for universe quotes) and no movers loaded."
                      />
                    )}
                  </div>
                </div>
              </motion.div>
            </div>

            {/* AI Prediction Alerts */}
            <div className="col-span-12 sm:col-span-6 md:col-span-6 lg:col-span-4 flex">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.16 }}
                className="h-full min-h-[260px] lg:min-h-[280px] w-full flex flex-col"
              >
                <PredictionAlertsWidget
                  contextSymbols={alertContextSymbols.size > 0 ? alertContextSymbols : undefined}
                />
              </motion.div>
            </div>

            {/* Market Pulse + IPO Radar — split row (desktop: pulse left, IPO strip right) */}
            <div className="col-span-12 md:col-span-12 lg:col-span-8 flex min-h-0">
              <motion.div
                initial={{ opacity: 0, y: 8 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.3, delay: 0.18 }}
                className="flex h-full min-h-[320px] w-full flex-col lg:min-h-[420px]"
              >
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden border border-line-subtle/50 shadow-lg shadow-black/20 hud-panel lg:flex-row">
                  <div className="relative flex min-h-0 min-w-0 flex-1 flex-col border-b border-line-subtle lg:max-w-[420px] 2xl:max-w-[480px] lg:shrink-0 lg:border-b-0 lg:border-r">
                    <div className="absolute top-0 right-0 w-28 h-28 bg-cyan-500/6 rounded-full blur-3xl pointer-events-none" />
                    <div className={`${dashToolbar} relative`}>
                      <div className="flex items-center gap-2 min-w-0">
                        <Sparkles className="w-4 h-4 text-cyan-500 dark:text-cyan-400 shrink-0" />
                        <h3 className="font-bold text-fg-primary text-sm truncate">Market Pulse</h3>
                        <span className="px-1.5 py-0.5 text-[9px] bg-cyan-50 text-cyan-700 dark:bg-cyan-500/20 dark:text-cyan-400 rounded font-bold shrink-0">
                          LIVE
                        </span>
                      </div>
                    </div>
                    <div className="relative flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto p-3 sm:p-4">
                      <ProCard className="p-2.5 sm:p-3">
                        <div className="mb-1.5 flex items-center justify-between gap-2">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <Activity className="h-3.5 w-3.5 shrink-0 text-blue-400" />
                            <span className="text-[11px] font-bold text-fg-primary">Breadth</span>
                          </div>
                          <span className={`shrink-0 font-mono text-[11px] font-bold ${breadthColor}`}>
                            {breadthTone}
                          </span>
                        </div>
                        <div className="flex items-center gap-2">
                          <div className="h-2 flex-1 overflow-hidden rounded-full bg-surface-raised/90 ring-1 ring-line-default">
                            <div
                              className="h-full bg-gradient-to-r from-emerald-500 via-cyan-500/90 to-emerald-400 transition-all duration-700"
                              style={{
                                width:
                                  (useSectorBreadth && sectorsLoading) ||
                                  (!useSectorBreadth && regionMoversLoading)
                                    ? '50%'
                                    : pulseBreadthTotal <= 0
                                      ? '50%'
                                      : `${Math.round((pulseBreadthUp / pulseBreadthTotal) * 100)}%`,
                              }}
                            />
                          </div>
                          <span className="shrink-0 font-mono text-[10px] tabular-nums text-fg-muted">
                            {pulseBreadthUp}↑ {pulseBreadthDown}↓
                          </span>
                        </div>
                      </ProCard>

                      <ProCard className="p-2.5 sm:p-3">
                        <div className="mb-1.5 flex items-center gap-1.5">
                          <Signal className="h-3.5 w-3.5 shrink-0 text-sky-400" />
                          <span className="text-[11px] font-bold text-fg-primary">Benchmark pulse</span>
                        </div>
                        {indicesLoading ? (
                          <div className="space-y-2">
                            {[1, 2, 3].map((i) => (
                              <div key={i} className="h-2 rounded bg-surface-hover animate-pulse" />
                            ))}
                          </div>
                        ) : benchmarkPulse.length === 0 ? (
                          <p className="text-[10px] text-fg-muted">No index quotes yet.</p>
                        ) : (
                          <ul className="space-y-2">
                            {benchmarkPulse.map((q) => {
                              const pct = q.change_percent ?? 0
                              const up = pct >= 0
                              const w = Math.round(
                                (Math.min(Math.abs(pct), benchmarkPulseMaxAbs) / benchmarkPulseMaxAbs) * 100
                              )
                              return (
                                <li key={q.symbol} className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-2 gap-y-0.5">
                                  <div className="flex min-w-0 items-center gap-1.5">
                                    <span
                                      className="h-1.5 w-1.5 shrink-0 rounded-full"
                                      style={{ background: q.color }}
                                    />
                                    <span className="truncate text-[10px] font-medium text-fg-muted">
                                      {q.shortName || q.symbol}
                                    </span>
                                  </div>
                                  <span
                                    className={`shrink-0 font-mono text-[10px] font-bold ${
                                      up ? 'text-emerald-400' : 'text-red-400'
                                    }`}
                                  >
                                    {up ? '+' : ''}
                                    {formatPercent(pct, 2)}
                                  </span>
                                  <div className="col-span-2 h-1.5 overflow-hidden rounded-full bg-surface-raised/80">
                                    <div
                                      className={`h-full rounded-full transition-all duration-500 ${
                                        up ? 'bg-gradient-to-r from-emerald-600 to-cyan-500' : 'bg-gradient-to-r from-amber-600 to-red-500'
                                      }`}
                                      style={{ width: `${Math.max(8, w)}%` }}
                                    />
                                  </div>
                                </li>
                              )
                            })}
                          </ul>
                        )}
                      </ProCard>


                      <ProCard className="p-2.5 sm:p-3">
                        <div className="flex items-center gap-1.5 mb-1">
                          <BarChart3 className="w-3.5 h-3.5 text-green-400 shrink-0" />
                          <span className="text-[11px] font-bold text-fg-primary">
                            {activeContinent === 'global' ? 'Sector leader' : 'Top mover'}
                          </span>
                        </div>
                        {activeContinent !== 'global' ? (
                          regionMoversLoading ? (
                            <div className="h-4 w-24 bg-surface-hover rounded animate-pulse" />
                          ) : topGainers[0] ? (
                            <Link prefetch={false}
                              href={`/research?symbol=${encodeURIComponent(topGainers[0].symbol)}`}
                              className="flex items-center justify-between gap-2 group"
                            >
                              <span className="text-[11px] text-fg-primary font-mono truncate group-hover:text-emerald-400">
                                {topGainers[0].symbol}
                              </span>
                              <span className="text-[11px] font-mono font-bold text-emerald-400 shrink-0">
                                +{formatPercent(topGainers[0].change_percent, 2)}
                              </span>
                            </Link>
                          ) : (
                            <span className="text-[10px] text-fg-muted">No movers</span>
                          )
                        ) : sectorsLoading ? (
                          <div className="h-4 w-24 bg-surface-hover rounded animate-pulse" />
                        ) : sectors.length > 0 ? (
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[11px] text-fg-primary truncate">{sectors[0]?.sector}</span>
                            <span
                              className={`text-[11px] font-mono font-bold shrink-0 ${
                                sectors[0]?.change_percent >= 0 ? 'text-emerald-400' : 'text-red-400'
                              }`}
                            >
                              {sectors[0]?.change_percent >= 0 ? '+' : ''}
                              {formatPercent(sectors[0]?.change_percent, 2)}
                            </span>
                          </div>
                        ) : null}
                      </ProCard>

                      <div className="grid grid-cols-2 gap-1.5 mt-auto pt-1">
                        {[
                          { label: 'Ideas Lab', href: '/ideas-lab', icon: Sparkles, color: 'text-violet-400' },
                          { label: 'Outlook', href: '/outlook', icon: Globe, color: 'text-sky-400' },
                          { label: 'Backtesting', href: '/backtest', icon: ShieldAlert, color: 'text-amber-400' },
                          { label: 'Markets', href: '/markets', icon: Zap, color: 'text-yellow-400' },
                        ].map(({ label, href, icon: Icon, color }) => (
                          <Link
                            key={href}
                            href={href}
                            className="flex items-center gap-1.5 px-2 py-1.5 rounded-md border border-line-default/50 hover:border-line-default hover:bg-surface-raised/50 transition-all group"
                          >
                            <Icon className={`w-3 h-3 shrink-0 ${color}`} />
                            <span className="text-[10px] text-fg-muted group-hover:text-fg-primary transition-colors font-medium truncate">
                              {label}
                            </span>
                          </Link>
                        ))}
                      </div>
                    </div>
                  </div>

                  <div className="flex min-h-[200px] min-w-0 flex-1 flex-col bg-surface-raised lg:min-h-0">
                    <IpoRadarWidget
                      variant="inline"
                      className="h-full min-h-0 px-3 sm:px-4"
                      continent={activeContinent}
                      exchangeId={selectedExchangeId}
                    />
                  </div>
                </div>
              </motion.div>
            </div>
          </div>
        </div>

        {/* Bottom sections */}
        <div className="px-4 pb-6 space-y-4">
          <MarketNewsGrid />
        </div>
      </div>
    </AppLayout>
  )
}

export default function Home() {
  return (
    <>
      <div className="hidden md:block">
        <DesktopHome />
      </div>
      <div className="md:hidden">
        <MobileLayout>
          <MobileDashboard />
        </MobileLayout>
      </div>
    </>
  )
}
