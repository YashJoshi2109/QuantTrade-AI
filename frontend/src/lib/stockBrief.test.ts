import { describe, expect, it } from 'vitest'
import fixture from './__fixtures__/stockBriefNVDA.json'
import { BRIEF_EMPTY_TEXT, briefEmptyText, briefAsOfLabel, briefSources, citationChipLabel, citationHref, parseBrief, type BriefCitation } from './stockBrief'

const clone = () => JSON.parse(JSON.stringify(fixture))

describe('parseBrief', () => {
  it('accepts a published brief and keeps topic order', () => {
    const b = parseBrief(fixture)
    expect(b).not.toBeNull()
    expect(b!.bullets.map((x) => x.topic)).toEqual(['happening', 'valuation', 'earnings', 'ownership', 'risks'])
    expect(b!.bullets[0].label).toBe("What's happening")
    expect(b!.changed?.citations[0].kind).toBe('computed')
  })

  it('treats none / errors / malformed bodies as no brief', () => {
    expect(parseBrief({ status: 'none', symbol: 'NVDA' })).toBeNull()
    expect(parseBrief(null)).toBeNull()
    expect(parseBrief({ ...clone(), as_of: 'yesterday' })).toBeNull()
    expect(parseBrief({ ...clone(), bullets: [] })).toBeNull()
    expect(parseBrief({ ...clone(), bullets: [{ topic: 'astrology', text: 'x', citations: [] }] })).toBeNull()
  })

  it('drops unsafe links and malformed citations', () => {
    const raw = clone()
    raw.bullets[0].citations.push({ id: 'news:9', kind: 'news', label: 'x', url: 'javascript:alert(1)' }, { kind: 'news' })
    const b = parseBrief(raw)!
    const cites = b.bullets[0].citations
    expect(cites).toHaveLength(3)
    expect(cites[2].url).toBeUndefined()
  })
})

describe('citation links', () => {
  const c = (kind: string, extra: Partial<BriefCitation> = {}): BriefCitation => ({ id: `${kind}:X`, kind, label: kind, ...extra })

  it('opens news and filings at their source', () => {
    expect(citationHref(c('news', { url: 'https://news.example/a' }), 'NVDA', 'stocks')).toBe('https://news.example/a')
    expect(citationHref(c('filing', { url: 'https://www.sec.gov/x' }), 'NVDA', 'research')).toBe('https://www.sec.gov/x')
  })

  it('jumps to the data panel on /stocks, and to the /stocks page from Research', () => {
    expect(citationHref(c('fundamentals'), 'NVDA', 'stocks')).toBe('#stats')
    expect(citationHref(c('statement'), 'NVDA', 'stocks')).toBe('#s-earnings')
    expect(citationHref(c('public_data'), 'BRK.B', 'research')).toBe('/stocks/BRK-B#s-ownership')
    expect(citationHref(c('mystery'), 'NVDA', 'stocks')).toBeNull()
  })

  it('labels chips by source type', () => {
    expect(citationChipLabel(c('news', { publisher: 'Reuters' }))).toBe('News · Reuters')
    expect(citationChipLabel(c('filing', { filing_type: '10-K', section: 'Item 1A' }))).toBe('Filing · 10-K Item 1A')
    expect(citationChipLabel({ id: 'pub:13f:NVDA:2026-09-30', kind: 'public_data', label: '' })).toBe('SEC 13F')
    expect(citationChipLabel({ id: 'pub:insiders:NVDA', kind: 'public_data', label: '' })).toBe('SEC Form 4')
  })
})

describe('formatting', () => {
  it('shows the as-of time in New York time', () => {
    expect(briefAsOfLabel('2026-11-27T22:31:04+00:00')).toBe('Nov 27, 2026, 5:31 PM ET')
    expect(briefAsOfLabel('nope')).toBe('')
  })

  it('lists each cited source once, in order', () => {
    const b = parseBrief(fixture)!
    const ids = briefSources(b).map((s) => s.id)
    expect(ids[0]).toBe('quote:NVDA')
    expect(new Set(ids).size).toBe(ids.length)
    expect(ids).toContain('calc:brief_delta:NVDA:1a2b3c4d')
  })
})


describe('briefEmptyText', () => {
  const now = new Date('2026-11-28T04:00:00Z') // Fri 11 PM ET
  it('names the next run in ET when the pipeline is on', () => {
    const t = briefEmptyText({ status: 'none', pipeline: { enabled: true, next_run_at: '2026-11-30T22:30:00+00:00' } }, now)
    expect(t).toContain('The next nightly run is Monday at 5:30 PM ET')
  })
  it('says today when the run is later the same ET day', () => {
    const t = briefEmptyText({ pipeline: { enabled: true, next_run_at: '2026-11-30T22:30:00Z' } }, new Date('2026-11-30T15:00:00Z'))
    expect(t).toContain('today at 5:30 PM ET')
  })
  it('says paused instead of promising a nightly summary when off', () => {
    expect(briefEmptyText({ pipeline: { enabled: false, next_run_at: null } }, now)).toMatch(/^AI summaries are paused/)
  })
  it('falls back for older responses', () => {
    expect(briefEmptyText({ status: 'none' }, now)).toBe(BRIEF_EMPTY_TEXT)
  })
})
