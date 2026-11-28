/**
 * Which probed services each route depends on, so the status pill only
 * escalates (full "Degraded" pill) when something the current page uses is
 * affected. An FMP quota running out should not alarm someone reading
 * /glossary; it should on /dividends, which is built from FMP data.
 *
 * Service ids are the ones returned by GET /api/v1/system/status.
 */
import { issueServices, type ServiceStatus, type SystemStatus } from '@/lib/systemStatus'

/** Every page needs the API server and the database. */
const CORE = ['api', 'postgres'] as const

const QUOTES = ['quote_pipeline', 'market_snapshot'] as const

/**
 * Longest-prefix match wins. `'*'` means every service (the /status page).
 * `childOnly`: match /prefix/<anything> but not /prefix itself.
 */
const ROUTE_DEPENDENCIES: { prefix: string; services: readonly string[] | '*'; childOnly?: boolean }[] = [
  { prefix: '/status', services: '*' },
  { prefix: '/admin', services: '*' },
  { prefix: '/markets', services: [...QUOTES] },
  { prefix: '/stocks', childOnly: true, services: [...QUOTES, 'fmp', 'sec_edgar'] },
  { prefix: '/research', services: [...QUOTES, 'fmp', 'finnhub', 'sec_edgar', 'forecast'] },
  { prefix: '/compare', services: [...QUOTES, 'fmp'] },
  { prefix: '/screener', services: [...QUOTES, 'fmp'] },
  { prefix: '/earnings', services: ['finnhub', 'fmp'] },
  { prefix: '/dividends', services: ['fmp'] },
  { prefix: '/outlook', services: [...QUOTES, 'public'] },
  { prefix: '/watchlist', services: [...QUOTES] },
  { prefix: '/portfolio', services: [...QUOTES] },
  { prefix: '/alerts', services: [...QUOTES] },
  { prefix: '/ideas-lab', services: [...QUOTES, 'forecast'] },
  { prefix: '/monitor', services: [...QUOTES, 'news_worker'] },
  { prefix: '/copilot', services: ['copilot_llm'] },
  { prefix: '/backtest', services: ['backtests', 'yahoo'] },
  { prefix: '/mlops', services: ['ml_gate', 'forecast'] },
  { prefix: '/auth', services: ['email'] },
  { prefix: '/settings', services: ['email'] },
]

/** Home dashboard: quotes + headlines. Exact match only. */
const HOME_DEPENDENCIES = [...QUOTES, 'news_worker']

/**
 * Service ids the route at `pathname` depends on (always includes core), or
 * `'*'` when every service matters. Content pages (/glossary, /about,
 * /methodology, /pricing, /legal, /help, /stocks index) only need core.
 */
export function routeDependencies(pathname: string | null | undefined): readonly string[] | '*' {
  const path = (pathname || '/').split('?')[0]
  if (path === '/') return [...CORE, ...HOME_DEPENDENCIES]
  let best: (typeof ROUTE_DEPENDENCIES)[number] | null = null
  for (const r of ROUTE_DEPENDENCIES) {
    const child = path.startsWith(`${r.prefix}/`)
    const match = r.childOnly ? child : child || path === r.prefix
    if (match && (!best || r.prefix.length > best.prefix.length)) best = r
  }
  if (!best) return [...CORE]
  return best.services === '*' ? '*' : [...CORE, ...best.services]
}

/** Degraded/down services that the current page depends on. */
export function relevantIssues(status: SystemStatus | undefined | null, pathname: string | null | undefined): ServiceStatus[] {
  const issues = issueServices(status)
  const deps = routeDependencies(pathname)
  if (deps === '*') return issues
  const set = new Set(deps)
  // A critical service that is fully down affects every page.
  return issues.filter((s) => set.has(s.id) || (s.critical && s.status === 'down'))
}

/**
 * True when the status control should render as the full, labelled pill
 * instead of the quiet dot: a dependency of this page is degraded or down, or
 * the status API itself is unreachable (an outage from the user's view).
 */
export function shouldEscalateStatus(
  status: SystemStatus | undefined | null,
  unreachable: boolean,
  pathname: string | null | undefined,
): boolean {
  if (!status) return unreachable
  return relevantIssues(status, pathname).length > 0
}
