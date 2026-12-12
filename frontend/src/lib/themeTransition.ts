'use client'

import { useEffect, useRef } from 'react'

export const THEME_SWITCHING_CLASS = 'theme-switching'
export const THEME_SWITCH_MS = 300

/**
 * Cross-fade colors only while the theme changes. globals.css scopes its
 * color transitions to `html.theme-switching`, so live price colors and
 * everything else update instantly the rest of the time. No-op on the first
 * render (initial theme) and under prefers-reduced-motion.
 */
export function useThemeSwitchTransition(theme: string | undefined): void {
  const prev = useRef<string | undefined>(undefined)
  useEffect(() => {
    const before = prev.current
    prev.current = theme
    if (!theme || before === undefined || before === theme) return
    const root = document.documentElement
    try {
      if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return
    } catch {
      /* matchMedia unavailable: animate */
    }
    root.classList.add(THEME_SWITCHING_CLASS)
    const id = window.setTimeout(() => root.classList.remove(THEME_SWITCHING_CLASS), THEME_SWITCH_MS)
    return () => {
      window.clearTimeout(id)
      root.classList.remove(THEME_SWITCHING_CLASS)
    }
  }, [theme])
}
