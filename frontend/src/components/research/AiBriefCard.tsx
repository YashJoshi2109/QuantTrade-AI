'use client'

/**
 * Research page header card (desktop + mobile): the same nightly AI stock brief
 * the /stocks/{SYMBOL} page server-renders, fetched client-side.
 */
import { useQuery } from '@tanstack/react-query'
import StockBrief from '@/components/stocks/StockBrief'
import { fetchBriefState } from '@/lib/stockBrief'

export function useStockBrief(symbol: string | null | undefined) {
  const sym = (symbol || '').toUpperCase()
  return useQuery({
    queryKey: ['stock-brief', 'v3', sym],
    queryFn: ({ signal }) => fetchBriefState(sym, signal),
    enabled: !!sym,
    staleTime: 10 * 60_000,
    retry: 1,
  })
}

export default function AiBriefCard({ symbol, compact = false }: { symbol: string; compact?: boolean }) {
  const q = useStockBrief(symbol)
  if (q.isLoading) {
    return (
      <div className={`rs-card ${compact ? 'p-3.5' : 'p-4'} animate-pulse`} aria-busy="true" aria-label="Loading AI summary">
        <div className="h-4 w-40 rounded bg-surface-hover" />
        <div className="mt-3 h-3 w-full rounded bg-surface-hover" />
        <div className="mt-2 h-3 w-5/6 rounded bg-surface-hover" />
      </div>
    )
  }
  return <StockBrief symbol={symbol.toUpperCase()} brief={q.data?.brief ?? null} emptyText={q.data?.emptyText} insights={q.data?.insights ?? null} context="research" compact={compact} />
}
