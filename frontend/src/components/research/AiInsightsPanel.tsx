'use client'

import { ChevronRight, Sparkles } from 'lucide-react'
import { CardSkeleton as Skeleton } from './ResearchCard'
import AskCopilotButton from '@/components/copilot/AskCopilotButton'
import { cn } from '@/lib/utils'
import { rulesReport, toneText, type TechnicalInputs, type TrendLabel } from '@/lib/researchTechnicals'
import { CardTitle, ResearchCard } from './ResearchCard'
import InsightsPanel from '@/components/insights/InsightsPanel'

const sentimentTone = (s: TrendLabel) => (s === 'Above its moving averages' ? 'up' : s === 'Below its moving averages' ? 'down' : 'neutral')

function SentimentPill({ sentiment }: { sentiment: TrendLabel }) {
  return (
    <span className={cn('rounded-full border border-line-subtle px-2.5 py-0.5 text-[11px] font-semibold', toneText(sentimentTone(sentiment)))}>
      {sentiment}
    </span>
  )
}

/**
 * Overview-tab AI summary: the rules-based technical snapshot (lib/researchTechnicals
 * rulesReport), not AI-written, with a link into the AI Insights tab.
 */
export function AiSummaryCard({
  symbol,
  inputs,
  quote,
  loading,
  onOpenInsights,
}: {
  symbol: string
  inputs: TechnicalInputs | null
  quote: { percent?: number | null; volume?: number | null }
  loading?: boolean
  onOpenInsights?: () => void
}) {
  const r = rulesReport(inputs, quote)
  return (
    <ResearchCard testId="ai-summary-card" busy={loading}>
      <CardTitle right={!loading && <SentimentPill sentiment={r.sentiment} />}>
        <span className="inline-flex items-center gap-1.5">
          <Sparkles className="h-4 w-4 text-blue-500" aria-hidden />
          Technical snapshot
        </span>
      </CardTitle>
      {loading ? (
        <div className="space-y-2">
          <Skeleton className="h-3 w-full" />
          <Skeleton className="h-3 w-11/12" />
          <Skeleton className="h-3 w-4/5" />
        </div>
      ) : (
        <div className="space-y-2 text-[13px] leading-relaxed text-fg-secondary">
          <p>{r.maSummary}</p>
          <p>{r.macdText}</p>
          {r.bullets.length > 0 && (
            <ul className="list-disc space-y-1 pl-5 tabular-nums">
              {r.bullets.map((b) => (
                <li key={b}>{b}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line-subtle pt-3">
        <p className="text-[11px] text-fg-muted">Rules-based read of {symbol} indicators. Informational only, not investment advice.</p>
        {onOpenInsights && (
          <button
            type="button"
            onClick={onOpenInsights}
            className="inline-flex items-center gap-1 text-[12px] font-semibold text-blue-600 hover:underline dark:text-blue-400"
          >
            Open AI Insights <ChevronRight className="h-3.5 w-3.5" aria-hidden />
          </button>
        )}
      </div>
    </ResearchCard>
  )
}

/**
 * AI Insights tab: the structured, checked filing insights document (same
 * component as the SEC panel and the stock page) plus the Copilot handoff.
 * The old streamed technical read asked the model for a Bullish/Bearish
 * stance, which this informational-only page must not publish, so it is gone.
 */
export function AiInsightsPanel({
  symbol,
  loading,
}: {
  symbol: string
  loading?: boolean
  inputs?: TechnicalInputs | null
  quote?: { price?: number | null; percent?: number | null; volume?: number | null }
}) {
  return (
    <ResearchCard testId="ai-insights-panel" busy={loading}>
      <InsightsPanel symbol={symbol} headingLevel="h3" returnTo={`/research?symbol=${encodeURIComponent(symbol)}`} />
      <div className="mt-4 flex flex-col gap-3 border-t border-line-subtle pt-3 sm:flex-row sm:items-center sm:justify-between">
        <p className="text-[11px] text-fg-muted">AI-generated from SEC filings. Not investment advice.</p>
        <AskCopilotButton symbol={symbol} variant="desktop" />
      </div>
    </ResearchCard>
  )
}
