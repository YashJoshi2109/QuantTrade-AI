'use client'

/**
 * Client wrapper: fetches the insights document (react-query, so a symbol is
 * fetched once per session and shared by every place that shows it) and picks
 * the loading / error / empty / content state.
 */
import { useQuery } from '@tanstack/react-query'
import { InsightsError, InsightsSkeleton, InsightsView, type InsightsHeadingLevel } from './InsightsView'
import { fetchInsights, InsightsFetchError, type StockInsights } from '@/lib/stockInsights'
import { getUser } from '@/lib/auth'

export function useStockInsights(symbol: string | null | undefined, enabled = true) {
  const sym = (symbol || '').toUpperCase()
  // The document differs for signed-in users, so sign-in state is part of the cache key.
  const signedIn = !!getUser()
  return useQuery<StockInsights, InsightsFetchError>({
    queryKey: ['stock-insights', 'v2', sym, signedIn ? 'in' : 'out'],
    queryFn: ({ signal }) => fetchInsights(sym, signal),
    enabled: !!sym && enabled,
    staleTime: 30 * 60_000,
    retry: (n, err) => n < 1 && !(err instanceof InsightsFetchError && err.status >= 400 && err.status < 500),
  })
}

function errorText(e: unknown): string {
  if (e instanceof InsightsFetchError) {
    if (e.status === 429) return 'You have reached the daily AI limit. Try again tomorrow.'
    if (e.status === 503) return 'AI features are paused for today. Try again later.'
    return e.message
  }
  return 'Filing insights could not be loaded. Check your connection and try again.'
}

export default function InsightsPanel({
  symbol, headingLevel = 'h3', compact = false, returnTo,
}: { symbol: string; headingLevel?: InsightsHeadingLevel; compact?: boolean; returnTo?: string }) {
  const q = useStockInsights(symbol)
  if (q.isLoading) return <InsightsSkeleton compact={compact} />
  if (q.isError || !q.data) return <InsightsError message={errorText(q.error)} onRetry={() => q.refetch()} retrying={q.isFetching} />
  return <InsightsView doc={q.data} headingLevel={headingLevel} compact={compact} returnTo={returnTo} />
}
