/**
 * AI stock brief card. Presentational and hook-free, so the same markup is
 * server-rendered on /stocks/{SYMBOL} (in the HTML crawlers get) and rendered
 * client-side in the Research page header (desktop + mobile, AiBriefCard).
 */
import { ExternalLink, History, Sparkles } from 'lucide-react'
import { InsightsView } from '@/components/insights/InsightsView'
import type { StockInsights } from '@/lib/stockInsights'
import {
  BRIEF_EMPTY_TEXT, briefAsOfLabel, briefSources, citationChipLabel, citationHref, citationTitle, isExternal,
  type BriefCitation, type BriefLinkContext, type StockBrief as Brief,
} from '@/lib/stockBrief'

interface Props {
  symbol: string
  brief: Brief | null
  context: BriefLinkContext
  /** tighter spacing for the mobile Research layout */
  compact?: boolean
  className?: string
  /** Empty-state copy from the API (next run / paused); defaults to BRIEF_EMPTY_TEXT. */
  emptyText?: string
  /** Filing-insights preview, shown instead of the empty state when no nightly brief is published. */
  insights?: StockInsights | null
}

function Chip({ c, symbol, context }: { c: BriefCitation; symbol: string; context: BriefLinkContext }) {
  const href = citationHref(c, symbol, context)
  const cls = 'inline-flex max-w-full items-center gap-1 rounded-full border border-line-default bg-surface-hover/60 px-2 py-0.5 text-[11px] font-medium leading-4 text-fg-secondary'
  const label = citationChipLabel(c)
  if (!href) return <span className={cls} title={citationTitle(c)} data-citation={c.id}>{label}</span>
  const ext = isExternal(href)
  return (
    <a
      href={href}
      title={citationTitle(c)}
      data-citation={c.id}
      className={`${cls} hover:border-indigo-400 hover:text-fg-primary`}
      {...(ext ? { target: '_blank', rel: 'nofollow noopener' } : {})}
    >
      <span className="truncate">{label}</span>
      {ext && <ExternalLink className="h-3 w-3 shrink-0" aria-hidden />}
    </a>
  )
}

function Chips({ items, symbol, context }: { items: BriefCitation[]; symbol: string; context: BriefLinkContext }) {
  if (!items.length) return null
  return (
    <span className="mt-1 flex flex-wrap gap-1" aria-label="Sources">
      {items.map((c) => <Chip key={c.id} c={c} symbol={symbol} context={context} />)}
    </span>
  )
}

export default function StockBrief({ symbol, brief, context, compact = false, className = '', emptyText = BRIEF_EMPTY_TEXT, insights = null }: Props) {
  const pad = compact ? 'p-3.5' : 'p-4 md:p-6'
  const head = (
    <h2 id="ai-brief" className={`flex items-center gap-2 font-semibold text-fg-primary ${compact ? 'text-[15px]' : 'text-lg md:text-xl'}`}>
      <Sparkles className="h-4 w-4 text-indigo-500" aria-hidden />
      {symbol} AI summary
    </h2>
  )

  if (!brief && insights && insights.status === 'ok') {
    return (
      <section aria-label={`${symbol} AI summary from SEC filings`} className={`rs-card ${pad} ${className}`} data-testid="stock-brief-insights">
        <InsightsView doc={insights} headingLevel="h2" only={['summary', 'changes']} compact={compact} returnTo={`/research?symbol=${encodeURIComponent(symbol)}`} />
        <p className="mt-2 text-[12px] leading-relaxed text-fg-muted">
          The nightly market summary is not published for this stock yet, so this one comes from its latest SEC filings.{' '}
          <a href={`/research?symbol=${encodeURIComponent(symbol)}`} className="font-medium text-blue-600 underline-offset-2 hover:underline dark:text-sky-400">
            See every section on the Research page
          </a>
        </p>
      </section>
    )
  }

  if (!brief) {
    return (
      <section aria-labelledby="ai-brief" className={`rs-card ${pad} ${className}`} data-testid="stock-brief-empty">
        {head}
        <p className="mt-2 text-[13px] leading-relaxed text-fg-muted">{emptyText}</p>
      </section>
    )
  }

  const sources = briefSources(brief)
  const asOf = briefAsOfLabel(brief.as_of)
  return (
    <section aria-labelledby="ai-brief" className={`rs-card ${pad} ${className}`} data-testid="stock-brief">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        {head}
        <p className="text-[12px] text-fg-muted">
          AI summary · as of <time dateTime={brief.as_of}>{asOf}</time> ·{' '}
          <a href="#ai-brief-sources" className="underline-offset-2 hover:underline">{sources.length} source{sources.length === 1 ? '' : 's'}</a>
        </p>
      </div>

      <ul className={`mt-3 ${compact ? 'space-y-2.5' : 'space-y-3'}`}>
        {brief.bullets.map((b) => (
          <li key={b.topic} className="flex gap-2.5" data-topic={b.topic}>
            <span className="mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full bg-indigo-500" aria-hidden />
            <div className="min-w-0">
              <p className={`${compact ? 'text-[13px]' : 'text-[14px] md:text-[15px]'} leading-relaxed text-fg-secondary`}>
                <span className="font-semibold text-fg-primary">{b.label}: </span>{b.text}
              </p>
              <Chips items={b.citations} symbol={brief.symbol} context={context} />
            </div>
          </li>
        ))}
      </ul>

      {brief.changed && (
        <div className="mt-3 flex gap-2.5 rounded-xl bg-indigo-500/[0.07] px-3 py-2.5" data-topic="changed">
          <History className="mt-0.5 h-4 w-4 shrink-0 text-indigo-500" aria-hidden />
          <div className="min-w-0">
            <p className="text-[13px] leading-relaxed text-fg-secondary">
              <span className="font-semibold text-fg-primary">What changed since yesterday: </span>{brief.changed.text}
            </p>
            <Chips items={brief.changed.citations} symbol={brief.symbol} context={context} />
          </div>
        </div>
      )}

      <details id="ai-brief-sources" className="mt-3 text-[12px] text-fg-muted">
        <summary className="cursor-pointer select-none font-medium hover:text-fg-primary">Sources ({sources.length})</summary>
        <ol className="mt-2 list-decimal space-y-1 pl-5">
          {sources.map((c) => {
            const href = citationHref(c, brief.symbol, context)
            return (
              <li key={c.id}>
                {href ? (
                  <a href={href} className="text-blue-600 underline-offset-2 hover:underline dark:text-sky-400"
                    {...(isExternal(href) ? { target: '_blank', rel: 'nofollow noopener' } : {})}>{c.label}</a>
                ) : c.label}
                {c.source ? <span> · {c.source}</span> : null}
                {c.as_of ? <span> · {c.as_of.slice(0, 10)}</span> : null}
              </li>
            )
          })}
        </ol>
      </details>

      <p className="mt-2 text-[11px] text-fg-muted">
        Built only from the data on this page and checked against it before publishing. Not investment advice.
      </p>
    </section>
  )
}
