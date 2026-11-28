'use client'

/**
 * Readouts driven by a chart scrub (lib/chartScrub.ts). Only these small
 * components subscribe to the scrub store, so dragging a finger across the
 * chart re-renders the price, not the page.
 *
 *   const scrub = useScrubStore()
 *   <ScrubPrice store={scrub} live={price} format={fmt} />    // rolls to the scrubbed close
 *   <ScrubSwap store={scrub} idle={<Change/>} active={(p) => <Date p={p}/>} />
 *   <Chart onScrub={scrub.set} … />
 */
import { useState, type ReactNode } from 'react'
import { createScrubStore, useScrub, type ScrubPoint, type ScrubStore } from '@/lib/chartScrub'
import { LivePrice } from './PriceFlash'

export function useScrubStore(): ScrubStore {
  const [store] = useState(createScrubStore)
  return store
}

export function ScrubPrice({
  store,
  live,
  format,
  className,
}: {
  store: ScrubStore
  live: number | null | undefined
  format: (v: number) => string
  className?: string
}) {
  const p = useScrub(store)
  // While scrubbing, roll without the tick tint: the move is the user's, not the market's.
  return <LivePrice value={p ? p.price : live} format={format} className={className} flash={!p} />
}

export function ScrubSwap({
  store,
  idle,
  active,
}: {
  store: ScrubStore
  idle: ReactNode
  active: (p: ScrubPoint) => ReactNode
}) {
  const p = useScrub(store)
  return <>{p ? active(p) : idle}</>
}
