'use client'

/**
 * PriceFlash: a short green/red background tint behind a value when it ticks
 * up or down. Opacity-only (compositor), the text colour never changes, so it
 * reads on light and dark backgrounds. Replaces the old qt-quote-* colour
 * keyframes.
 *
 * LivePrice: PriceFlash + NumberRoll, the default for every live price.
 */
import { memo, useRef, type ReactNode } from 'react'
import { moveDirection } from '@/lib/numberRoll'
import { cn } from '@/lib/utils'
import { NumberRoll } from './NumberRoll'

interface Tick {
  value: number | null | undefined
  gen: number
  dir: -1 | 0 | 1
  quiet: boolean
}

function useTick(value: number | null | undefined, quiet: boolean) {
  const s = useRef<Tick>({ value, gen: 0, dir: 0, quiet })
  const cur = s.current
  if (value !== cur.value || quiet !== cur.quiet) {
    const dir = moveDirection(value, cur.value)
    // No flash for the first real value (from null), a no-op change, or a
    // change made while quiet (scrubbing) or on leaving quiet (back to live).
    const flash = dir !== 0 && !quiet && !cur.quiet
    s.current = flash ? { value, gen: cur.gen + 1, dir, quiet } : { value, gen: cur.gen, dir: cur.dir, quiet }
  }
  return s.current
}

export interface PriceFlashProps {
  value: number | null | undefined
  children: ReactNode
  className?: string
  /** Track the value without flashing (e.g. while the user scrubs a chart). */
  quiet?: boolean
}

function PriceFlashImpl({ value, children, className, quiet = false }: PriceFlashProps) {
  const { gen, dir } = useTick(value, quiet)
  return (
    <span className={cn('pf-root', className)}>
      {gen > 0 && <span key={gen} aria-hidden className={cn('pf-tint', dir > 0 ? 'pf-up' : 'pf-down')} />}
      {children}
    </span>
  )
}

export const PriceFlash = memo(PriceFlashImpl)

export interface LivePriceProps {
  value: number | null | undefined
  /** Formats the value for display. Must be deterministic (SSR). */
  format: (v: number) => string
  /** Shown when value is missing. */
  fallback?: string
  className?: string
  /** false: roll only, no tint (e.g. while scrubbing). */
  flash?: boolean
}

function LivePriceImpl({ value, format, fallback = '—', className, flash = true }: LivePriceProps) {
  const ok = typeof value === 'number' && Number.isFinite(value)
  const text = ok ? format(value) : fallback
  // Same tree whether or not it flashes, so NumberRoll keeps its previous
  // value and still rolls when flashing is switched off.
  return (
    <PriceFlash value={ok ? value : null} className={className} quiet={!flash}>
      <NumberRoll text={text} value={ok ? value : null} />
    </PriceFlash>
  )
}

export const LivePrice = memo(LivePriceImpl)
export default LivePrice
