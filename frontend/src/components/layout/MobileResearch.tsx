'use client'

import { BottomSheet, SheetDragZone } from '@/components/motion/BottomSheet'
import { useMemo, useState, useRef, useEffect } from 'react'
import IntentLink from '@/components/nav/IntentLink'
import CollapsingHeader from '@/components/layout/CollapsingHeader'
import { useSearchParams } from 'next/navigation'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  CandlestickChart,
  GitCompareArrows,
  Home,
  Link2,
  Loader2,
  Maximize2,
  MoreHorizontal,
  RefreshCw,
  Search,
  Settings2,
  Sparkles,
  Star,
  X,
} from 'lucide-react'
import {
  syncSymbol,
  addToWatchlist,
  removeFromWatchlist,
  getWatchlist,
  WatchlistItem,
} from '@/lib/api'
import { useAuth } from '@/contexts/AuthContext'
import { useRealtimeQuote } from '@/hooks/useRealtimeQuote'
import { useMacdHistory, useTechnicalInputs } from '@/hooks/useResearchTechnicals'
import { isCompanyAsset } from '@/lib/assetType'
import { displayCompanyName, tickerBannerState } from '@/lib/tickerIdentity'
import { RetiredPricePlaceholder, TickerIdentityBanner, useTickerIdentity } from '@/components/research/TickerIdentityBanner'
import Chart from '@/components/Chart'
import TickerLogo from '@/components/TickerLogo'
import MobileSearchSheet from '@/components/search/MobileSearchSheet'
import type { PaneIndicatorId } from '@/lib/indicators'
import { CardSkeleton as Skeleton } from '@/components/research/ResearchCard'
import { keyStatsSource } from '@/lib/researchKeyStats'
import {
  isNotFoundError,
  researchKeys,
  useResearchFundamentals,
  useResearchIndicators,
  useResearchPrices,
  useResearchStatus,
  useTickerInfo,
  type PriceRange,
} from '@/lib/researchData'
import { ResearchStatusBanner } from '@/components/research/ResearchStatusBanner'
import AiBriefCard from '@/components/research/AiBriefCard'
import UnknownTicker from '@/components/research/UnknownTicker'
import EarningsBadge from '@/components/earnings/EarningsBadge'
import FullscreenChartModal from '@/components/research/FullscreenChartModal'
import { ResearchStatsCard } from '@/components/research/ResearchStatsCard'
import { ResearchTabPanels } from '@/components/research/ResearchTabs'
import { ExtendedPill, companyHeadline } from '@/components/research/ResearchChartHeader'
import { BollingerCard, MacdCard, MovingAveragesCard, RsiCard, TrendSummaryCard } from '@/components/research/TechnicalCards'
import { CompanyFolioPanel } from '@/components/research/CompanyFolioPanel'
import { buildCopilotHref } from '@/lib/copilot-handoff'
import { compareHref } from '@/lib/compare'
import { stockPath } from '@/lib/stockPage/symbol'
import { cn } from '@/lib/utils'
import { clockMarketPhase } from '@/lib/marketPhase'
import { isBool, objectOf, oneOf, usePersistentState } from '@/lib/persistentState'
import {
  MOBILE_CHART_TYPES,
  MOBILE_TIMEFRAMES,
  mobileRangeStart,
  useResearchSymbol,
  useResearchTab,
  type MobileChartType,
  type MobileTimeframe,
} from '@/lib/researchPrefs'
import { exchangeLabel, fmtChange, fmtNum, toneText } from '@/lib/researchTechnicals'
import { ScrubPrice, ScrubSwap, useScrubStore } from '@/components/motion/ChartScrub'
import { ChartReveal } from '@/components/motion/ChartReveal'
import { scrubDateLabel, scrubRead } from '@/lib/chartScrub'
import { StarPop } from '@/components/motion/PressScale'
import { FadeSwap } from '@/components/motion/FadeSwap'
import { VT_LOGO, VT_TICKER } from '@/lib/routeTransition'

const VOLUME_PANE: PaneIndicatorId[] = ['volume']
const NO_PANES: PaneIndicatorId[] = []

interface MobileChartPrefs {
  type: MobileChartType
  volume: boolean
}
const DEFAULT_MOBILE_CHART: MobileChartPrefs = { type: 'area', volume: true }
const parseMobileChart = objectOf<MobileChartPrefs>(DEFAULT_MOBILE_CHART, { type: oneOf(MOBILE_CHART_TYPES), volume: isBool })

const roundBtn =
  'inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-full border border-line-subtle text-fg-primary active:scale-95 disabled:opacity-60'

/**
 * Mobile Research (design mock): header, price + extended pill, 4-stat row with
 * range bars, "Price performance" chart, RSI + MACD, Moving averages, trend
 * gauge + Bollinger, then the same tab set as desktop (ResearchTabPanels) and
 * a sticky "Ask AI Copilot" action bar. Cards and rules are shared with the
 * desktop page (components/research/*, lib/researchTechnicals).
 */
/** Bars for a mobile timeframe (shared cache keys via lib/researchData). */
function mobilePriceRange(tf: MobileTimeframe): PriceRange {
  if (tf === '1D') return { kind: 'intraday', interval: '1m', days: 1, extendedHours: false }
  if (tf === '5D') return { kind: 'intraday', interval: '5m', days: 5, extendedHours: false }
  const now = new Date()
  const days = Math.round((now.getTime() - mobileRangeStart(tf, now).getTime()) / 86_400_000)
  return { kind: 'daily', days, limit: tf === 'ALL' ? 5000 : 500 }
}


const fmtPrice2 = (v: number) => '$' + fmtNum(v, 2)

export default function MobileResearch() {
  const searchParams = useSearchParams()
  const queryClient = useQueryClient()
  // Last symbol, timeframe and tab persist per user (lib/researchPrefs, shared with desktop).
  const symbolFromUrl = useResearchSymbol(searchParams?.get('symbol'))

  const [timeframe, setTimeframe] = usePersistentState<MobileTimeframe>('research.mobile.timeframe', '3M', {
    version: 3,
    validate: oneOf(MOBILE_TIMEFRAMES),
  })
  const [chartPrefs, setChartPrefs, chartCtl] = usePersistentState<MobileChartPrefs>('research.mobile.chart', DEFAULT_MOBILE_CHART, {
    version: 1,
    validate: parseMobileChart,
  })
  const [tab, setTab] = useResearchTab()
  const [syncing, setSyncing] = useState(false)
  const [syncError, setSyncError] = useState<string | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!menuOpen) return
    const onDoc = (e: MouseEvent | TouchEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('touchstart', onDoc)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('touchstart', onDoc)
    }
  }, [menuOpen])

  /* ── Search (shared full-screen sheet: components/search) ── */
  const [showSearch, setShowSearch] = useState(false)

  /* ── Watchlist ── */
  const { isAuthenticated } = useAuth()
  const { data: watchlistItems = [] } = useQuery<WatchlistItem[]>({
    queryKey: ['watchlist'],
    queryFn: getWatchlist,
    enabled: isAuthenticated,
    staleTime: 30000,
  })
  const isWatched = useMemo(
    () => watchlistItems.some((i) => i.symbol.toUpperCase() === symbolFromUrl.toUpperCase()),
    [watchlistItems, symbolFromUrl],
  )
  const [watchBusy, setWatchBusy] = useState(false)
  const [watchError, setWatchError] = useState<string | null>(null)
  const toggleWatch = async () => {
    if (watchBusy) return
    setWatchError(null)
    if (!isAuthenticated) {
      setWatchError('Sign in to save symbols to your watchlist.')
      return
    }
    setWatchBusy(true)
    try {
      if (isWatched) {
        await removeFromWatchlist(symbolFromUrl)
      } else {
        await syncSymbol(symbolFromUrl).catch(() => undefined)
        await addToWatchlist({ symbol: symbolFromUrl })
      }
      await queryClient.invalidateQueries({ queryKey: ['watchlist'] })
    } catch (err) {
      setWatchError(err instanceof Error ? err.message : 'Watchlist action failed')
    } finally {
      setWatchBusy(false)
    }
  }

  /* ── Data fetching ── */
  // Core sources: same React Query keys and status hook as desktop Research
  // (lib/researchData), so both views share one cache and one banner.
  const tickerQ = useTickerInfo(symbolFromUrl)
  const { data: tickerInfo, isPending: tickerInfoLoading } = tickerQ
  const quoteQ = useRealtimeQuote({
    symbol: symbolFromUrl,
    priority: 'high',
    useFinnhub: true,
    poll: !isNotFoundError(tickerQ.error),
  })
  const { data: realtimeQuote, isLoading: quoteLoading } = quoteQ
  const fundamentalsQ = useResearchFundamentals(symbolFromUrl)
  const { data: fundamentals, isPending: fundamentalsLoading } = fundamentalsQ
  const priceRange = useMemo(() => mobilePriceRange(timeframe), [timeframe])
  const pricesQ = useResearchPrices(symbolFromUrl, priceRange)
  const { data: prices, isPending: pricesLoading } = pricesQ
  const indicatorsQ = useResearchIndicators(symbolFromUrl)
  const { data: indicators, isPending: indicatorsLoading } = indicatorsQ
  const researchStatus = useResearchStatus({
    symbol: symbolFromUrl,
    quote: quoteQ,
    tickerInfo: tickerQ,
    prices: pricesQ,
    indicators: indicatorsQ,
    fundamentals: fundamentalsQ,
  })

  // Index / ETF symbols hide company-only panels (same helper as desktop).
  const showCompanyPanels = isCompanyAsset(symbolFromUrl, tickerInfo?.asset_type)
  const { data: tickerIdentity } = useTickerIdentity(symbolFromUrl)
  // Same rule as desktop: a retired ticker shows the banner, never null prices.
  const hidePrice = !!tickerBannerState(tickerIdentity)?.hidePricePanels

  // Realtime -> ticker profile -> daily bars; never show a placeholder $0.00.
  const priceInfo = researchStatus.priceInfo
  const livePrice = priceInfo.hasPrice ? priceInfo.price : null
  const isUp = priceInfo.percent >= 0
  const technicals = useTechnicalInputs(indicators, livePrice)
  const macdHist = useMacdHistory(symbolFromUrl)

  const companyName = companyHeadline(symbolFromUrl, displayCompanyName(tickerInfo?.name || fundamentals?.company_name, tickerIdentity))
  const meta = [symbolFromUrl, exchangeLabel(tickerInfo?.exchange_display || tickerInfo?.exchange), tickerInfo?.industry || tickerInfo?.sector]
    .filter(Boolean)
    .join(' · ')
  const keyStats = keyStatsSource(tickerInfo, priceInfo, fundamentals)
  // Chart colour follows the range shown: green when the range closed at or above where it opened.
  const rangeUp = prices && prices.length > 1 ? prices[prices.length - 1].close >= prices[0].close : isUp
  // Finger on the chart: the header price rolls to that bar (lib/chartScrub).
  const scrub = useScrubStore()
  const live = !!priceInfo.dataSource && !priceInfo.stale && !!realtimeQuote

  const handleSync = async () => {
    setSyncError(null)
    setSyncing(true)
    try {
      await syncSymbol(symbolFromUrl)
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['research.prices', symbolFromUrl] }),
        queryClient.invalidateQueries({ queryKey: researchKeys.indicators(symbolFromUrl) }),
        queryClient.invalidateQueries({ queryKey: researchKeys.fundamentals(symbolFromUrl) }),
      ])
    } catch (err) {
      setSyncError(err instanceof Error ? err.message : 'Failed to sync data')
    } finally {
      setSyncing(false)
    }
  }

  if (researchStatus.kind === 'not_found') {
    return (
      <div className="space-y-3 pb-20 pt-3" data-testid="mobile-research">
        <UnknownTicker symbol={symbolFromUrl} onRetry={researchStatus.retry} compact />
      </div>
    )
  }

  return (
    <div className="space-y-3 pb-4" data-testid="mobile-research">
      {/* ── Header ── */}
      {/* Title row pinned; the action row (Copilot, compare, chart settings,
          refresh) is part of the header and slides away on scroll-down, so
          nothing floats over the chart axis. */}
      <CollapsingHeader
        titleClassName="pb-2.5"
        secondaryClassName="!mt-0 py-2"
        secondaryProps={{ 'data-testid': 'mobile-action-bar' }}
        title={
          <>
            <div className="flex items-center gap-2.5 pt-2" data-vt-dest>
              <span className="shrink-0" style={{ viewTransitionName: VT_LOGO }}>
                <TickerLogo symbol={symbolFromUrl} companyName={companyName || undefined} size={40} className="rounded-xl border border-line-subtle" />
              </span>
              <div className="min-w-0 flex-1" style={{ viewTransitionName: VT_TICKER }}>
                {companyName ? (
                  <h1 className="truncate text-[17px] font-bold leading-tight text-fg-primary" data-testid="mobile-research-name">
                    {companyName}
                  </h1>
                ) : tickerInfoLoading ? (
                  <Skeleton className="h-5 w-36" />
                ) : (
                  <h1 className="truncate text-[17px] font-bold leading-tight text-fg-primary">{symbolFromUrl}</h1>
                )}
                <p className="truncate text-[12px] text-fg-muted" data-testid="mobile-research-venue">
                  {meta}
                </p>
              </div>
              <button
                type="button"
                onClick={toggleWatch}
                disabled={watchBusy}
                aria-pressed={isWatched}
                aria-label={isWatched ? 'Remove from watchlist' : 'Add to watchlist'}
                className={roundBtn}
              >
                {watchBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <StarPop on={isWatched}><Star className={cn('h-4 w-4', isWatched && 'fill-amber-400 text-amber-500')} /></StarPop>}
              </button>
              <div className="relative" ref={menuRef}>
                <button
                  type="button"
                  onClick={() => setMenuOpen((o) => !o)}
                  aria-expanded={menuOpen}
                  aria-haspopup="menu"
                  aria-label="More actions"
                  className={roundBtn}
                >
                  <MoreHorizontal className="h-4 w-4" />
                </button>
                {menuOpen && (
                  <div role="menu" className="qt-popover-glass absolute right-0 top-11 z-40 w-48 overflow-hidden py-1 rounded-2xl">
                    <button
                      role="menuitem"
                      type="button"
                      onClick={() => {
                        setMenuOpen(false)
                        setShowSearch(true)
                      }}
                      className="flex w-full items-center gap-2 px-3 py-2.5 text-left text-[13px] text-fg-primary"
                    >
                      <Search className="h-4 w-4 text-fg-muted" /> Search symbols
                    </button>
                    <button
                      role="menuitem"
                      type="button"
                      onClick={() => {
                        setMenuOpen(false)
                        handleSync()
                      }}
                      className="flex w-full items-center gap-2 px-3 py-2.5 text-left text-[13px] text-fg-primary"
                    >
                      <RefreshCw className="h-4 w-4 text-fg-muted" /> Sync data
                    </button>
                    <IntentLink role="menuitem" href={compareHref([symbolFromUrl])} className="flex items-center gap-2 px-3 py-2.5 text-[13px] text-fg-primary">
                      <GitCompareArrows className="h-4 w-4 text-fg-muted" /> Compare
                    </IntentLink>
                    {stockPath(symbolFromUrl) && (
                      <IntentLink role="menuitem" href={stockPath(symbolFromUrl) as string} className="flex items-center gap-2 px-3 py-2.5 text-[13px] text-fg-primary">
                        <Link2 className="h-4 w-4 text-fg-muted" /> Shareable page
                      </IntentLink>
                    )}
                    <IntentLink role="menuitem" href="/" className="flex items-center gap-2 px-3 py-2.5 text-[13px] text-fg-primary">
                      <Home className="h-4 w-4 text-fg-muted" /> Home
                    </IntentLink>
                  </div>
                )}
              </div>
            </div>
            <EarningsBadge symbol={symbolFromUrl} variant="mobile" className="ml-[50px] mt-1" />
          </>
        }
      >
        <div className="mx-auto flex max-w-md items-center gap-2">
          <IntentLink
            href={buildCopilotHref(symbolFromUrl.toUpperCase())}
            data-testid="ask-copilot"
            aria-label={`Ask AI Copilot about ${symbolFromUrl.toUpperCase()}`}
            className="inline-flex h-11 min-w-0 flex-1 items-center justify-center gap-2 rounded-xl bg-blue-600 px-3 text-[14px] font-semibold text-white active:scale-[0.98]"
          >
            <Sparkles className="h-4 w-4 shrink-0" aria-hidden />
            <span className="truncate">Ask AI Copilot</span>
          </IntentLink>
          <IntentLink href={compareHref([symbolFromUrl])} aria-label={`Compare ${symbolFromUrl}`} className={cn(roundBtn, 'h-11 w-11 rounded-xl')}>
            <GitCompareArrows className="h-4 w-4" />
          </IntentLink>
          <button type="button" onClick={() => setSettingsOpen(true)} aria-label="Chart settings" className={cn(roundBtn, 'h-11 w-11 rounded-xl')}>
            <Settings2 className="h-4 w-4" />
          </button>
          <button type="button" onClick={handleSync} disabled={syncing} aria-label="Refresh data" className={cn(roundBtn, 'h-11 w-11 rounded-xl')}>
            {syncing ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
          </button>
        </div>
      </CollapsingHeader>
      <ResearchStatusBanner status={researchStatus} compact />

      <TickerIdentityBanner identity={tickerIdentity} compact />

      <MobileSearchSheet open={showSearch} onClose={() => setShowSearch(false)} />

      {hidePrice && <RetiredPricePlaceholder identity={tickerIdentity} compact />}

      {!hidePrice && (
      <>
      {/* ── Price ── */}
      <section className="space-y-2" aria-label="Quote">
        <FadeSwap loading={!priceInfo.hasPrice} className="min-h-8" skeleton={
          <div className="flex items-baseline gap-2" aria-busy="true" aria-label="Loading quote">
            <Skeleton className="h-8 w-32" />
            <Skeleton className="h-4 w-24" />
          </div>
        }>
          <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 tabular-nums">
            <ScrubPrice store={scrub} live={priceInfo.price} format={fmtPrice2} className="text-[32px] font-semibold leading-none tracking-tight text-fg-primary" />
            <ScrubSwap
              store={scrub}
              idle={
                <span data-testid="mobile-research-change" className={cn('inline-flex items-center gap-0.5 text-[15px] font-medium', toneText(isUp ? 'up' : 'down'))}>
                  {isUp ? <ArrowUpRight className="h-4 w-4" aria-hidden /> : <ArrowDownRight className="h-4 w-4" aria-hidden />}
                  {fmtChange(priceInfo.change, priceInfo.percent)}
                </span>
              }
              active={(pt) => {
                // Change since the first bar on the chart, labelled (an unlabelled
                // period change read like a one-day move), then the bar's date.
                const r = scrubRead(pt, prices ?? [], priceRange.kind === 'intraday')
                return (
                  <span className="inline-flex flex-wrap items-center gap-x-1.5 text-[15px] font-medium" data-testid="mobile-research-scrub">
                    {r.since && <span className={toneText(r.since.change >= 0 ? 'up' : 'down')}>{fmtChange(r.since.change, r.since.pct)}</span>}
                    {r.since && <span className="text-[13px] font-normal text-fg-muted">{r.since.label} ·</span>}
                    <span className="text-[13px] font-normal text-fg-muted">{scrubDateLabel(pt.time, priceRange.kind === 'intraday')}</span>
                  </span>
                )
              }}
            />
          </div>
        </FadeSwap>
        {/* Outside regular hours the extended-hours pill (28px) usually lands with the
            quote; reserve its row height while loading so the cards below don't shift. */}
        <div className={cn('flex flex-wrap items-center gap-2', !priceInfo.hasPrice && clockMarketPhase() !== 'open' && 'min-h-7')}>
          {priceInfo.hasPrice && <ExtendedPill badge={priceInfo.extended} />}
          <span className="inline-flex items-center gap-1.5 text-[12px] text-fg-muted" title={priceInfo.dataSource ? `Source: ${priceInfo.dataSource}` : undefined}>
            <span className={cn('h-1.5 w-1.5 rounded-full', live ? 'bg-emerald-500' : 'bg-slate-400')} aria-hidden />
            {live ? 'Live market data' : quoteLoading ? 'Connecting…' : priceInfo.hasPrice ? `Last price · ${priceInfo.dataSource ?? 'profile'}` : 'Quote unavailable'}
          </span>
        </div>
        {watchError && <p className="text-[12px] text-amber-600 dark:text-amber-400">{watchError}</p>}
      </section>

      <ResearchStatsCard source={keyStats} price={livePrice} loading={tickerInfoLoading && !tickerInfo} variant="mobile" fieldNotes={fundamentals?.field_notes} />

      <AiBriefCard symbol={symbolFromUrl} compact />

      {/* ── Price performance ── */}
      <section className="rs-card overflow-hidden" data-testid="mobile-chart-card">
        <div className="flex items-center justify-between px-3 pt-3">
          <h2 className="text-[14px] font-semibold text-fg-primary">Price performance</h2>
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => setChartPrefs((p) => ({ ...p, type: p.type === 'area' ? 'candlestick' : 'area' }))}
              aria-pressed={chartPrefs.type === 'candlestick'}
              aria-label={chartPrefs.type === 'area' ? 'Show candles' : 'Show area chart'}
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-fg-muted active:scale-95"
            >
              <CandlestickChart className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => setFullscreen(true)}
              disabled={!prices || prices.length === 0}
              aria-label="Full screen chart"
              className="-m-1.5 inline-flex h-11 w-11 items-center justify-center rounded-lg text-fg-muted active:scale-95 disabled:opacity-40"
            >
              <Maximize2 className="h-4 w-4" />
            </button>
          </div>
        </div>
        <div className="flex items-center justify-between gap-0.5 px-2 pt-0.5" role="group" aria-label="Chart range">
          {MOBILE_TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              type="button"
              aria-pressed={timeframe === tf}
              onClick={() => setTimeframe(tf)}
              // 44px hit area, 28px visual pill
              className="group flex h-11 min-h-0 flex-1 items-center justify-center"
            >
              <span
                className={cn(
                  'flex h-7 w-full items-center justify-center rounded-full text-[12px] font-semibold tabular-nums transition-colors',
                  timeframe === tf ? 'bg-blue-600 text-white dark:bg-blue-500' : 'text-fg-muted group-active:bg-surface-hover',
                )}
              >
                {tf}
              </span>
            </button>
          ))}
        </div>
        <div className="mt-2 h-[240px]">
          {prices && prices.length > 0 ? (
            <ChartReveal revealKey={`${symbolFromUrl}:${timeframe}`}>
              <Chart
                data={prices}
                symbol={symbolFromUrl}
                seriesType={chartPrefs.type}
                trend={rangeUp ? 'up' : 'down'}
                activePanes={chartPrefs.volume ? VOLUME_PANE : NO_PANES}
                showGrid={false}
                minimal
                onScrub={scrub.set}
              />
            </ChartReveal>
          ) : pricesLoading ? (
            <div className="flex h-full flex-col gap-2 p-3" aria-busy="true" aria-label="Loading chart">
              <Skeleton className="w-full flex-1" />
            </div>
          ) : (
            <div className="flex h-full items-center justify-center text-[12px] text-fg-muted">{pricesQ.isError ? 'Price history is temporarily unavailable. Retrying automatically.' : 'No chart data. Try Sync.'}</div>
          )}
        </div>
        <div className="border-t border-line-subtle px-3 py-2 text-[11px] text-fg-muted">
          {priceRange.kind === 'intraday' ? (timeframe === '1D' ? '1-min bars' : '5-min bars') : 'Daily bars'}
          {priceInfo.dataSource ? ` · Quote: ${priceInfo.dataSource}` : ''}
        </div>
      </section>

      {syncError && (
        <div className="flex items-start gap-2 rounded-xl border border-red-500/30 bg-red-500/10 px-3 py-2 text-[12px] text-red-700 dark:text-red-300">
          <AlertTriangle className="mt-0.5 h-4 w-4" />
          <span>{syncError}</span>
        </div>
      )}

      {/* ── Technicals ── */}
      <div className="grid grid-cols-[repeat(2,minmax(0,1fr))] gap-3">
        <RsiCard inputs={technicals} loading={indicatorsLoading} compact className="p-3" />
        <MacdCard inputs={technicals} loading={indicatorsLoading} history={macdHist} compact className="p-3" />
      </div>
      <MovingAveragesCard inputs={technicals} loading={indicatorsLoading} showTrend />
      <TrendSummaryCard inputs={technicals} loading={indicatorsLoading} />
      <BollingerCard inputs={technicals} loading={indicatorsLoading} />
      </>
      )}

      {/* ── Company Folio: right after the technicals, as on desktop's rail ── */}
      {showCompanyPanels && (
        <section aria-label="Company folio">
          <h2 className="pb-2 text-[15px] font-semibold text-fg-primary">Company Folio</h2>
          <CompanyFolioPanel symbol={symbolFromUrl} info={tickerInfo} isLoading={tickerInfoLoading} compact />
        </section>
      )}

      {/* ── Same tab set as desktop ── */}
      <ResearchTabPanels
        tab={tab}
        onTabChange={setTab}
        symbol={symbolFromUrl}
        tickerInfo={tickerInfo}
        tickerInfoLoading={tickerInfoLoading}
        fundamentals={fundamentals ?? null}
        fundamentalsLoading={fundamentalsLoading}
        indicators={indicators ?? null}
        indicatorsLoading={indicatorsLoading}
        technicals={technicals}
        price={livePrice}
        quote={{ price: livePrice, percent: priceInfo.hasPrice ? priceInfo.percent : null, volume: priceInfo.volume }}
        showCompanyPanels={showCompanyPanels}
        onSync={handleSync}
        syncing={syncing}
        testIdPrefix="mobile-research-tab"
        newsLimit={12}
      />

      {/* ── Chart settings sheet ── */}
      <BottomSheet
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        label="Chart settings"
        zClassName="z-50"
        panelClassName="bg-white dark:bg-[#0f1520]"
        className="rounded-t-2xl"
      >
          <div className="px-4 pb-4">
            <SheetDragZone className="mb-3 flex items-center justify-between">
              <h2 className="text-[15px] font-semibold text-fg-primary">Chart settings</h2>
              <button type="button" onClick={() => setSettingsOpen(false)} aria-label="Close" className="-mr-2 flex h-11 w-11 items-center justify-center text-fg-muted">
                <X className="h-5 w-5" />
              </button>
            </SheetDragZone>
            <div className="mb-2 text-[11px] uppercase tracking-wide text-fg-muted">Chart type</div>
            <div className="mb-4 grid grid-cols-[repeat(2,minmax(0,1fr))] gap-2">
              {MOBILE_CHART_TYPES.map((t) => (
                <button
                  key={t}
                  type="button"
                  aria-pressed={chartPrefs.type === t}
                  onClick={() => setChartPrefs((p) => ({ ...p, type: t }))}
                  className={cn(
                    'h-10 rounded-xl border text-[13px] font-medium',
                    chartPrefs.type === t ? 'border-blue-600 bg-blue-600 text-white' : 'border-line-default text-fg-secondary',
                  )}
                >
                  {t === 'area' ? 'Area' : 'Candles'}
                </button>
              ))}
            </div>
            <label className="flex items-center justify-between py-2 text-[13px] text-fg-primary">
              Volume
              <input
                type="checkbox"
                checked={chartPrefs.volume}
                onChange={(e) => setChartPrefs((p) => ({ ...p, volume: e.target.checked }))}
                className="h-5 w-5 accent-blue-600"
              />
            </label>
            <button type="button" onClick={() => chartCtl.reset()} className="mt-2 text-[12px] font-medium text-blue-600 dark:text-blue-400">
              Reset chart settings
            </button>
          </div>
      </BottomSheet>

      <FullscreenChartModal
        isOpen={fullscreen}
        onClose={() => setFullscreen(false)}
        symbol={symbolFromUrl}
        priceData={prices ?? []}
        chartSeriesType={chartPrefs.type}
        chartShowMa={false}
      />
    </div>
  )
}
