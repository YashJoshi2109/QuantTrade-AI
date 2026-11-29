'use client'

/**
 * "Under construction" notice for sections that are live but not finished
 * (Global Monitor, MLOps). Shared by the desktop and mobile trees.
 *
 * - Never dismissible: it collapses to one line, so nobody reads partial data
 *   as final. The expanded/collapsed choice is remembered per feature.
 * - Motion: a one-time sheen on mount, drifting caution stripes on the icon and
 *   a pulsing status dot; all of it is off under prefers-reduced-motion.
 * - "What's live / in progress / next" is passed in by the page, so the copy
 *   stays honest about what each section actually does today.
 */
import { useEffect, useId, useState } from 'react'
import Link from 'next/link'
import { AnimatePresence, motion, useReducedMotion } from 'framer-motion'
import { ChevronDown, Construction, LifeBuoy } from 'lucide-react'
import { EASE, durationS } from '@/lib/motion'
import { cn } from '@/lib/utils'

export type PreviewStatus = 'live' | 'building' | 'next'
export interface PreviewItem {
  status: PreviewStatus
  label: string
}

const COLUMNS: { status: PreviewStatus; title: string; dot: string }[] = [
  { status: 'live', title: 'Live now', dot: 'bg-emerald-500' },
  { status: 'building', title: 'In progress', dot: 'bg-amber-500' },
  { status: 'next', title: 'Up next', dot: 'bg-sky-500' },
]

function readOpen(key: string): boolean | null {
  try {
    const v = window.localStorage.getItem(key)
    return v === null ? null : v === '1'
  } catch {
    return null
  }
}

export default function PreviewBanner({
  feature,
  detail,
  items = [],
  className,
}: {
  feature: string
  detail: string
  items?: PreviewItem[]
  className?: string
}) {
  const reduce = useReducedMotion()
  const panelId = useId()
  const storageKey = `qt:preview-banner:${feature.toLowerCase().replace(/\s+/g, '-')}`
  const [open, setOpen] = useState(false)

  useEffect(() => {
    const saved = readOpen(storageKey)
    if (saved !== null) setOpen(saved)
  }, [storageKey])

  const toggle = () => {
    setOpen((o) => {
      try {
        window.localStorage.setItem(storageKey, o ? '0' : '1')
      } catch {
        /* storage blocked: state still works for this view */
      }
      return !o
    })
  }

  return (
    <motion.div
      role="note"
      aria-label={`${feature} is under construction`}
      data-testid="preview-banner"
      initial={reduce ? false : { opacity: 0, y: -6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: durationS('slow'), ease: EASE.emphasized }}
      // Gradient hairline border: the 1px padding shows the gradient behind the card.
      className={cn(
        'relative overflow-hidden rounded-2xl bg-gradient-to-r from-amber-400/70 via-orange-400/50 to-amber-300/40 p-px',
        'shadow-[0_1px_2px_rgba(15,23,42,0.06),0_8px_24px_-12px_rgba(217,119,6,0.35)]',
        className,
      )}
    >
      <div className="relative overflow-hidden rounded-[15px] bg-amber-50/95 dark:bg-[#1a1408]/95">
        {/* One-time sheen across the card on mount. */}
        {!reduce && (
          <motion.span
            aria-hidden
            className="pointer-events-none absolute inset-y-0 -left-1/3 w-1/3 bg-gradient-to-r from-transparent via-white/60 to-transparent dark:via-amber-200/10"
            initial={{ x: '0%' }}
            animate={{ x: '450%' }}
            transition={{ duration: 1.4, ease: EASE.standard, delay: 0.25 }}
          />
        )}

        <div className="relative flex items-start gap-3 px-3.5 py-3 md:items-center md:px-4">
          {/* Icon tile with drifting caution stripes. */}
          <span
            aria-hidden
            className="qt-construction-stripes relative flex h-9 w-9 shrink-0 items-center justify-center overflow-hidden rounded-xl ring-1 ring-amber-500/40"
          >
            <span className="absolute inset-[3px] rounded-[9px] bg-amber-50 dark:bg-[#1a1408]" />
            <Construction className="relative h-4 w-4 text-amber-700 dark:text-amber-300" />
          </span>

          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[10px] font-bold uppercase tracking-[0.12em] text-amber-800 dark:text-amber-300">
                <span className="relative flex h-1.5 w-1.5">
                  <span className="absolute inline-flex h-full w-full rounded-full bg-amber-500 opacity-70 motion-safe:animate-ping" />
                  <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-amber-500" />
                </span>
                Preview
              </span>
              <span className="text-sm font-semibold text-amber-950 dark:text-amber-50">{feature} is under construction</span>
            </div>
            <p className="mt-0.5 text-[13px] leading-snug text-amber-900/90 dark:text-amber-100/80">{detail}</p>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            <Link
              href="/help"
              prefetch={false}
              className="hidden items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-amber-900 hover:bg-amber-500/10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-amber-500 dark:text-amber-200 md:inline-flex"
            >
              <LifeBuoy className="h-3.5 w-3.5" aria-hidden />
              Report an issue
            </Link>
            {items.length > 0 && (
              <button
                type="button"
                onClick={toggle}
                aria-expanded={open}
                aria-controls={panelId}
                className="inline-flex min-h-[2.75rem] items-center gap-1 rounded-lg px-2.5 text-xs font-semibold text-amber-900 hover:bg-amber-500/10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-amber-500 dark:text-amber-200 md:min-h-0 md:py-1.5"
              >
                {open ? 'Hide' : 'Status'}
                <motion.span animate={{ rotate: open ? 180 : 0 }} transition={{ duration: reduce ? 0 : durationS('base'), ease: EASE.standard }}>
                  <ChevronDown className="h-3.5 w-3.5" aria-hidden />
                </motion.span>
              </button>
            )}
          </div>
        </div>

        <AnimatePresence initial={false}>
          {open && items.length > 0 && (
            <motion.div
              id={panelId}
              key="status"
              initial={reduce ? false : { height: 0, opacity: 0 }}
              animate={{ height: 'auto', opacity: 1 }}
              exit={reduce ? { opacity: 0 } : { height: 0, opacity: 0 }}
              transition={{ duration: durationS('slow'), ease: EASE.emphasized }}
              className="overflow-hidden"
            >
              <div className="grid gap-3 border-t border-amber-500/20 px-3.5 py-3 sm:grid-cols-3 md:px-4">
                {COLUMNS.map((col, ci) => {
                  const list = items.filter((i) => i.status === col.status)
                  if (!list.length) return null
                  return (
                    <motion.div
                      key={col.status}
                      initial={reduce ? false : { opacity: 0, y: 4 }}
                      animate={{ opacity: 1, y: 0 }}
                      transition={{ duration: durationS('base'), ease: EASE.standard, delay: reduce ? 0 : 0.05 * ci }}
                    >
                      <p className="mb-1.5 flex items-center gap-1.5 text-[10px] font-bold uppercase tracking-[0.12em] text-amber-800/80 dark:text-amber-300/80">
                        <span className={cn('h-1.5 w-1.5 rounded-full', col.dot)} aria-hidden />
                        {col.title}
                      </p>
                      <ul className="space-y-1">
                        {list.map((i) => (
                          <li key={i.label} className="text-[12.5px] leading-snug text-amber-950/90 dark:text-amber-50/85">{i.label}</li>
                        ))}
                      </ul>
                    </motion.div>
                  )
                })}
              </div>
              <Link
                href="/help"
                prefetch={false}
                className="flex items-center gap-1.5 border-t border-amber-500/20 px-3.5 py-2.5 text-xs font-medium text-amber-900 hover:bg-amber-500/10 dark:text-amber-200 md:hidden"
              >
                <LifeBuoy className="h-3.5 w-3.5" aria-hidden />
                Report an issue
              </Link>
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    </motion.div>
  )
}

export const MONITOR_PREVIEW_TEXT =
  'Some panels show partial, delayed or sample-limited data and the layout may change. Do not rely on it for trading decisions.'
export const MONITOR_PREVIEW_ITEMS: PreviewItem[] = [
  { status: 'live', label: '3D globe and the live event feed' },
  { status: 'live', label: 'Market radar and cross-asset panels' },
  { status: 'building', label: 'Source coverage: some feeds are rate-limited or sampled' },
  { status: 'next', label: 'Panels and layout will change as sources are added' },
]

export const MLOPS_PREVIEW_TEXT =
  'Models here are research builds that have not passed the production gate; runs, metrics and drift checks are still being wired up.'
export const MLOPS_PREVIEW_ITEMS: PreviewItem[] = [
  { status: 'live', label: 'Model registry and training runs' },
  { status: 'live', label: 'Drift and data-quality views' },
  { status: 'building', label: 'Production gate: no model has passed it yet' },
  { status: 'next', label: 'Served predictions only after a model passes the gate' },
]
