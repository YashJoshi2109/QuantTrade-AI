/**
 * Market intelligence on the dashboard (desktop + mobile share this module):
 * economic indicators, market radar, commodities & volatility, prediction
 * markets, trade policy, security & infrastructure.
 *
 * Polling: every feed refetches on its own cadence, matched to the backend
 * cache (app/middleware/redis_cache.py CACHE_PATHS), keeps polling while the
 * tab is in the background, and keeps the last good payload on a failed
 * refresh so a blip never blanks a card. Cards show how old their data is.
 */
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import {
  fetchEconomicIndicators,
  fetchEnergyData,
  fetchInternetOutages,
  fetchMarketRadar,
  fetchPolymarketFinance,
  fetchTradePolicy,
  type EconomicIndicatorsData,
  type EnergyData,
  type MarketRadarData,
  type OutageData,
  type PolymarketFinanceData,
  type TradePolicyData,
} from './monitor-extended-api'

const API_URL = process.env.NEXT_PUBLIC_API_URL || ''

// ── commodities (own fetch: throws on failure, never invents "--" rows) ──────

export interface CommodityQuote {
  name: string
  symbol: string
  group?: string
  price: string
  change: string
  change_pct: string
  direction: string
}
export interface CommoditiesData {
  commodities: CommodityQuote[]
  updated_at: string
}

export async function fetchCommodities(): Promise<CommoditiesData> {
  const res = await fetch(`${API_URL}/api/v1/monitor/commodities`)
  if (!res.ok) throw new Error(`Commodities request failed (${res.status})`)
  const data = (await res.json()) as CommoditiesData
  // The backend keeps a last-good board; an all-placeholder board means no data.
  const priced = (data.commodities || []).filter((c) => c.price && c.price !== '--')
  if (!priced.length) throw new Error('No commodity quotes available')
  return { ...data, commodities: priced }
}

// ── cadence ──────────────────────────────────────────────────────────────────

/** Client poll interval per feed (ms); equals the backend cache TTL. */
export const INTEL_POLL_MS = {
  commodities: 30_000,
  predictions: 60_000,
  radar: 120_000,
  outages: 120_000,
  tradePolicy: 300_000,
  economy: 600_000,
  energy: 600_000,
} as const

function live<T>(key: readonly unknown[], fn: () => Promise<T>, every: number) {
  return {
    queryKey: key,
    queryFn: fn,
    refetchInterval: every,
    refetchIntervalInBackground: true,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
    staleTime: Math.round(every / 2),
    retry: 2,
    retryDelay: (n: number) => Math.min(15_000, 2_000 * 2 ** n),
    placeholderData: keepPreviousData,
  }
}

export const ECONOMY_TABS = [
  { id: 'indicators', label: 'Macro' },
  { id: 'central_banks', label: 'Central banks' },
  { id: 'gov', label: 'Government' },
  { id: 'oil', label: 'Oil' },
] as const
export type EconomyTab = (typeof ECONOMY_TABS)[number]['id']

export const useEconomy = (tab: EconomyTab) =>
  useQuery<EconomicIndicatorsData>(live(['intel', 'economy', tab], () => fetchEconomicIndicators(tab), INTEL_POLL_MS.economy))
export const useRadar = () => useQuery<MarketRadarData>(live(['intel', 'radar'], fetchMarketRadar, INTEL_POLL_MS.radar))
export const useCommodities = () => useQuery<CommoditiesData>(live(['intel', 'commodities'], fetchCommodities, INTEL_POLL_MS.commodities))
export const usePredictions = () =>
  useQuery<PolymarketFinanceData>(live(['intel', 'predictions'], fetchPolymarketFinance, INTEL_POLL_MS.predictions))
export const useTradePolicy = () => useQuery<TradePolicyData>(live(['intel', 'trade'], () => fetchTradePolicy(20), INTEL_POLL_MS.tradePolicy))
export const useOutages = () => useQuery<OutageData>(live(['intel', 'outages'], fetchInternetOutages, INTEL_POLL_MS.outages))
export const useEnergy = () => useQuery<EnergyData>(live(['intel', 'energy'], fetchEnergyData, INTEL_POLL_MS.energy))

// ── pure helpers (unit tested) ───────────────────────────────────────────────

export type Tone = 'positive' | 'negative' | 'caution' | 'neutral'

/** "just now", "42s ago", "3m ago", "2h ago" from a timestamp (ms). */
export function ago(ms: number | null | undefined, now: number): string {
  if (!ms) return ''
  const s = Math.max(0, Math.round((now - ms) / 1000))
  if (s < 5) return 'just now'
  if (s < 60) return `${s}s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ago`
  const h = Math.floor(m / 60)
  return h < 24 ? `${h}h ago` : `${Math.floor(h / 24)}d ago`
}

/** Data older than 3 poll intervals is stale (the feed has stopped updating). */
export function isStale(updatedAtMs: number | null | undefined, pollMs: number, now: number): boolean {
  return !!updatedAtMs && now - updatedAtMs > pollMs * 3
}

/** Radar status colour from the backend -> semantic tone. */
export function radarTone(color: string | undefined): Tone {
  switch (color) {
    case 'green': return 'positive'
    case 'red': return 'negative'
    case 'yellow':
    case 'orange': return 'caution'
    default: return 'neutral'
  }
}

/** Plain-language read of the overall radar signal (lead with the answer). */
export function regimeHeadline(r: Pick<MarketRadarData, 'overall_signal' | 'bullish_count' | 'total_signals'>): { title: string; tone: Tone } {
  const sig = (r.overall_signal || '').toUpperCase()
  const of = `${r.bullish_count} of ${r.total_signals} signals bullish`
  if (sig === 'INVEST') return { title: `Risk-on: ${of}`, tone: 'positive' }
  if (sig === 'CASH') return { title: `Risk-off: ${of}`, tone: 'negative' }
  if (sig === 'CAUTIOUS') return { title: `Mixed: ${of}`, tone: 'caution' }
  return { title: of, tone: 'neutral' }
}

/** Fear & Greed 0-100 -> band used for the dial colour and copy. */
export function fearGreedBand(v: number): { label: string; tone: Tone } {
  if (v < 25) return { label: 'Extreme fear', tone: 'negative' }
  if (v < 45) return { label: 'Fear', tone: 'caution' }
  if (v <= 55) return { label: 'Neutral', tone: 'neutral' }
  if (v <= 75) return { label: 'Greed', tone: 'positive' }
  return { label: 'Extreme greed', tone: 'positive' }
}

/** "+3.75%" / "-0.72%" -> number, else null. */
export function parsePct(s: string | undefined | null): number | null {
  if (!s) return null
  const n = Number(String(s).replace(/[%+,\s]/g, ''))
  return Number.isFinite(n) ? n : null
}

export const COMMODITY_GROUPS: { id: string; label: string }[] = [
  { id: 'macro', label: 'Volatility' },
  { id: 'commodities', label: 'Commodities' },
  { id: 'crypto', label: 'Crypto' },
  { id: 'forex', label: 'Currencies' },
]

/** Group quotes in display order; airlines belong to the infrastructure card. */
export function groupCommodities(rows: CommodityQuote[]): { id: string; label: string; rows: CommodityQuote[] }[] {
  return COMMODITY_GROUPS
    .map((g) => ({ ...g, rows: rows.filter((r) => (r.group || 'commodities') === g.id) }))
    .filter((g) => g.rows.length > 0)
}

/** Yes-probability 0-100 for a prediction market, from yes_price or outcomes. */
export function yesProbability(item: { yes_price?: number | null; outcomes?: { name: string; price: number }[] }): number | null {
  const p = item.yes_price ?? item.outcomes?.find((o) => /^yes$/i.test(o.name))?.price
  return p == null || !Number.isFinite(p) ? null : Math.round(p * 1000) / 10
}

/**
 * Outcomes to show for a prediction market. Binary yes/no -> the single "Yes"
 * probability. Multi-outcome markets (Fed decision, price ladders) have an
 * independent price per outcome, so the top `n` by probability are shown.
 */
export function marketOutcomes(
  item: { yes_price?: number | null; outcomes?: { name: string; price: number }[] },
  n = 2,
): { binary: boolean; rows: { name: string; pct: number }[] } {
  const yes = yesProbability(item)
  const outs = (item.outcomes ?? []).filter((o) => Number.isFinite(o.price))
  const isYesNo = outs.length === 2 && outs.every((o) => /^(yes|no)$/i.test(o.name))
  if (yes != null && (isYesNo || outs.length === 0)) return { binary: true, rows: [{ name: 'Yes', pct: yes }] }
  const rows = [...outs].sort((a, b) => b.price - a.price).slice(0, n).map((o) => ({ name: o.name, pct: Math.round(o.price * 1000) / 10 }))
  return { binary: false, rows }
}

/** "2026-10-01" -> "Oct 1, 2026" (UTC, so the date never shifts by timezone). */
export function fmtDay(iso: string | undefined | null): string {
  if (!iso) return ''
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric' })
}

/** Trade-policy category -> short human label. */
export function policyLabel(category: string | undefined): string {
  switch (category) {
    case 'tariff': return 'Tariff'
    case 'restriction': return 'Restriction'
    case 'sanction': case 'sanctions': return 'Sanctions'
    case 'agreement': return 'Agreement'
    default: return 'Trade news'
  }
}
