'use client'

/**
 * Glass shell for one dashboard intelligence card. It owns the parts every
 * card needs to earn trust: a live/delayed/unavailable state with the data's
 * age (ticking), the source, a calm loading skeleton and an honest error that
 * keeps showing the last good data instead of blanking the card.
 */
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import type { LucideIcon } from 'lucide-react'
import { RefreshCw } from 'lucide-react'
import { useNow } from '@/components/status/SystemStatusProvider'
import { ago, isStale, type Tone } from '@/lib/marketIntel'
import { cn } from '@/lib/utils'

export const TONE_FG: Record<Tone, string> = {
  positive: 'text-emerald-700 dark:text-emerald-400',
  negative: 'text-red-600 dark:text-red-400',
  caution: 'text-amber-700 dark:text-amber-400',
  neutral: 'text-fg-secondary',
}
export const TONE_SOFT: Record<Tone, string> = {
  positive: 'bg-emerald-500/10 border-emerald-500/25',
  negative: 'bg-red-500/10 border-red-500/25',
  caution: 'bg-amber-500/10 border-amber-500/30',
  neutral: 'bg-slate-500/10 border-slate-500/20',
}

export interface FeedState {
  dataUpdatedAt: number
  isFetching: boolean
  isError: boolean
  hasData: boolean
  refetch: () => void
}

function LiveStatus({ feed, pollMs }: { feed: FeedState; pollMs: number }) {
  const now = useNow(5_000)
  const stale = isStale(feed.dataUpdatedAt, pollMs, now)
  const state = !feed.hasData ? (feed.isError ? 'down' : 'loading') : feed.isError || stale ? 'delayed' : 'live'
  const age = ago(feed.dataUpdatedAt, now)
  const dot = state === 'live' ? 'bg-emerald-500' : state === 'delayed' ? 'bg-amber-500' : state === 'down' ? 'bg-red-500' : 'bg-slate-400'
  const text = state === 'live' ? `Live · ${age}` : state === 'delayed' ? `Delayed · ${age}` : state === 'down' ? 'Unavailable' : 'Connecting'
  return (
    <span className="flex items-center gap-1.5 whitespace-nowrap text-[11px] text-fg-muted" aria-live="polite">
      <span className="relative flex h-1.5 w-1.5" aria-hidden>
        {state === 'live' && <span className={cn('absolute inline-flex h-full w-full rounded-full opacity-60 motion-safe:animate-ping', dot)} />}
        <span className={cn('relative inline-flex h-1.5 w-1.5 rounded-full', dot)} />
      </span>
      <span className="tabular-nums">{text}</span>
      {feed.isFetching && feed.hasData && <RefreshCw className="h-3 w-3 motion-safe:animate-spin" aria-label="Refreshing" />}
    </span>
  )
}

/** True while a scroll container has more content below the fold. */
function useMoreBelow() {
  const ref = useRef<HTMLDivElement>(null)
  const [more, setMore] = useState(false)
  const check = useCallback(() => {
    const el = ref.current
    if (el) setMore(el.scrollHeight - el.clientHeight - el.scrollTop > 4)
  }, [])
  useEffect(() => {
    const el = ref.current
    if (!el) return
    check()
    const ro = new ResizeObserver(check)
    ro.observe(el)
    if (el.firstElementChild) ro.observe(el.firstElementChild)
    return () => ro.disconnect()
  }, [check])
  return { ref, more, onScroll: check }
}

export default function IntelCard({
  title,
  icon: Icon,
  accent,
  source,
  feed,
  pollMs,
  toolbar,
  className,
  children,
  skeletonRows = 4,
  errorText,
}: {
  title: string
  icon: LucideIcon
  /** Tailwind text colour for the icon only; the card itself stays neutral. */
  accent: string
  source: string
  feed: FeedState
  pollMs: number
  toolbar?: ReactNode
  className?: string
  children: ReactNode
  skeletonRows?: number
  errorText: string
}) {
  const headingId = `intel-${title.toLowerCase().replace(/[^a-z]+/g, '-')}`
  const body = useMoreBelow()
  return (
    <section aria-labelledby={headingId} className={cn('qt-glass flex min-w-0 flex-col overflow-hidden rounded-2xl', className)}>
      <header className="flex items-center justify-between gap-3 px-4 pt-3.5 pb-2.5">
        <h3 id={headingId} className="flex min-w-0 items-center gap-2 text-[15px] font-semibold text-fg-primary">
          <Icon className={cn('h-4 w-4 shrink-0', accent)} aria-hidden />
          <span className="truncate">{title}</span>
        </h3>
        <LiveStatus feed={feed} pollMs={pollMs} />
      </header>
      {toolbar && <div className="px-4 pb-2">{toolbar}</div>}

      {/* Body scrolls inside the card when the card has a fixed height (desktop
          grid rows); a fade hints at more content below. */}
      <div className="relative min-h-0 flex-1">
      <div ref={body.ref} onScroll={body.onScroll} tabIndex={-1}
        className="qt-scroll-thin h-full overflow-y-auto overscroll-contain">
        {!feed.hasData && !feed.isError ? (
          <div className="space-y-2 px-4 pb-4 pt-1" aria-busy="true" aria-label={`Loading ${title}`}>
            {Array.from({ length: skeletonRows }).map((_, i) => (
              <div key={i} className="h-9 rounded-lg bg-surface-hover motion-safe:animate-pulse" />
            ))}
          </div>
        ) : !feed.hasData ? (
          <div className="mx-4 mb-4 rounded-xl border border-line-subtle px-3.5 py-3 text-[13px] text-fg-secondary" role="status">
            <p>{errorText}</p>
            <button type="button" onClick={feed.refetch} className="mt-2 inline-flex items-center gap-1.5 text-xs font-semibold text-sky-700 hover:underline dark:text-sky-400">
              <RefreshCw className="h-3 w-3" aria-hidden /> Try again now
            </button>
          </div>
        ) : (
          children
        )}
      </div>
      <div aria-hidden className={cn(
        'pointer-events-none absolute inset-x-0 bottom-0 h-10 bg-gradient-to-t from-[rgb(var(--surface-chrome))] to-transparent transition-opacity duration-200',
        body.more ? 'opacity-80' : 'opacity-0',
      )} />
      </div>

      <footer className="mt-auto flex items-center justify-between gap-2 border-t border-line-subtle px-4 py-2 text-[11px] text-fg-muted">
        <span className="truncate">Source: {source}</span>
        {feed.isError && feed.hasData && <span className="shrink-0 text-amber-700 dark:text-amber-400">Showing last update</span>}
      </footer>
    </section>
  )
}

/** react-query result -> FeedState (one place, so every card behaves the same). */
export function feedOf(q: { dataUpdatedAt: number; isFetching: boolean; isError: boolean; data: unknown; refetch: () => unknown }, hasData?: boolean): FeedState {
  return {
    dataUpdatedAt: q.dataUpdatedAt,
    isFetching: q.isFetching,
    isError: q.isError,
    hasData: hasData ?? q.data != null,
    refetch: () => { void q.refetch() },
  }
}
