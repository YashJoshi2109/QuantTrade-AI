/**
 * AI stock brief: shared types + helpers for the /stocks/{SYMBOL} page (server
 * rendered) and the Research page card (desktop + mobile).
 *
 * Backend: GET /api/v1/briefs/{symbol} (backend/app/api/briefs.py). A brief is
 * generated nightly from the copilot context pack and is only published when
 * every citation is one of the facts it was given and every figure matches a
 * cited fact (backend/app/services/stock_briefs.py). Anything that does not
 * parse here is treated as "no brief": the UI never renders a half-valid one.
 */
import { stockPath } from '@/lib/stockPage/symbol'
import { parseInsights, type StockInsights } from '@/lib/stockInsights'

export type BriefTopic = 'happening' | 'valuation' | 'earnings' | 'ownership' | 'risks'

export interface BriefCitation {
  id: string
  kind: string
  label: string
  source?: string
  as_of?: string | null
  url?: string
  publisher?: string
  filing_type?: string
  section?: string
  period?: string
  snippet?: string
}

export interface BriefItem {
  text: string
  citations: BriefCitation[]
}

export interface BriefBullet extends BriefItem {
  topic: BriefTopic
  label: string
}

export interface StockBrief {
  status: 'ok'
  symbol: string
  as_of: string
  published_at?: string | null
  model?: string
  bullets: BriefBullet[]
  changed: BriefItem | null
  sources: BriefCitation[]
  disclaimer?: string
}

export const TOPIC_ORDER: readonly BriefTopic[] = ['happening', 'valuation', 'earnings', 'ownership', 'risks']
const TOPIC_LABEL: Record<BriefTopic, string> = {
  happening: "What's happening",
  valuation: 'Valuation',
  earnings: 'Earnings',
  ownership: 'Insiders & institutions',
  risks: 'Risks',
}

const isStr = (v: unknown): v is string => typeof v === 'string' && v.trim() !== ''
const safeUrl = (v: unknown): string | undefined =>
  typeof v === 'string' && /^https?:\/\//i.test(v) ? v : undefined

function parseCitation(raw: unknown): BriefCitation | null {
  if (!raw || typeof raw !== 'object') return null
  const c = raw as Record<string, unknown>
  if (!isStr(c.id) || !isStr(c.kind)) return null
  const opt = (k: string) => (isStr(c[k]) ? (c[k] as string) : undefined)
  return {
    id: c.id,
    kind: c.kind,
    label: isStr(c.label) ? c.label : c.id,
    source: opt('source'),
    as_of: opt('as_of') ?? null,
    url: safeUrl(c.url),
    publisher: opt('publisher'),
    filing_type: opt('filing_type'),
    section: opt('section'),
    period: opt('period'),
    snippet: opt('snippet'),
  }
}

function parseItem(raw: unknown): BriefItem | null {
  if (!raw || typeof raw !== 'object') return null
  const r = raw as Record<string, unknown>
  if (!isStr(r.text)) return null
  const citations = Array.isArray(r.citations)
    ? r.citations.map(parseCitation).filter((c): c is BriefCitation => c !== null)
    : []
  return { text: r.text.trim(), citations }
}

/** Validate a backend payload. Returns null for "none", errors and malformed bodies. */
export function parseBrief(body: unknown): StockBrief | null {
  if (!body || typeof body !== 'object') return null
  const b = body as Record<string, unknown>
  if (b.status !== 'ok' || !isStr(b.symbol) || !isStr(b.as_of) || Number.isNaN(Date.parse(b.as_of))) return null
  if (!Array.isArray(b.bullets)) return null
  const byTopic = new Map<BriefTopic, BriefBullet>()
  for (const raw of b.bullets) {
    const item = parseItem(raw)
    const topic = (raw as Record<string, unknown>)?.topic as BriefTopic
    if (!item || !TOPIC_ORDER.includes(topic)) continue
    byTopic.set(topic, { ...item, topic, label: TOPIC_LABEL[topic] })
  }
  const bullets = TOPIC_ORDER.map((t) => byTopic.get(t)).filter((x): x is BriefBullet => !!x)
  if (bullets.length === 0) return null
  const sources = Array.isArray(b.sources)
    ? b.sources.map(parseCitation).filter((c): c is BriefCitation => c !== null)
    : []
  return {
    status: 'ok',
    symbol: b.symbol.toUpperCase(),
    as_of: b.as_of,
    published_at: isStr(b.published_at) ? b.published_at : null,
    model: isStr(b.model) ? b.model : undefined,
    bullets,
    changed: parseItem(b.changed),
    sources,
    disclaimer: isStr(b.disclaimer) ? b.disclaimer : undefined,
  }
}

/** Where a data-panel citation lives on the /stocks page (section ids from lib/stockPage/content). */
const PANEL_ANCHOR: Record<string, string> = {
  quote: 's-price',
  fundamentals: 'stats',
  statement: 's-earnings',
  technicals: 's-technicals',
  forecast: 's-outlook',
  public_data: 's-ownership',
  computed: 's-price',
}

export type BriefLinkContext = 'stocks' | 'research'

/**
 * Link for a citation chip: news / filing citations open their source; data
 * citations jump to the matching data panel (same page on /stocks, the public
 * /stocks page from Research).
 */
export function citationHref(c: BriefCitation, symbol: string, ctx: BriefLinkContext): string | null {
  if (c.url) return c.url
  const anchor = PANEL_ANCHOR[c.kind]
  if (!anchor) return null
  if (ctx === 'stocks') return `#${anchor}`
  const path = stockPath(symbol)
  return path ? `${path}#${anchor}` : null
}

export function isExternal(href: string): boolean {
  return /^https?:\/\//i.test(href)
}

const KIND_SHORT: Record<string, string> = {
  quote: 'Quote',
  fundamentals: 'Key stats',
  statement: 'Financials',
  technicals: 'Technicals',
  forecast: 'Forecast',
  news: 'News',
  filing: 'Filing',
  public_data: 'SEC data',
  computed: 'Change',
}

/** Short chip text: "News · Reuters", "Filing · 10-K Item 1A", "Financials · Q3 FY2026". */
export function citationChipLabel(c: BriefCitation): string {
  const kind = KIND_SHORT[c.kind] ?? 'Source'
  if (c.kind === 'news') return c.publisher ? `${kind} · ${c.publisher}` : kind
  if (c.kind === 'filing') return [kind, [c.filing_type, c.section].filter(Boolean).join(' ')].filter(Boolean).join(' · ')
  if (c.kind === 'statement' && c.period) return `${kind} · ${c.period}`
  if (c.kind === 'public_data') return /13f/i.test(c.id) ? 'SEC 13F' : /insider/i.test(c.id) ? 'SEC Form 4' : kind
  return kind
}

/** Tooltip / accessible description for a chip. */
export function citationTitle(c: BriefCitation): string {
  return [c.label, c.snippet, c.as_of ? `as of ${c.as_of}` : null].filter(Boolean).join(' · ')
}

/** "Nov 27, 2026, 5:30 PM ET" (the time the context pack was built). */
export function briefAsOfLabel(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return `${d.toLocaleString('en-US', {
    timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit',
  })} ET`
}

/** Distinct sources, in first-cited order (the "sources" list under the brief). */
export function briefSources(b: StockBrief): BriefCitation[] {
  const seen = new Map<string, BriefCitation>()
  for (const item of [...b.bullets, ...(b.changed ? [b.changed] : [])]) {
    for (const c of item.citations) if (!seen.has(c.id)) seen.set(c.id, c)
  }
  for (const c of b.sources) if (!seen.has(c.id)) seen.set(c.id, c)
  return Array.from(seen.values())
}

export const BRIEF_EMPTY_TEXT =
  'No AI summary yet. Summaries are written nightly after the US close from the data on this page, and one is only published when every figure in it matches a cited source.'

const BRIEF_GROUNDING = 'A summary is only published when every figure in it matches a cited source.'

/**
 * Empty-state copy from the API's ``pipeline`` block: when the next nightly run
 * is, or that summaries are paused. Older responses without it fall back to
 * BRIEF_EMPTY_TEXT.
 */
export function briefEmptyText(body: unknown): string {
  const p = (body as { pipeline?: { enabled?: unknown; next_run_at?: unknown } } | null)?.pipeline
  if (!p || typeof p !== 'object') return BRIEF_EMPTY_TEXT
  if (p.enabled !== true) return `AI summaries are paused right now, so there is none for this stock yet. ${BRIEF_GROUNDING}`
  const at = typeof p.next_run_at === 'string' ? new Date(p.next_run_at) : null
  if (!at || Number.isNaN(at.getTime())) return BRIEF_EMPTY_TEXT
  // An explicit date, never "today": /stocks pages are cached/ISR, so relative words go stale.
  const et = (o: Intl.DateTimeFormatOptions) => at.toLocaleString('en-US', { timeZone: 'America/New_York', ...o })
  const when = `${et({ weekday: 'long', month: 'short', day: 'numeric' })} at ${et({ hour: 'numeric', minute: '2-digit' })} ET`
  return `No AI summary yet. The next nightly run is ${when}, after the US close; busy tickers are written first, so it can take a few nights to reach every stock. ${BRIEF_GROUNDING}`
}

/** The signed-out filing-insights preview that rides on the brief response (null when absent or invalid). */
export function parseBriefInsights(body: unknown): StockInsights | null {
  const ins = (body as { insights?: unknown } | null)?.insights
  const doc = parseInsights(ins)
  return doc && doc.status === 'ok' ? doc : null
}

const API_URL = process.env.NEXT_PUBLIC_API_URL || ''

/** Client fetch (Research page). Server pages load it in lib/stockPage/data. */
export async function fetchBrief(symbol: string, signal?: AbortSignal): Promise<StockBrief | null> {
  return (await fetchBriefState(symbol, signal)).brief
}

/** The brief plus the empty-state copy (next run / paused) when there is none. */
export async function fetchBriefState(symbol: string, signal?: AbortSignal): Promise<{ brief: StockBrief | null; emptyText: string; insights: StockInsights | null }> {
  const res = await fetch(`${API_URL}/api/v1/briefs/${encodeURIComponent(symbol)}`, { signal })
  if (!res.ok) return { brief: null, emptyText: BRIEF_EMPTY_TEXT, insights: null }
  const body = await res.json().catch(() => null)
  return { brief: parseBrief(body), emptyText: briefEmptyText(body), insights: parseBriefInsights(body) }
}
