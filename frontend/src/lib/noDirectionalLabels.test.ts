import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const root = join(__dirname, '..')

describe('technical surfaces stay descriptive (informational only)', () => {
  for (const f of ['components/TechnicalAnalysisGauge.tsx', 'lib/researchTechnicals.ts', 'components/research/TechnicalCards.tsx', 'components/research/AiInsightsPanel.tsx']) {
    it(`${f} has no buy / sell / bullish / bearish labels`, () => {
      const code = readFileSync(join(root, f), 'utf8').replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, '')
      expect(code).not.toMatch(/['">]\s*(?:Strong\s+)?(?:Buy|Sell|Bullish|Bearish)\b/)
    })
  }

  it('the model-backed Bullish/Bearish route is gone', () => {
    expect(existsSync(join(root, 'app/api/ai-analysis/route.ts'))).toBe(false)
  })

  it('the gauge carries the rules-based caption', () => {
    expect(readFileSync(join(root, 'components/TechnicalAnalysisGauge.tsx'), 'utf8')).toContain(
      'Rules-based indicators. Informational only, not investment advice.')
  })
})
