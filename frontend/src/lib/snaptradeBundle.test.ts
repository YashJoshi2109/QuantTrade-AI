import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name)
    if (statSync(p).isDirectory()) return sources(p)
    return /\.(ts|tsx)$/.test(name) && !/\.test\./.test(name) ? [p] : []
  })
}

describe('snaptrade-react bundle isolation', () => {
  it('is imported only through the dynamic import in SnapTradePortal', () => {
    const hits = sources(join(process.cwd(), 'src'))
      .map((f) => ({ f, text: readFileSync(f, 'utf8') }))
      .filter(({ text }) => text.includes('snaptrade-react'))
    expect(hits.map((h) => h.f.replace(process.cwd() + '/', ''))).toEqual(['src/components/linked/SnapTradePortal.tsx'])
    const portal = hits[0].text
    expect(portal).toMatch(/dynamic\(\(\) => import\('snaptrade-react'\)/)
    expect(portal).toMatch(/ssr: false/)
    expect(portal).not.toMatch(/^import .* from 'snaptrade-react'/m)
  })
})
