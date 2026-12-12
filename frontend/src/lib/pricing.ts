/**
 * Plans: single source for the pricing page (desktop + mobile), its metadata,
 * JSON-LD offers, llms files and the Copilot help articles.
 *
 * Every number here mirrors what the backend ENFORCES; a backend test
 * (backend/tests/test_pricing_parity.py) fails if they drift:
 * - AI limits: backend/app/services/ai_guard.py _TIER_DEFAULTS
 * - Watchlists: backend/app/services/marketwatch.py MAX_LISTS_PER_USER / MAX_ITEMS_PER_LIST
 * - Alerts / portfolios: api/alerts.py MAX_ALERTS_PER_USER, api/portfolios.py MAX_PORTFOLIOS_PER_USER
 * - Monte Carlo runs: services/backtesting/limits.py MAX_MC_SIMS
 * Only claim a Pro benefit that code gates; everything else is in both plans.
 */
export const PRO_MONTHLY = 29.99
export const PRO_YEARLY_TOTAL = 299
/** Free trial on the yearly plan, in days (configured on the Stripe yearly payment link). */
export const PRO_YEARLY_TRIAL_DAYS = 10

export const PLAN_LIMITS = {
  free: { aiRequestsPerDay: 20, aiRequestsPerMinute: 5, aiImagesPerDay: 5, voiceCharsPerDay: 3_000 },
  pro: { aiRequestsPerDay: 200, aiRequestsPerMinute: 15, aiImagesPerDay: 50, voiceCharsPerDay: 30_000 },
  /** Same on every plan. */
  shared: { watchlists: 10, symbolsPerWatchlist: 100, priceAlerts: 50, portfolios: 10, monteCarloRuns: 2_000 },
} as const

const n = (v: number) => v.toLocaleString('en-US')
const F = PLAN_LIMITS.free
const P = PLAN_LIMITS.pro
const S = PLAN_LIMITS.shared

/** One row of the plan comparison. `free`/`pro`: text value, or true/false for included/not. */
export interface PlanRow {
  feature: string
  detail?: string
  free: string | boolean
  pro: string | boolean
  /** Pro is better on this row (drives the highlight). */
  proEdge?: boolean
}

export const PLAN_GROUPS: { title: string; rows: PlanRow[] }[] = [
  {
    title: 'AI',
    rows: [
      { feature: 'AI requests', detail: 'Copilot, natural-language screener, SEC insights, AI analysis', free: `${n(F.aiRequestsPerDay)} / day`, pro: `${n(P.aiRequestsPerDay)} / day`, proEdge: true },
      { feature: 'Requests per minute', free: n(F.aiRequestsPerMinute), pro: n(P.aiRequestsPerMinute), proEdge: true },
      { feature: 'AI images', free: `${n(F.aiImagesPerDay)} / day`, pro: `${n(P.aiImagesPerDay)} / day`, proEdge: true },
      { feature: 'Voice mentor (CoinRealm)', free: `${n(F.voiceCharsPerDay)} chars / day`, pro: `${n(P.voiceCharsPerDay)} chars / day`, proEdge: true },
    ],
  },
  {
    title: 'Alerts',
    rows: [
      { feature: 'Price alerts', free: `${n(S.priceAlerts)}, in app`, pro: `${n(S.priceAlerts)}, in app + email`, proEdge: true },
      { feature: 'Watchlist alert emails', detail: 'Price moves and news for your watchlist', free: false, pro: true, proEdge: true },
    ],
  },
  {
    title: 'Research and tools',
    rows: [
      { feature: 'Markets dashboard and market intelligence', free: true, pro: true },
      { feature: 'Stock research, SEC filings and AI summaries', free: true, pro: true },
      { feature: 'Strategy backtester', detail: `Robustness checks and Monte Carlo up to ${n(S.monteCarloRuns)} runs`, free: true, pro: true },
      { feature: 'Screener, earnings, dividends, outlook', free: true, pro: true },
      { feature: 'Watchlists', free: `${n(S.watchlists)} × ${n(S.symbolsPerWatchlist)} symbols`, pro: `${n(S.watchlists)} × ${n(S.symbolsPerWatchlist)} symbols` },
      { feature: 'Portfolios and paper trading', free: `${n(S.portfolios)} portfolios`, pro: `${n(S.portfolios)} portfolios` },
      { feature: 'CoinRealm financial literacy game', free: 'Full game', pro: 'Full game' },
    ],
  },
]

/** Short plan summaries (cards, JSON-LD, llms, metadata). */
export const FREE_INCLUDED = [
  `${n(F.aiRequestsPerDay)} AI requests per day`,
  'Markets dashboard, research and SEC filings',
  'Strategy backtester with Monte Carlo',
  `${n(S.watchlists)} watchlists of ${n(S.symbolsPerWatchlist)} symbols, ${n(S.priceAlerts)} price alerts`,
  'Full CoinRealm game',
]

export const PRO_HIGHLIGHTS = [
  `${n(P.aiRequestsPerDay)} AI requests per day (10× Free)`,
  `${n(P.aiImagesPerDay)} AI images and ${n(P.voiceCharsPerDay)} voice characters per day`,
  'Email alerts for price alerts and your watchlist',
  'Everything in Free',
]

/** One-line plan summaries for metadata / JSON-LD / llms. */
export const FREE_SUMMARY = `Free: ${n(F.aiRequestsPerDay)} AI requests per day, markets dashboard, research and SEC filings, strategy backtester, ${n(S.watchlists)} watchlists of ${n(S.symbolsPerWatchlist)} symbols, ${n(S.priceAlerts)} price alerts, full CoinRealm game`
export const PRO_SUMMARY = `Pro: ${n(P.aiRequestsPerDay)} AI requests per day (10× Free), ${n(P.aiImagesPerDay)} AI images per day, more voice mentor time and email alerts`
