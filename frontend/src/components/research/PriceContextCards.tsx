'use client'

/**
 * Research "price context": where today's price sits in its 52-week range and
 * against analyst targets, plus volume / dividend tiles. Replaces the flat
 * 8-row strip in CompanyFolioPanel (used by desktop and mobile research).
 * Glass surfaces (.qt-glass) with numbers kept at full contrast.
 */
import { motion, useReducedMotion } from 'framer-motion'
import { CalendarRange, Target } from 'lucide-react'
import { InfoTip } from '@/components/ui/info-tip'
import { EASE } from '@/lib/motion'
import { analystTargets, weekRange } from '@/lib/priceContext'
import { cn } from '@/lib/utils'

const money = (v: number) => `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const signed = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(1)}%`

export interface PriceContextProps {
  price?: number | null
  week52Low?: number | null
  week52High?: number | null
  targetLow?: number | null
  targetHigh?: number | null
  targetAvg?: number | null
  recommendation?: string | null
  /** Extra tiles (avg volume, dividend yield / rate), already formatted. */
  tiles?: { label: string; value: string; hint?: string }[]
}

function Track({ pos, children, label }: { pos: number | null; children?: React.ReactNode; label: string }) {
  const reduce = useReducedMotion()
  return (
    <div className="relative mt-3 h-2 rounded-full bg-slate-500/20 dark:bg-white/10" role="img" aria-label={label}>
      {pos != null && (
        <motion.div
          className="absolute inset-y-0 left-0 rounded-full bg-gradient-to-r from-coral/40 to-coral"
          style={{ width: `${pos * 100}%`, transformOrigin: 'left' }}
          initial={reduce ? false : { scaleX: 0 }}
          animate={{ scaleX: 1 }}
          transition={{ duration: 0.7, ease: EASE.emphasized }}
        />
      )}
      {children}
    </div>
  )
}

/** Round marker on a track at `pos` (0..1). */
function Marker({ pos, className, title }: { pos: number; className?: string; title: string }) {
  return (
    <span
      title={title}
      className={cn('absolute top-1/2 h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-chrome shadow-[0_0_0_3px_rgb(var(--accent-coral)/0.18)]', className)}
      style={{ left: `${pos * 100}%` }}
    />
  )
}

function Block({ icon, title, meaning, right, children }: {
  icon: React.ReactNode; title: string; meaning: string; right?: React.ReactNode; children: React.ReactNode
}) {
  return (
    <section className="qt-glass relative overflow-hidden rounded-2xl p-4">
      <span aria-hidden className="pointer-events-none absolute inset-x-6 top-0 h-px bg-gradient-to-r from-transparent via-coral/50 to-transparent" />
      <div className="flex items-center gap-2">
        <span className="grid h-7 w-7 place-items-center rounded-lg bg-coral/10 text-coral">{icon}</span>
        <h4 className="text-[13px] font-semibold text-fg-primary">{title}</h4>
        <InfoTip title={title} meaning={meaning} />
        {right && <div className="ml-auto">{right}</div>}
      </div>
      {children}
    </section>
  )
}

export function PriceContextCards({ price, week52Low, week52High, targetLow, targetHigh, targetAvg, recommendation, tiles = [] }: PriceContextProps) {
  const wr = weekRange(price, week52Low, week52High)
  const at = analystTargets(price, targetLow, targetHigh, targetAvg)
  if (!wr && !at && tiles.length === 0) return null

  return (
    <div className="grid gap-3 p-3" data-testid="price-context">
      {wr && week52Low && week52High && (
        <Block
          icon={<CalendarRange className="h-3.5 w-3.5" aria-hidden />}
          title="52-week range"
          meaning="The lowest and highest price over the past year, and where today's price sits between them."
          right={<span className="font-mono text-[13px] font-semibold text-fg-primary">{price ? money(price) : '—'}</span>}
        >
          <Track pos={wr.pos} label={`Price at ${Math.round(wr.pos * 100)}% of its 52-week range`}>
            <Marker pos={wr.pos} className="bg-coral" title={`Today ${price ? money(price) : ''}`} />
          </Track>
          <div className="mt-2.5 flex items-start justify-between text-[11px]">
            <div>
              <div className="text-fg-muted">Low</div>
              <div className="font-mono font-semibold text-fg-primary">{money(week52Low)}</div>
            </div>
            <div className="text-center">
              <div className="text-fg-muted">From high</div>
              <div className={cn('font-mono font-semibold', wr.fromHigh > -2 ? 'text-emerald-500 dark:text-emerald-400' : 'text-fg-primary')}>
                {wr.fromHigh > -0.05 ? 'At high' : signed(wr.fromHigh)}
              </div>
            </div>
            <div className="text-right">
              <div className="text-fg-muted">High</div>
              <div className="font-mono font-semibold text-fg-primary">{money(week52High)}</div>
            </div>
          </div>
        </Block>
      )}

      {at && (
        <Block
          icon={<Target className="h-3.5 w-3.5" aria-hidden />}
          title="Analyst targets"
          meaning="Where analysts expect the price in about 12 months: their lowest, average and highest targets. Opinions, not guarantees."
          right={recommendation ? (
            <span className="rounded-full border border-line-subtle px-2 py-0.5 text-[10px] font-medium capitalize text-fg-secondary">
              {recommendation.replace(/_/g, ' ')}
            </span>
          ) : undefined}
        >
          {at.upside != null && (
            <div className="mt-3 flex items-baseline gap-2">
              <span className={cn('font-mono text-xl font-semibold tabular-nums', at.upside >= 0 ? 'text-emerald-500 dark:text-emerald-400' : 'text-coral')}>
                {signed(at.upside)}
              </span>
              <span className="text-[11px] text-fg-muted">to the average target{at.avg ? ` of ${money(at.avg)}` : ''}</span>
            </div>
          )}
          <Track pos={null} label="Analyst target range with the average and today's price">
            {at.pricePos != null && (
              <Marker pos={at.pricePos} className="bg-fg-primary" title={`Today ${price ? money(price) : ''}`} />
            )}
            {at.avgPos != null && <Marker pos={at.avgPos} className="bg-coral" title={`Average target ${at.avg ? money(at.avg) : ''}`} />}
          </Track>
          <div className="mt-2.5 flex items-start justify-between text-[11px]">
            <div>
              <div className="text-fg-muted">Low</div>
              <div className="font-mono font-semibold text-fg-primary">{money(at.lo)}</div>
            </div>
            <div className="flex items-center gap-3 self-center text-fg-muted">
              <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-fg-primary" />Today</span>
              <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-full bg-coral" />Average</span>
            </div>
            <div className="text-right">
              <div className="text-fg-muted">High</div>
              <div className="font-mono font-semibold text-fg-primary">{money(at.hi)}</div>
            </div>
          </div>
          {at.priceOutside && (
            <p className="mt-2 text-[11px] text-amber-500 dark:text-amber-400">
              Today&apos;s price is {at.priceOutside} every analyst target.
            </p>
          )}
        </Block>
      )}

      {tiles.length > 0 && (
        <div className="grid grid-cols-2 gap-3">
          {tiles.map((t, i) => (
            <div key={t.label} className={cn('qt-glass rounded-2xl px-3.5 py-3', tiles.length % 2 === 1 && i === tiles.length - 1 && 'col-span-2')}>
              <div className="flex items-center gap-1 text-[11px] text-fg-muted">
                {t.label}
                {t.hint && <InfoTip title={t.label} meaning={t.hint} />}
              </div>
              <div className="mt-1 font-mono text-[15px] font-semibold tabular-nums text-fg-primary">{t.value}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
