import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { fullDoc, previewDoc, unavailableDoc } from '@/lib/__fixtures__/stockInsightsEXM'
import { parseInsights } from '@/lib/stockInsights'
import StockBrief from '@/components/stocks/StockBrief'
import { InsightsError, InsightsSkeleton, InsightsView } from './InsightsView'

const doc = (x: unknown) => parseInsights(JSON.parse(JSON.stringify(x)))!

describe('InsightsView', () => {
  it('renders sections as labelled headings with lists, an AI label, as-of and sources', () => {
    const html = renderToStaticMarkup(<InsightsView doc={doc(previewDoc)} headingLevel="h3" />)
    expect(html).toContain('<h3')
    expect(html).toContain('<h4')
    expect(html).toContain('aria-labelledby')
    expect(html).toContain('AI-generated')
    expect(html).toContain('Latest filing:')
    expect(html).toContain('Aug 1, 2026')
    expect(html).toContain('10-Q, filed Aug 1, 2026')
    expect(html).toContain('Revenue was $109.42B in Q3 FY2026')
    expect(html).toContain('Sources (1)')
    expect(html).toContain('Informational only')
  })

  it('explains locked sections for signed-out visitors and links to sign in', () => {
    const html = renderToStaticMarkup(<InsightsView doc={doc(previewDoc)} returnTo="/research?symbol=EXM" />)
    expect(html).toContain('data-testid="insights-locked"')
    expect(html).toContain('Sections for signed-in users')
    expect(html).toContain('href="/auth?redirect=')
    expect(html).toContain('Growth')
    expect(html).not.toContain('data-section="growth"')   // locked sections show only a title chip
  })

  it('signed-in document shows every section, labels the fallback and notes empty sections honestly', () => {
    const html = renderToStaticMarkup(<InsightsView doc={doc(fullDoc)} />)
    expect(html).toContain('Generated from filing data')
    expect(html).toContain('AI limit')
    expect(html).toContain('data-section="growth"')
    expect(html).toContain('No upcoming earnings or ex-dividend date is listed.')
    expect(html).not.toContain('insights-locked')
  })

  it('shows an honest unavailable state, no section scaffolding', () => {
    const html = renderToStaticMarkup(<InsightsView doc={doc(unavailableDoc)} />)
    expect(html).toContain('data-testid="insights-unavailable"')
    expect(html).toContain('operating companies')
    expect(html).not.toContain('data-section')
    expect(html).not.toContain('AI-generated')
  })

  it('preview mode (only) hides the locked notice', () => {
    const html = renderToStaticMarkup(<InsightsView doc={doc(previewDoc)} only={['summary', 'changes']} />)
    expect(html).not.toContain('insights-locked')
    expect(html).toContain('data-section="summary"')
  })

  it('loading state announces itself; error state is an alert with a retry button', () => {
    const l = renderToStaticMarkup(<InsightsSkeleton />)
    expect(l).toContain('role="status"')
    expect(l).toContain('Loading filing insights')
    const e = renderToStaticMarkup(<InsightsError message="Nope" onRetry={() => {}} />)
    expect(e).toContain('role="alert"')
    expect(e).toContain('Try again')
  })
})

describe('StockBrief fallback to insights', () => {
  it('shows the filing preview instead of the empty card when no brief is published', () => {
    const html = renderToStaticMarkup(<StockBrief symbol="EXM" brief={null} insights={doc(previewDoc)} context="stocks" />)
    expect(html).toContain('data-testid="stock-brief-insights"')
    expect(html).toContain('Revenue was $109.42B')
    expect(html).toContain('<h2')
    expect(html).not.toContain('stock-brief-empty')
  })

  it('keeps the empty state when there is no brief and no insights', () => {
    const html = renderToStaticMarkup(<StockBrief symbol="EXM" brief={null} insights={null} context="stocks" />)
    expect(html).toContain('stock-brief-empty')
  })
})
