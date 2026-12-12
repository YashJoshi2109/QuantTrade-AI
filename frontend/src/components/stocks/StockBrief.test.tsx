import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import fixture from '@/lib/__fixtures__/stockBriefNVDA.json'
import { parseBrief } from '@/lib/stockBrief'
import StockBrief from './StockBrief'

const brief = parseBrief(fixture)

describe('StockBrief (server-rendered)', () => {
  it('renders five cited bullets, the change line and the as-of / sources header', () => {
    const html = renderToStaticMarkup(<StockBrief symbol="NVDA" brief={brief} context="stocks" />)
    expect(html).toContain('NVDA AI summary')
    expect(html).toMatch(/AI summary · as of <time dateTime="2026-11-27T22:31:04\+00:00">Nov 27, 2026, 5:31 PM ET<\/time>/)
    expect((html.match(/data-topic="(happening|valuation|earnings|ownership|risks)"/g) || []).length).toBe(5)
    expect(html).toContain('What changed since yesterday: ')
    expect(html).toContain('7 sources')
    // chips: news + filing open the source, data facts jump to the panel on this page
    expect(html).toContain('href="https://www.tikr.com/blog/dan-ives')
    expect(html).toContain('href="https://www.sec.gov/Archives/edgar/data/1045810/')
    expect(html).toContain('data-citation="fund:NVDA" class=')
    expect(html).toContain('href="#stats"')
    expect(html).toContain('href="#s-ownership"')
    expect(html).toContain('rel="nofollow noopener"')
    expect(html).toContain('Not investment advice')
  })

  it('links data chips to the /stocks page from Research', () => {
    const html = renderToStaticMarkup(<StockBrief symbol="NVDA" brief={brief} context="research" compact />)
    expect(html).toContain('href="/stocks/NVDA#stats"')
    expect(html).not.toContain('href="#stats"')
  })

  it('shows an honest empty state when no brief passed the checks', () => {
    const html = renderToStaticMarkup(<StockBrief symbol="ZZZZ" brief={null} context="stocks" />)
    expect(html).toContain('data-testid="stock-brief-empty"')
    expect(html).toContain('No AI summary yet')
    expect(html).not.toContain('data-topic')
  })
})
