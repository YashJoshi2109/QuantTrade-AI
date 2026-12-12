import { describe, expect, it } from 'vitest'
import { MOBILE_DARK_DEFAULT_SCRIPT, shouldApplyServerTheme } from './themeChoice'

describe('shouldApplyServerTheme', () => {
  it('keeps the dark phone default when the account says light but the user never chose', () => {
    expect(shouldApplyServerTheme('light', 'dark', { isMobile: true, chosen: false })).toBe(false)
  })
  it('applies an explicit light choice on a phone', () => {
    expect(shouldApplyServerTheme('light', 'dark', { isMobile: true, chosen: true })).toBe(true)
  })
  it('desktop behaves as before (account wins)', () => {
    expect(shouldApplyServerTheme('light', 'dark', { isMobile: false, chosen: false })).toBe(true)
    expect(shouldApplyServerTheme('dark', 'light', { isMobile: false, chosen: false })).toBe(true)
  })
  it('dark from the account always applies; no-op when equal', () => {
    expect(shouldApplyServerTheme('dark', 'light', { isMobile: true, chosen: false })).toBe(true)
    expect(shouldApplyServerTheme('dark', 'dark', { isMobile: true, chosen: true })).toBe(false)
  })
})

describe('MOBILE_DARK_DEFAULT_SCRIPT', () => {
  const run = (stored: string | null, mobile: boolean) => {
    const store = new Map<string, string>(stored ? [['theme', stored]] : [])
    const localStorage = { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => void store.set(k, v) }
    const window = { matchMedia: () => ({ matches: mobile }) }
    new Function('localStorage', 'window', MOBILE_DARK_DEFAULT_SCRIPT)(localStorage, window)
    return store.get('theme') ?? null
  }
  it('stores dark for a first visit on a phone', () => expect(run(null, true)).toBe('dark'))
  it('leaves desktop on the light default', () => expect(run(null, false)).toBeNull())
  it('never overrides a stored choice', () => expect(run('light', true)).toBe('light'))
})
