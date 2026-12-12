import { describe, expect, it } from 'vitest'
import { fullDoc, previewDoc, unavailableDoc } from './__fixtures__/stockInsightsEXM'
import { generatorLabel, insightsDateLabel, modelDisplayName, parseInsights, SECTION_IDS } from './stockInsights'
import { parseBriefInsights } from './stockBrief'

const clone = <T,>(x: T): T => JSON.parse(JSON.stringify(x))

describe('parseInsights', () => {
  it('keeps the fixed section order and every locked section', () => {
    const d = parseInsights(clone(previewDoc))!
    expect(d.sections.map((s) => s.id)).toEqual([...SECTION_IDS])
    expect(d.sections.filter((s) => s.status === 'locked')).toHaveLength(7)
    expect(d.access.level).toBe('preview')
  })

  it('rejects non-documents', () => {
    for (const bad of [null, 'x', {}, { symbol: 'A', status: 'ok' }, { symbol: 'A', status: 'ok', sections: [] }, { symbol: 'A', status: 'weird', sections: [{}] }]) {
      expect(parseInsights(bad)).toBeNull()
    }
  })

  it('drops malformed points and downgrades an ok section with none', () => {
    const raw = clone(previewDoc) as any
    raw.sections[0].points = [{ text: '  ' }, { nope: 1 }, { text: 'Kept.' }]
    raw.sections[1].points = [{ text: '' }]
    const d = parseInsights(raw)!
    expect(d.sections[0].points.map((p) => p.text)).toEqual(['Kept.'])
    expect(d.sections[1].status).toBe('unavailable')
  })

  it('only keeps http(s) source urls', () => {
    const raw = clone(previewDoc) as any
    raw.sources[0].url = 'javascript:alert(1)'
    expect(parseInsights(raw)!.sources[0].url).toBeNull()
  })

  it('parses an unavailable document', () => {
    const d = parseInsights(clone(unavailableDoc))!
    expect(d.status).toBe('unavailable')
    expect(d.message).toContain('operating companies')
  })
})

describe('helpers', () => {
  it('labels AI vs data documents and explains the fallback', () => {
    expect(generatorLabel(previewDoc.generator).badge).toBe('AI-generated')
    const g = generatorLabel(fullDoc.generator)
    expect(g.badge).toBe('Generated from filing data')
    expect(g.note).toContain('AI limit')
  })

  it('formats date-only strings without a time-zone shift', () => {
    expect(insightsDateLabel('2026-08-01')).toBe('Aug 1, 2026')
    expect(insightsDateLabel(null)).toBe('')
    expect(insightsDateLabel('garbage')).toBe('')
  })

  it('reads the preview that rides on the brief response, only when usable', () => {
    expect(parseBriefInsights({ status: 'none', insights: clone(previewDoc) })?.symbol).toBe('EXM')
    expect(parseBriefInsights({ status: 'none', insights: null })).toBeNull()
    expect(parseBriefInsights({ status: 'none', insights: clone(unavailableDoc) })).toBeNull()
    expect(parseBriefInsights({ status: 'none' })).toBeNull()
  })
})

describe('modelDisplayName', () => {
  it('shows a friendly name and never a raw id', () => {
    expect(modelDisplayName('claude-haiku-4-5-20251001')).toBe('Claude Haiku 4.5')
    expect(modelDisplayName('claude-sonnet-5-5')).toBe('Claude Sonnet 5.5')
    expect(modelDisplayName('us.anthropic.claude-sonnet-4-6-v1:0')).toContain('Claude Sonnet')
    expect(modelDisplayName('weird-model-xyz')).toBeNull()
    expect(modelDisplayName(null)).toBeNull()
    expect(generatorLabel({ kind: 'ai', model: 'weird-model-xyz', generated_at: null, fallback_reason: null }).note).not.toContain('weird')
  })
})
