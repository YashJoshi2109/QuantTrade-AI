/**
 * Structured filing insights (lib/stockInsights). Presentational and hook-free,
 * so one component serves the Research SEC panel, the AI Insights tab (desktop
 * and mobile) and the server-rendered /stocks brief card.
 *
 * Accessibility: each section is a labelled region with a heading and a list;
 * loading and error states announce through role="status" / role="alert";
 * nothing relies on colour alone; long text wraps (no horizontal scroll at 390px).
 */
import { AlertCircle, ExternalLink, Lock, RefreshCw, Sparkles } from 'lucide-react'
import { signInHref } from '@/lib/authRedirect'
import {
  generatorLabel, insightsDateLabel, sourceById,
  type InsightSection, type InsightSource, type SectionId, type StockInsights,
} from '@/lib/stockInsights'

export type InsightsHeadingLevel = 'h2' | 'h3'

interface ViewProps {
  doc: StockInsights
  /** Heading level of the card title; section headings sit one level below. */
  headingLevel?: InsightsHeadingLevel
  /** Only these sections (preview on the stock page); locked notice is then hidden. */
  only?: readonly SectionId[]
  compact?: boolean
  /** Path to return to after signing in. */
  returnTo?: string
  className?: string
  testId?: string
}

function SourceChip({ s }: { s: InsightSource }) {
  const label = s.kind === 'excerpt' ? s.label : s.form && s.filed ? `${s.form}, filed ${insightsDateLabel(s.filed)}` : s.label
  const cls = 'inline-flex max-w-full items-center gap-1 rounded-full border border-line-default bg-surface-hover/60 px-2 py-0.5 text-[11px] font-medium leading-4 text-fg-secondary'
  if (!s.url) return <span className={cls} data-source={s.id}><span className="truncate">{label}</span></span>
  return (
    <a href={s.url} target="_blank" rel="nofollow noopener" data-source={s.id} title={s.label}
      className={`${cls} hover:border-indigo-400 hover:text-fg-primary`}>
      <span className="truncate">{label}</span>
      <ExternalLink className="h-3 w-3 shrink-0" aria-hidden />
      <span className="sr-only"> (opens in a new tab)</span>
    </a>
  )
}

function Section({ s, doc, level, compact }: { s: InsightSection; doc: StockInsights; level: 'h3' | 'h4'; compact: boolean }) {
  const H = level
  const sources = sourceById(doc)
  const id = `ins-${doc.symbol}-${s.id}`.replace(/[^A-Za-z0-9_-]/g, '_')
  return (
    <section aria-labelledby={id} data-section={s.id} data-status={s.status}>
      <H id={id} className={`font-semibold text-fg-primary ${compact ? 'text-[13px]' : 'text-[14px]'}`}>{s.title}</H>
      {s.status === 'ok' ? (
        <ul className="mt-1.5 space-y-2">
          {s.points.map((p, i) => {
            const chips = p.source_ids.map((x) => sources.get(x)).filter((x): x is InsightSource => !!x)
            return (
              <li key={i} className="flex gap-2.5" data-origin={p.origin}>
                <span className="mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full bg-indigo-500" aria-hidden />
                <div className="min-w-0">
                  <p className={`${compact ? 'text-[13px]' : 'text-[14px]'} break-words leading-relaxed text-fg-secondary`}>{p.text}</p>
                  {chips.length > 0 && (
                    <span className="mt-1 flex flex-wrap gap-1" aria-label="Sources for this point">
                      {chips.map((c) => <SourceChip key={c.id} s={c} />)}
                    </span>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      ) : (
        <p className="mt-1 text-[13px] leading-relaxed text-fg-muted">{s.note || 'Not available from the filings we have.'}</p>
      )}
    </section>
  )
}

export function InsightsView({ doc, headingLevel = 'h3', only, compact = false, returnTo, className = '', testId }: ViewProps) {
  const H = headingLevel
  const sub = headingLevel === 'h2' ? 'h3' : 'h4'
  const { badge, note } = generatorLabel(doc.generator)
  const asOf = insightsDateLabel(doc.as_of)
  const shown = doc.sections.filter((s) => !only || only.includes(s.id))
  const open = shown.filter((s) => s.status !== 'locked')
  const locked = doc.sections.filter((s) => s.status === 'locked')
  const unavailable = doc.status === 'unavailable'
  const titleId = `ins-title-${doc.symbol}`.replace(/[^A-Za-z0-9_-]/g, '_')

  return (
    <div className={className} data-testid={testId ?? 'stock-insights'} data-status={doc.status} data-level={doc.access.level}>
      <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <H id={titleId} className={`flex items-center gap-2 font-semibold text-fg-primary ${compact ? 'text-[15px]' : 'text-base'}`}>
          <Sparkles className="h-4 w-4 text-indigo-500" aria-hidden />
          {doc.symbol} filing insights
        </H>
        {!unavailable && (
          <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-fg-muted">
            <span className="rounded-full border border-line-default px-2 py-0.5 font-medium text-fg-secondary" data-testid="insights-badge">{badge}</span>
            {asOf && <span>Latest filing: <time dateTime={doc.as_of ?? undefined}>{asOf}</time></span>}
          </p>
        )}
      </div>
      {!unavailable && note && <p className="mt-1 text-[12px] leading-relaxed text-fg-muted" data-testid="insights-note">{note}</p>}

      {unavailable ? (
        <p className="mt-2 text-[13px] leading-relaxed text-fg-secondary" data-testid="insights-unavailable">
          {doc.message || 'Filing-based insights are not available for this symbol.'}
        </p>
      ) : (
        <div className={`mt-3 ${compact ? 'space-y-3' : 'space-y-4'}`}>
          {open.map((s) => <Section key={s.id} s={s} doc={doc} level={sub} compact={compact} />)}
        </div>
      )}

      {!unavailable && !only && locked.length > 0 && (
        <div className="mt-4 rounded-xl border border-line-subtle bg-surface-hover/40 p-3" data-testid="insights-locked">
          <p className="flex items-center gap-1.5 text-[13px] font-semibold text-fg-primary">
            <Lock className="h-3.5 w-3.5" aria-hidden /> Sections for signed-in users
          </p>
          <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
            {doc.access.message || 'Sign in with a free account to see every section.'}
          </p>
          <ul className="mt-2 flex flex-wrap gap-1.5" aria-label="Hidden sections">
            {locked.map((s) => (
              <li key={s.id} className="rounded-full border border-line-default px-2 py-0.5 text-[11px] text-fg-secondary">{s.title}</li>
            ))}
          </ul>
          <a href={signInHref(returnTo)} className="mt-2.5 inline-flex min-h-[44px] items-center text-[13px] font-semibold text-blue-600 hover:underline dark:text-sky-400 sm:min-h-0">
            Sign in or create a free account
          </a>
        </div>
      )}

      {!unavailable && doc.sources.length > 0 && (
        <details className="mt-3 text-[12px] text-fg-muted" data-testid="insights-sources">
          <summary className="min-h-[24px] cursor-pointer select-none font-medium hover:text-fg-primary">Sources ({doc.sources.length})</summary>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            {doc.sources.map((s) => (
              <li key={s.id} className="break-words">
                {s.url ? (
                  <a href={s.url} target="_blank" rel="nofollow noopener" className="text-blue-600 underline-offset-2 hover:underline dark:text-sky-400">{s.label}</a>
                ) : s.label}
                {s.provider ? <span> · {s.provider}</span> : null}
              </li>
            ))}
          </ul>
        </details>
      )}

      <p className="mt-3 text-[11px] leading-relaxed text-fg-muted">{doc.disclaimer}</p>
    </div>
  )
}

/** Placeholder with the final layout; the wrapper announces loading once. */
export function InsightsSkeleton({ compact = false, label = 'Loading filing insights' }: { compact?: boolean; label?: string }) {
  return (
    <div role="status" aria-live="polite" aria-busy="true" data-testid="insights-loading">
      <span className="sr-only">{label}</span>
      <div className="animate-pulse motion-reduce:animate-none" aria-hidden>
        <div className="h-4 w-44 rounded bg-surface-hover" />
        {[0, 1, 2].map((i) => (
          <div key={i} className={compact ? 'mt-3' : 'mt-4'}>
            <div className="h-3.5 w-32 rounded bg-surface-hover" />
            <div className="mt-2 h-3 w-full rounded bg-surface-hover" />
            <div className="mt-1.5 h-3 w-5/6 rounded bg-surface-hover" />
          </div>
        ))}
      </div>
    </div>
  )
}

export function InsightsError({ message, onRetry, retrying = false }: { message?: string; onRetry?: () => void; retrying?: boolean }) {
  return (
    <div role="alert" className="flex flex-col gap-2 rounded-xl border border-line-subtle bg-surface-hover/40 p-3" data-testid="insights-error">
      <p className="flex items-start gap-2 text-[13px] leading-relaxed text-fg-secondary">
        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-amber-500" aria-hidden />
        <span>{message || 'Filing insights could not be loaded.'}</span>
      </p>
      {onRetry && (
        <button type="button" onClick={onRetry} disabled={retrying}
          className="inline-flex min-h-[44px] w-fit items-center gap-1.5 rounded-full border border-line-default px-3 text-[12px] font-semibold text-fg-secondary hover:text-fg-primary disabled:opacity-50 sm:min-h-[32px]">
          <RefreshCw className={`h-3.5 w-3.5 ${retrying ? 'animate-spin motion-reduce:animate-none' : ''}`} aria-hidden />
          {retrying ? 'Retrying' : 'Try again'}
        </button>
      )}
    </div>
  )
}
