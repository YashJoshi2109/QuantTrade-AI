'use client'

/**
 * App-wide motion settings. reducedMotion="user" makes framer-motion drop
 * transform/layout animation when the OS asks for reduced motion, and
 * skipAnimations stops the remaining ones (including repeat: Infinity loops)
 * so nothing keeps moving. CSS animations are covered by the guard in
 * globals.css.
 */
import { MotionConfig, MotionGlobalConfig } from 'framer-motion'
import type { ReactNode } from 'react'
import { useEffect, useState } from 'react'
import { prefersReducedMotion } from '@/lib/useCountUp'

const readReduced = () => typeof window !== 'undefined' && prefersReducedMotion()

// Decide before the first motion component mounts, so infinite loops never start.
if (readReduced()) MotionGlobalConfig.skipAnimations = true

export function MotionProvider({ children }: { children: ReactNode }) {
  // Not rendered to the DOM, so reading the media query here cannot cause a
  // hydration mismatch.
  const [reduced, setReduced] = useState(readReduced)

  useEffect(() => {
    let mql: MediaQueryList | null = null
    const sync = () => {
      const r = readReduced()
      MotionGlobalConfig.skipAnimations = r
      setReduced(r)
    }
    sync()
    try {
      mql = window.matchMedia('(prefers-reduced-motion: reduce)')
      mql.addEventListener?.('change', sync)
    } catch {
      mql = null
    }
    return () => mql?.removeEventListener?.('change', sync)
  }, [])

  return (
    <MotionConfig reducedMotion="user" skipAnimations={reduced}>
      {children}
    </MotionConfig>
  )
}
