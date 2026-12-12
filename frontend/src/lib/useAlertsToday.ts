import { useMemo } from 'react'
import { usMarketDate } from '@/lib/predictionAlertsSeen'

/**
 * US-market date for the alerts surfaces. Re-derived whenever the alerts query
 * delivers data (`dataUpdatedAt`), so a tab left open across midnight New York
 * time stops saying "today" for the previous session, and the widget and the
 * bell, which share the query, always agree.
 */
export function useAlertsToday(dataUpdatedAt: number): string {
  // eslint-disable-next-line react-hooks/exhaustive-deps
  return useMemo(() => usMarketDate(), [dataUpdatedAt])
}
