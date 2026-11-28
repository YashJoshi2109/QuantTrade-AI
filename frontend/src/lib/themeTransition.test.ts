import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderHook } from '@testing-library/react'
import { THEME_SWITCHING_CLASS, THEME_SWITCH_MS, useThemeSwitchTransition } from '@/lib/themeTransition'

describe('useThemeSwitchTransition', () => {
  afterEach(() => {
    vi.useRealTimers()
    document.documentElement.classList.remove(THEME_SWITCHING_CLASS)
  })

  it('does nothing on the initial theme, then cross-fades on a change', () => {
    vi.useFakeTimers()
    const { rerender } = renderHook(({ t }) => useThemeSwitchTransition(t), { initialProps: { t: 'light' as string | undefined } })
    expect(document.documentElement.classList.contains(THEME_SWITCHING_CLASS)).toBe(false)
    rerender({ t: 'dark' })
    expect(document.documentElement.classList.contains(THEME_SWITCHING_CLASS)).toBe(true)
    vi.advanceTimersByTime(THEME_SWITCH_MS + 1)
    expect(document.documentElement.classList.contains(THEME_SWITCHING_CLASS)).toBe(false)
  })
})
