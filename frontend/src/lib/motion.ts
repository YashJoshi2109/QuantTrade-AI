/**
 * Motion tokens and helpers shared by desktop and mobile.
 *
 * One vocabulary for every animated surface: durations, easings, springs and
 * stagger live here, mirrored as CSS custom properties in globals.css
 * (--motion-*), so CSS keyframes and framer-motion agree. Under
 * prefers-reduced-motion every duration resolves to 0 and springs become
 * instant tweens; MotionConfig reducedMotion="user" handles the rest.
 */
import { useEffect, useState } from 'react'
import { prefersReducedMotion } from '@/lib/useCountUp'

export const DURATION = {
  instant: 80,
  fast: 140,
  base: 220,
  slow: 320,
  chart: 600,
} as const

export type DurationToken = keyof typeof DURATION

export const EASE = {
  /** Default for elements moving on screen. */
  standard: [0.2, 0, 0, 1] as const,
  /** Elements leaving the screen. */
  exit: [0.4, 0, 1, 1] as const,
  /** Elements arriving with intent (sheets, reveals). */
  emphasized: [0.16, 1, 0.3, 1] as const,
}

export type EaseToken = keyof typeof EASE

export const SPRING = {
  /** Tab indicators, toggles. */
  snappy: { type: 'spring' as const, stiffness: 520, damping: 40, mass: 0.8 },
  /** Bottom sheets: quick, no visible overshoot. */
  sheet: { type: 'spring' as const, stiffness: 420, damping: 38, mass: 0.9 },
  /** Press feedback, star pop. */
  press: { type: 'spring' as const, stiffness: 700, damping: 30, mass: 0.6 },
  /**
   * Active-item indicators that travel (sidebar bar, bottom-nav pill): eases in
   * and out with one small overshoot that settles (follow-through), never a wobble.
   */
  indicator: { type: 'spring' as const, stiffness: 380, damping: 30, mass: 0.8 },
}

/**
 * Press and pop scales, one vocabulary for desktop and mobile.
 * press: squash on pointer down. pop: an item that just became active winds
 * up (dips), overshoots, then settles (anticipation, then follow-through).
 */
export const SCALE = {
  press: 0.97,
  pressIcon: 0.88,
  pop: [1, 0.9, 1.12, 1] as const,
} as const

/** Keyframe timing for SCALE.pop: short wind-up, quick overshoot, slow settle. */
export const POP_TIMES = [0, 0.18, 0.55, 1] as const

/** Doherty threshold: feedback must start within this many ms of an action. */
export const DOHERTY_MS = 400

export type SpringToken = keyof typeof SPRING

/** Per-row stagger for list entrances, in ms. */
export const STAGGER_MS = 16

/** Cubic-bezier tuple as a CSS timing function. */
export function cssEase(token: EaseToken): string {
  const [a, b, c, d] = EASE[token]
  return `cubic-bezier(${a}, ${b}, ${c}, ${d})`
}

/** Duration in ms, 0 when motion is reduced. */
export function durationMs(token: DurationToken, reduced = false): number {
  return reduced ? 0 : DURATION[token]
}

/** Duration in seconds for framer-motion, 0 when motion is reduced. */
export function durationS(token: DurationToken, reduced = false): number {
  return durationMs(token, reduced) / 1000
}

/** framer-motion tween transition built from tokens. */
export function tween(
  token: DurationToken = 'base',
  ease: EaseToken = 'standard',
  reduced = false,
): { duration: number; ease: readonly [number, number, number, number] } {
  return { duration: durationS(token, reduced), ease: EASE[ease] }
}

/** framer-motion spring, or an instant tween when motion is reduced. */
export function spring(token: SpringToken = 'snappy', reduced = false) {
  if (reduced) return { duration: 0 }
  return SPRING[token]
}

/** Delay for the nth item in a staggered list, capped so long lists finish fast. */
export function staggerDelayMs(index: number, reduced = false, cap = 12): number {
  if (reduced || index <= 0) return 0
  return Math.min(index, cap) * STAGGER_MS
}

/** CSS custom properties mirroring the tokens. Applied on :root in globals.css. */
export const MOTION_CSS_VARS: Record<string, string> = {
  '--motion-instant': `${DURATION.instant}ms`,
  '--motion-fast': `${DURATION.fast}ms`,
  '--motion-base': `${DURATION.base}ms`,
  '--motion-slow': `${DURATION.slow}ms`,
  '--motion-chart': `${DURATION.chart}ms`,
  '--ease-standard': cssEase('standard'),
  '--ease-exit': cssEase('exit'),
  '--ease-emphasized': cssEase('emphasized'),
}

type NavigatorWithConnection = Navigator & {
  connection?: {
    saveData?: boolean
    addEventListener?: (t: string, fn: () => void) => void
    removeEventListener?: (t: string, fn: () => void) => void
  }
}

/** True when the browser asks to save data (Chrome Data Saver / Lite mode). */
export function prefersSaveData(): boolean {
  if (typeof navigator === 'undefined') return false
  try {
    return Boolean((navigator as NavigatorWithConnection).connection?.saveData)
  } catch {
    return false
  }
}

export interface MotionPrefs {
  /** prefers-reduced-motion: reduce */
  reduced: boolean
  /** navigator.connection.saveData */
  saveData: boolean
  /** Skip decorative / heavy motion (reduced or saveData). */
  lite: boolean
}

/**
 * Live motion preferences. SSR and first client render return reduced=false
 * so markup matches; the effect then syncs to the real media query.
 */
export function useMotionPrefs(): MotionPrefs {
  const [reduced, setReduced] = useState(false)
  const [saveData, setSaveData] = useState(false)

  useEffect(() => {
    setReduced(prefersReducedMotion())
    setSaveData(prefersSaveData())
    let mql: MediaQueryList | null = null
    const onChange = () => setReduced(prefersReducedMotion())
    try {
      mql = window.matchMedia('(prefers-reduced-motion: reduce)')
      mql.addEventListener?.('change', onChange)
    } catch {
      mql = null
    }
    const conn = (navigator as NavigatorWithConnection).connection
    const onConn = () => setSaveData(prefersSaveData())
    conn?.addEventListener?.('change', onConn)
    return () => {
      mql?.removeEventListener?.('change', onChange)
      conn?.removeEventListener?.('change', onConn)
    }
  }, [])

  return { reduced, saveData, lite: reduced || saveData }
}

/**
 * Light haptic tick on supported devices (Android Chrome). No-op on iOS,
 * desktop, under reduced motion, or when vibrate throws (permissions policy).
 */
export function tapFeedback(ms = 8): boolean {
  if (typeof navigator === 'undefined') return false
  if (prefersReducedMotion()) return false
  const nav = navigator as Navigator & { vibrate?: (p: number) => boolean }
  if (typeof nav.vibrate !== 'function') return false
  try {
    return nav.vibrate(ms)
  } catch {
    return false
  }
}
