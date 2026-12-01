/**
 * Filing-based stock insights: one structured document per symbol, the same
 * shape for every symbol and visitor (backend/app/services/stock_insights,
 * docs/ai-insights-design.md). Served by
 *   GET /api/v1/research/{symbol}/ai-insights   (full when signed in, preview when not)
 *   GET /api/v1/briefs/{symbol}  -> .insights    (public preview, may be null)
 *
 * Everything that does not parse is treated as "no document"; the UI never
 * renders a half-valid one.
 */

export const SECTION_IDS = [
  'summary', 'changes', 'growth', 'margins', 'cash_flow', 'balance_sheet', 'risks', 'events', 'watch',
] as const
export type SectionId = (typeof SECTION_IDS)[number]

export interface InsightMetric {
  id: string
  label: string
  display: string
  period: string
  source_id: string
  basis: string | null
}

export interface InsightSource {
  id: string
  kind: string
  label: string
  form: string | null
  filed: string | null
  url: string | null
  provider: string | null
}

export interface InsightPoint {
  text: string
  metric_ids: string[]
  source_ids: string[]
  origin: 'ai' | 'data'
}

export interface InsightSection {
  id: SectionId
  title: string
  status: 'ok' | 'unavailable' | 'locked'
  note: string | null
  points: InsightPoint[]
}

export interface InsightsGenerator {
  kind: 'ai' | 'data'
  model: string | null
  generated_at: string | null
  fallback_reason: string | null
}

export interface StockInsights {
  symbol: string
  company_name: string
  status: 'ok' | 'unavailable'
  unavailable_reason: string | null
  message: string | null
  as_of: string | null
  generator: InsightsGenerator
  access: { level: 'full' | 'preview'; locked_sections: SectionId[]; message: string | null }
  sections: InsightSection[]
  metrics: InsightMetric[]
  sources: InsightSource[]
  disclaimer: string
}

const isStr = (v: unknown): v is string => typeof v === 'string' && v.trim() !== ''
const strOrNull = (v: unknown): string | null => (isStr(v) ? v : null)
const strList = (v: unknown): string[] => (Array.isArray(v) ? v.filter(isStr) : [])
const safeUrl = (v: unknown): string | null => (typeof v === 'string' && /^https?:\/\//i.test(v) ? v : null)

export const INSIGHTS_DISCLAIMER =
  'Informational only, not investment advice. Figures come from the SEC filings and data providers listed under sources; check them before relying on them.'

function parseSection(raw: unknown): InsightSection | null {
  if (!raw || typeof raw !== 'object') return null
  const s = raw as Record<string, unknown>
  if (!SECTION_IDS.includes(s.id as SectionId) || !isStr(s.title)) return null
  const status = s.status === 'ok' || s.status === 'locked' ? s.status : 'unavailable'
  const points: InsightPoint[] = []
  for (const p of Array.isArray(s.points) ? s.points : []) {
    if (!p || typeof p !== 'object' || !isStr((p as Record<string, unknown>).text)) continue
    const r = p as Record<string, unknown>
    points.push({
      text: (r.text as string).trim(),
      metric_ids: strList(r.metric_ids),
      source_ids: strList(r.source_ids),
      origin: r.origin === 'ai' ? 'ai' : 'data',
    })
  }
  return { id: s.id as SectionId, title: s.title, status: status === 'ok' && points.length === 0 ? 'unavailable' : status, note: strOrNull(s.note), points }
}

/** Validate a backend payload; null when it is not a usable document. */
export function parseInsights(body: unknown): StockInsights | null {
  if (!body || typeof body !== 'object') return null
  const b = body as Record<string, unknown>
  if (!isStr(b.symbol) || (b.status !== 'ok' && b.status !== 'unavailable') || !Array.isArray(b.sections)) return null
  const byId = new Map<SectionId, InsightSection>()
  for (const raw of b.sections) {
    const s = parseSection(raw)
    if (s) byId.set(s.id, s)
  }
  const sections = SECTION_IDS.map((id) => byId.get(id)).filter((s): s is InsightSection => !!s)
  if (sections.length === 0) return null
  const g = (b.generator && typeof b.generator === 'object' ? b.generator : {}) as Record<string, unknown>
  const a = (b.access && typeof b.access === 'object' ? b.access : {}) as Record<string, unknown>
  const metrics: InsightMetric[] = []
  for (const m of Array.isArray(b.metrics) ? b.metrics : []) {
    const r = m as Record<string, unknown>
    if (r && isStr(r.id) && isStr(r.display) && isStr(r.period)) {
      metrics.push({ id: r.id, label: isStr(r.label) ? r.label : r.id, display: r.display, period: r.period,
        source_id: isStr(r.source_id) ? r.source_id : '', basis: strOrNull(r.basis) })
    }
  }
  const sources: InsightSource[] = []
  for (const x of Array.isArray(b.sources) ? b.sources : []) {
    const r = x as Record<string, unknown>
    if (r && isStr(r.id) && isStr(r.label)) {
      sources.push({ id: r.id, kind: isStr(r.kind) ? r.kind : 'filing', label: r.label, form: strOrNull(r.form),
        filed: strOrNull(r.filed), url: safeUrl(r.url), provider: strOrNull(r.provider) })
    }
  }
  return {
    symbol: b.symbol.toUpperCase(),
    company_name: isStr(b.company_name) ? b.company_name : b.symbol.toUpperCase(),
    status: b.status,
    unavailable_reason: strOrNull(b.unavailable_reason),
    message: strOrNull(b.message),
    as_of: strOrNull(b.as_of),
    generator: {
      kind: g.kind === 'ai' ? 'ai' : 'data',
      model: strOrNull(g.model),
      generated_at: strOrNull(g.generated_at),
      fallback_reason: strOrNull(g.fallback_reason),
    },
    access: {
      level: a.level === 'full' ? 'full' : 'preview',
      locked_sections: strList(a.locked_sections).filter((x): x is SectionId => SECTION_IDS.includes(x as SectionId)),
      message: strOrNull(a.message),
    },
    sections,
    metrics,
    sources,
    disclaimer: isStr(b.disclaimer) ? b.disclaimer : INSIGHTS_DISCLAIMER,
  }
}

/** "Aug 1, 2026" from an ISO date (date-only strings are not shifted by the viewer's time zone). */
export function insightsDateLabel(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = /^\d{4}-\d{2}-\d{2}$/.test(iso) ? new Date(`${iso}T12:00:00Z`) : new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })
}

/** Why a deterministic document is shown instead of a model-written one. */
const FALLBACK_NOTE: Record<string, string> = {
  signed_out: 'Built directly from the filing data. Sign in to get the full AI-written analysis.',
  ai_limit: 'Built directly from the filing data because the AI limit for your account was reached.',
  not_verified: 'Built directly from the filing data. Verify your email to get the AI-written analysis.',
  model_unavailable: 'Built directly from the filing data because the AI model is unavailable right now.',
  model_error: 'Built directly from the filing data because the AI model did not respond.',
  invalid_output: 'Built directly from the filing data because the AI output did not pass our figure checks.',
}

/** Friendly model name for the "Written by" note; unknown ids are not shown raw. */
export function modelDisplayName(id: string | null | undefined): string | null {
  if (!id) return null
  const m = id.toLowerCase()
  const family = m.includes('opus') ? 'Opus' : m.includes('sonnet') ? 'Sonnet' : m.includes('haiku') ? 'Haiku' : m.includes('nova') ? 'Nova' : null
  if (!family) return null
  const ver = id.match(/(?:opus|sonnet|haiku)[-_]?(\d+)(?:[-_.](\d))?(?![\d])/i)
  const v = ver ? `${ver[1]}${ver[2] && ver[2].length === 1 && ver[1].length === 1 ? `.${ver[2]}` : ''}` : ''
  return `Claude ${family}${v ? ` ${v}` : ''}`.replace('Claude Nova', 'Amazon Nova')
}

export function generatorLabel(g: InsightsGenerator): { badge: string; note: string | null } {
  if (g.kind === 'ai') {
    const name = modelDisplayName(g.model)
    return { badge: 'AI-generated', note: name ? `Written by ${name} and checked against the filing data.` : 'Written by an AI model and checked against the filing data.' }
  }
  return { badge: 'Generated from filing data', note: (g.fallback_reason && FALLBACK_NOTE[g.fallback_reason]) || null }
}

export function sourceById(doc: StockInsights): Map<string, InsightSource> {
  return new Map(doc.sources.map((s) => [s.id, s]))
}

export function metricsById(doc: StockInsights): Map<string, InsightMetric> {
  return new Map(doc.metrics.map((m) => [m.id, m]))
}

const API_URL = process.env.NEXT_PUBLIC_API_URL || ''

export class InsightsFetchError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

/** Research endpoint (client). Sends the session so a signed-in user gets every section. */
export async function fetchInsights(symbol: string, signal?: AbortSignal): Promise<StockInsights> {
  const { getAuthHeaders } = await import('@/lib/auth')
  const res = await fetch(`${API_URL}/api/v1/research/${encodeURIComponent(symbol)}/ai-insights`, {
    credentials: 'include',
    headers: getAuthHeaders(),
    signal,
  })
  const body = await res.json().catch(() => null)
  if (!res.ok) {
    const detail = body && typeof body.detail === 'string' ? body.detail : 'Insights are unavailable right now.'
    throw new InsightsFetchError(res.status, detail)
  }
  const doc = parseInsights(body)
  if (!doc) throw new InsightsFetchError(res.status, 'Insights are unavailable right now.')
  return doc
}
