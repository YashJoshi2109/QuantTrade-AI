import { readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

/**
 * Guards against chrome that silently renders transparent.
 *
 * `surface-base` (and the other surface colors) are mapped to rgba() CSS vars
 * in tailwind.config.js, so Tailwind cannot apply an opacity modifier to them:
 * `bg-surface-base/95` generates no CSS at all and the element ends up
 * see-through. Sticky headers, sheets and the bottom nav must use the opaque
 * `bg-chrome/NN` token instead (rgb(var(--surface-chrome) / <alpha-value>)).
 */
const SRC = path.resolve(__dirname, '..')
const FORBIDDEN = /\bbg-surface-base\/\d+/g

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name.startsWith('.')) continue
    const full = path.join(dir, name)
    if (statSync(full).isDirectory()) walk(full, out)
    else if (/\.(tsx?|jsx?|css)$/.test(name) && !/\.test\.tsx?$/.test(name)) out.push(full)
  }
  return out
}

describe('chrome tokens', () => {
  it('never uses an opacity modifier on bg-surface-base (it generates no CSS)', () => {
    const hits: string[] = []
    for (const file of walk(SRC)) {
      const lines = readFileSync(file, 'utf8').split('\n')
      lines.forEach((line, i) => {
        if (FORBIDDEN.test(line)) hits.push(`${path.relative(SRC, file)}:${i + 1}`)
        FORBIDDEN.lastIndex = 0
      })
    }
    expect(hits, `Use bg-chrome/NN instead of bg-surface-base/NN:\n${hits.join('\n')}`).toEqual([])
  })

  it('defines the chrome color with an alpha channel', () => {
    const config = readFileSync(path.resolve(SRC, '../tailwind.config.js'), 'utf8')
    expect(config).toMatch(/chrome:\s*'rgb\(var\(--surface-chrome\) \/ <alpha-value>\)'/)
    const css = readFileSync(path.resolve(SRC, 'app/globals.css'), 'utf8')
    // Both themes must define an opaque channel triplet.
    expect(css.match(/--surface-chrome:\s*\d+ \d+ \d+;/g)?.length).toBeGreaterThanOrEqual(2)
  })
})
