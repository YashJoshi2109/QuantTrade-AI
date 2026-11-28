'use client'

/**
 * Wipes a chart in from the left (clip-path) the first time it has data and
 * whenever `revealKey` changes (symbol, timeframe). Under reduced motion it
 * fades instead. The chart itself is not remounted: the wrapper is animated
 * with the Web Animations API.
 */
import { useEffect, useRef, type ReactNode } from 'react'
import { DURATION, cssEase } from '@/lib/motion'
import { prefersReducedMotion } from '@/lib/useCountUp'
import { cn } from '@/lib/utils'

export function ChartReveal({
  revealKey,
  ready = true,
  children,
  className,
}: {
  /** Change to replay the reveal (e.g. `${symbol}:${period}`). */
  revealKey: string
  /** Only reveal once the chart has data to show. */
  ready?: boolean
  children: ReactNode
  className?: string
}) {
  const ref = useRef<HTMLDivElement>(null)
  const played = useRef<string | null>(null)

  useEffect(() => {
    const el = ref.current
    if (!el || !ready || played.current === revealKey || typeof el.animate !== 'function') return
    played.current = revealKey
    const reduced = prefersReducedMotion()
    const anim = reduced
      ? el.animate([{ opacity: 0 }, { opacity: 1 }], { duration: DURATION.base, easing: 'ease-out' })
      : el.animate([{ clipPath: 'inset(0 100% 0 0)' }, { clipPath: 'inset(0 0% 0 0)' }], {
          duration: DURATION.chart,
          easing: cssEase('emphasized'),
        })
    return () => anim.cancel()
  }, [revealKey, ready])

  return (
    <div ref={ref} className={cn('h-full w-full', className)} data-chart-reveal>
      {children}
    </div>
  )
}

export default ChartReveal
