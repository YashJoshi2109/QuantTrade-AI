import type { StockInsights } from '../stockInsights'

const src = {
  id: 'sec:10-Q:2026-08-01', kind: 'filing', label: '10-Q filed 2026-08-01', form: '10-Q', filed: '2026-08-01',
  url: 'https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0000320193&type=10-Q', provider: 'SEC EDGAR (XBRL)',
}
const pt = (text: string) => ({ text, metric_ids: ['revenue:2026-Q3'], source_ids: [src.id], origin: 'ai' as const })
const locked = (id: string, title: string) => ({ id, title, status: 'locked', note: null, points: [] })

export const previewDoc = {
  schema_version: 1, symbol: 'EXM', company_name: 'Example Corp', status: 'ok', unavailable_reason: null, message: null,
  as_of: '2026-08-01',
  generator: { kind: 'ai', model: 'fake-model-1', generated_at: '2026-08-02T00:00:00+00:00', fallback_reason: null },
  access: { level: 'preview', locked_sections: ['growth', 'margins', 'cash_flow', 'balance_sheet', 'risks', 'events', 'watch'],
    message: 'Sign in with a free account to see growth, margins, and more.' },
  sections: [
    { id: 'summary', title: 'Summary', status: 'ok', note: null, points: [pt('Revenue was $109.42B in Q3 FY2026, up +16.4% from Q3 FY2025.')] },
    { id: 'changes', title: 'What changed in the latest filing', status: 'ok', note: null, points: [pt('Net margin was 24.7% in Q3 FY2026.')] },
    locked('growth', 'Growth'), locked('margins', 'Margins'), locked('cash_flow', 'Cash flow'),
    locked('balance_sheet', 'Balance sheet'), locked('risks', 'Key risks from the filing'),
    locked('events', 'Upcoming dates'), locked('watch', 'What to watch'),
  ],
  metrics: [{ id: 'revenue:2026-Q3', label: 'Revenue', display: '$109.42B', period: 'Q3 FY2026', source_id: src.id, basis: null }],
  sources: [src],
  disclaimer: 'Informational only, not investment advice.',
} as unknown as StockInsights

export const fullDoc = {
  ...previewDoc,
  generator: { kind: 'data', model: null, generated_at: null, fallback_reason: 'ai_limit' },
  access: { level: 'full', locked_sections: [], message: null },
  sections: previewDoc.sections.map((s) =>
    s.status === 'locked'
      ? { ...s, status: s.id === 'events' ? 'unavailable' : 'ok', note: s.id === 'events' ? 'No upcoming earnings or ex-dividend date is listed.' : null,
          points: s.id === 'events' ? [] : [{ text: `${s.title} point.`, metric_ids: [], source_ids: [], origin: 'data' }] }
      : s),
} as unknown as StockInsights

export const unavailableDoc = {
  schema_version: 1, symbol: 'SPY', company_name: 'SPDR', status: 'unavailable', unavailable_reason: 'not_company',
  message: 'Filing-based insights apply to operating companies.', as_of: null,
  generator: { kind: 'data', model: null, generated_at: null, fallback_reason: null },
  access: { level: 'preview', locked_sections: [], message: null },
  sections: previewDoc.sections.map((s) => ({ ...s, status: 'unavailable', points: [], note: null })),
  metrics: [], sources: [], disclaimer: 'Informational only, not investment advice.',
}
