/**
 * Chart scrubbing (Robinhood-style): a finger or pointer on the chart picks a
 * bar, and the price readout rolls to that bar's close. The scrub position
 * lives in a tiny external store so only the readout re-renders while the
 * finger moves, never the whole page.
 */
import { useSyncExternalStore } from 'react'

export interface ScrubPoint {
  price: number
  /** Unix seconds (lightweight-charts UTCTimestamp) or ms; see scrubDateLabel. */
  time: number
  /** Index of the bar under the pointer. */
  index?: number
}

export interface ScrubStore {
  get: () => ScrubPoint | null
  set: (p: ScrubPoint | null) => void
  subscribe: (fn: () => void) => () => void
}

/** rAF-coalesced store: many pointermoves per frame produce one render. */
export function createScrubStore(): ScrubStore {
  let cur: ScrubPoint | null = null
  let pending: ScrubPoint | null | undefined
  let raf = 0
  const subs = new Set<() => void>()
  const flush = () => {
    raf = 0
    if (pending === undefined) return
    const next = pending
    pending = undefined
    if (next === cur || (next && cur && next.price === cur.price && next.time === cur.time)) return
    cur = next
    subs.forEach((fn) => fn())
  }
  return {
    get: () => cur,
    set: (p) => {
      pending = p
      if (typeof requestAnimationFrame !== 'function') return flush()
      // Releasing the finger should restore the live price immediately.
      if (p === null) {
        if (raf) cancelAnimationFrame(raf)
        return flush()
      }
      if (!raf) raf = requestAnimationFrame(flush)
    },
    subscribe: (fn) => {
      subs.add(fn)
      return () => subs.delete(fn)
    },
  }
}

const serverNull = () => null

export function useScrub(store: ScrubStore | null | undefined): ScrubPoint | null {
  return useSyncExternalStore(store?.subscribe ?? noopSubscribe, store?.get ?? serverNull, serverNull)
}

function noopSubscribe() {
  return () => {}
}

/** Bar index under x for an evenly spaced series drawn across [pad, width - pad]. */
export function indexAtX(x: number, width: number, n: number, pad = 0): number {
  if (n <= 1 || !(width > pad * 2)) return 0
  const t = (x - pad) / (width - pad * 2)
  return Math.max(0, Math.min(n - 1, Math.round(t * (n - 1))))
}

/** Change of the scrubbed price versus the first bar of the visible range. */
export function scrubChange(price: number, base: number | null | undefined): { change: number; pct: number } | null {
  if (typeof base !== 'number' || !Number.isFinite(base) || base === 0 || !Number.isFinite(price)) return null
  const change = price - base
  return { change, pct: (change / base) * 100 }
}

/**
 * "Nov 3, 2026" for daily bars, "Nov 3, 10:35 AM" for intraday. Read in UTC:
 * Chart.tsx already shifts bar times into the exchange's wall clock.
 */
export function scrubDateLabel(time: number, intraday: boolean): string {
  const ms = time < 1e12 ? time * 1000 : time
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return ''
  return intraday
    ? d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone: 'UTC' })
    : d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })
}
