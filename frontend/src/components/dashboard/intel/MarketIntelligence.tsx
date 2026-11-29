'use client'

/**
 * Dashboard "Market intelligence" section (desktop + mobile). Replaces the
 * retired Global Monitor page: the six panels people used, as live cards.
 *
 * Layout: lg+ 12 columns (radar 7 + commodities 5; economy, predictions,
 * trade policy 4 each; security & infrastructure full width). md: 2 columns.
 * Each row has a fixed height on wide screens; card bodies scroll.
 * Phones: one column, radar first. One staggered entrance; no other ambient motion.
 */
import { motion, useReducedMotion } from 'framer-motion'
import { EASE, durationS } from '@/lib/motion'
import {
  CommoditiesCard, EconomicIndicatorsCard, MarketRadarCard, PredictionsCard, SecurityInfraCard, TradePolicyCard,
} from './IntelCards'

// Cards in a row share one fixed height on wide screens; longer content
// scrolls inside the card body (IntelCard), so rows never go ragged.
const ROW1 = 'lg:h-[35rem]'
const ROW2 = 'md:h-[30rem]'
const CARDS = [
  { C: MarketRadarCard, span: `md:col-span-2 lg:col-span-7 ${ROW1}` },
  { C: CommoditiesCard, span: `md:col-span-2 lg:col-span-5 ${ROW1}` },
  { C: EconomicIndicatorsCard, span: `lg:col-span-4 ${ROW2}` },
  { C: PredictionsCard, span: `lg:col-span-4 ${ROW2}` },
  { C: TradePolicyCard, span: `md:col-span-2 lg:col-span-4 ${ROW2}` },
  { C: SecurityInfraCard, span: 'md:col-span-2 lg:col-span-12' },
]

export default function MarketIntelligence({ compact = false }: { compact?: boolean }) {
  const reduce = useReducedMotion()
  return (
    <section id="market-intelligence" aria-labelledby="market-intelligence-title" className="scroll-mt-24">
      <div className={compact ? 'mb-3 px-1' : 'mb-4'}>
        <h2 id="market-intelligence-title" className={compact ? 'text-lg font-semibold text-fg-primary' : 'text-xl font-semibold text-fg-primary'}>
          Market intelligence
        </h2>
        <p className="mt-0.5 text-[13px] text-fg-muted">
          Macro, risk and policy signals that move markets, refreshed continuously from their sources.
        </p>
      </div>
      <div className={compact ? 'grid grid-cols-1 gap-3' : 'grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-12'}>
        {CARDS.map(({ C, span }, i) => (
          <motion.div
            key={i}
            className={compact ? 'min-w-0' : `min-w-0 ${span}`}
            // Transform-only entrance: content is never invisible, even if the
            // in-view trigger never fires (jump scrolls, old browsers).
            initial={reduce ? false : { y: 14 }}
            whileInView={{ y: 0 }}
            // amount 0: fire on the first visible pixel. Cards taller than the
            // viewport (radar on phones) never met a larger threshold and stayed faded.
            viewport={{ once: true, amount: 0 }}
            transition={{ duration: durationS('slow'), ease: EASE.emphasized, delay: reduce ? 0 : Math.min(i, 5) * 0.06 }}
          >
            <C className="h-full" />
          </motion.div>
        ))}
      </div>
    </section>
  )
}
