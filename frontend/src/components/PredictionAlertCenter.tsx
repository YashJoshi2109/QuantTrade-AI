'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import Link from 'next/link'
import { Bell, TrendingDown, TrendingUp } from 'lucide-react'
import { fetchPredictionAlerts, type PredictionAlert } from '@/lib/api'
import { markAlertsSeen, readLegacyCutoff, readSeenAlerts, unseenHighAlerts, usMarketDate } from '@/lib/predictionAlertsSeen'
import { alertBadgeLabel, alertChipClass, alertSummary, alertsEmptyText, alertsHeading, isSessionMove } from '@/lib/predictionAlertCopy'
import { cn } from '@/lib/utils'

/**
 * Alerts behind a bell: big moves today, or model signals when a model is
 * promoted. A badge counts high-severity alerts the user has not opened yet; nothing pops up on its own (the old toast covered the
 * header for signed-out visitors and shifted the layout).
 */
export default function PredictionAlertCenter({ className }: { className?: string }) {
  const [open, setOpen] = useState(false)
  const [seen, setSeen] = useState<Set<string>>(() => new Set())
  const ref = useRef<HTMLDivElement>(null)
  const { data: alerts = [] } = useQuery<PredictionAlert[]>({
    queryKey: ['predictionAlerts'],
    queryFn: () => fetchPredictionAlerts(0.65, 2.0),
    refetchInterval: 90000,
    staleTime: 45000,
  })

  const [today, setToday] = useState<string | undefined>(undefined)
  const [legacyCutoff, setLegacyCutoff] = useState<string | null>(null)
  useEffect(() => {
    const d = usMarketDate()
    setToday(d)
    setLegacyCutoff(readLegacyCutoff(d))
    setSeen(readSeenAlerts())
  }, [])

  const topAlerts = useMemo(() => alerts.slice(0, 8), [alerts])
  const unseen = useMemo(() => unseenHighAlerts(topAlerts, seen, { today, legacyCutoff }), [topAlerts, seen, today, legacyCutoff])
  // Same input as the home widget (the full fetched list) so the two titles agree.
  const heading = alertsHeading(alerts, today ?? usMarketDate())

  useEffect(() => {
    if (!open) return
    setSeen((s) => markAlertsSeen(s, topAlerts, today))
    const onDown = (e: PointerEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('pointerdown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('pointerdown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open, topAlerts, today])

  return (
    <div ref={ref} className={cn('relative', className)}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="true"
        aria-label={unseen.length ? `${heading}, ${unseen.length} new` : heading}
        className="relative flex h-11 w-11 items-center justify-center rounded-full border border-line-subtle bg-surface-raised text-fg-primary active:scale-95 md:h-9 md:w-9"
      >
        <Bell className="h-4 w-4" aria-hidden />
        {unseen.length > 0 && (
          <span
            aria-hidden
            className="absolute right-1 top-1 flex h-[18px] min-w-[18px] items-center justify-center rounded-full bg-red-600 px-1 text-[11px] font-bold leading-none text-white"
          >
            {Math.min(unseen.length, 9)}
          </span>
        )}
      </button>

      {open && (
        // Phones: the bell sits mid-header, so a right-anchored 20rem panel ran off the
        // left edge. Below md it is pinned to the 16px screen gutters instead (top stays
        // auto, i.e. right under the bell); from md up it is the anchored popover.
        // The header's backdrop-filter makes it the containing block for `fixed`, so
        // inset-x-4 is measured from the header: it lines up with the screen gutters
        // only because the home app bar is full-bleed (MobileAppBar bleed, the default).
        <div className="fixed inset-x-4 z-50 mt-2 rounded-xl border border-line-default bg-chrome shadow-theme-lg md:absolute md:inset-x-auto md:right-0 md:top-full md:w-80">
          <div className="flex items-center justify-between border-b border-line-subtle px-3 py-2">
            <span className="text-xs font-semibold text-fg-primary">{heading}</span>
            <span className="text-[11px] text-fg-muted">Updates every 90s</span>
          </div>
          <div className="max-h-80 overflow-y-auto">
            {topAlerts.length === 0 ? (
              <div className="p-3 text-xs text-fg-muted">{alertsEmptyText()}</div>
            ) : (
              topAlerts.map((a, i) => (
                <Link
                  prefetch={false}
                  key={`${a.symbol}-${a.timeframe}-${a.direction}-${i}`}
                  href={`/research?symbol=${a.symbol}`}
                  className="block min-h-[44px] border-b border-line-subtle px-3 py-2 transition-colors last:border-b-0 hover:bg-surface-hover"
                  onClick={() => setOpen(false)}
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold text-fg-primary">{a.symbol}</span>
                    <span className={cn('rounded px-1.5 py-0.5 text-[11px] capitalize', alertChipClass(a))}>
                      {alertBadgeLabel(a)}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center gap-1 text-[12px] text-fg-secondary">
                    {String(a.direction ?? '').trim().toUpperCase() === 'UP' ? (
                      <TrendingUp className="h-3 w-3 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden />
                    ) : (
                      <TrendingDown className="h-3 w-3 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
                    )}
                    {isSessionMove(a) ? `${a.symbol} ${alertSummary(a, today ?? usMarketDate())}` : alertSummary(a)}
                  </div>
                </Link>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  )
}
