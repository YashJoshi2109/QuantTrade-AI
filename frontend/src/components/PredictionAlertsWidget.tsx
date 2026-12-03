'use client'

import { useQuery, keepPreviousData } from '@tanstack/react-query'
import Link from 'next/link'
import { Activity, Target } from 'lucide-react'
import TickerLogo from '@/components/TickerLogo'
import { fetchPredictionAlerts } from '@/lib/api'
import { useAlertsToday } from '@/lib/useAlertsToday'
import { formatPercent } from '@/lib/format'
import {
  alertBadgeLabel,
  alertChipClass,
  alertSummary,
  alertsEmptyText,
  alertsHeading,
  isLiveMove,
  isSessionMove,
  moveText,
} from '@/lib/predictionAlertCopy'

/**
 * Home alerts widget. With no promoted model it lists moves that already
 * happened today (neutral icon, "Live quotes" chip, no confidence); model
 * alerts keep the forecast presentation. The heading comes from the full
 * fetched list, the same as the header bell, so the two cannot disagree.
 */
export default function PredictionAlertsWidget({ contextSymbols }: { contextSymbols?: Set<string> }) {
  const alertDirectionUp = (d: string | undefined) =>
    String(d ?? '')
      .trim()
      .toLowerCase() === 'up'

  const { data: alerts = [], isLoading, dataUpdatedAt } = useQuery({
    queryKey: ['predictionAlerts'],
    queryFn: () => fetchPredictionAlerts(0.65, 2.0),
    refetchInterval: 90_000,
    staleTime: 45_000,
    placeholderData: keepPreviousData,
  })

  const today = useAlertsToday(dataUpdatedAt)
  // Rows actually shown (symbol scope, then the 6-row cut). Icon, chip and confidence
  // column describe these rows. The heading uses the full fetched list, as the bell does:
  // it is either the generic "Alerts" or true for every subset, so it cannot contradict the rows.
  const scoped =
    contextSymbols?.size && contextSymbols.size > 0 ? alerts.filter((a) => contextSymbols.has(a.symbol)) : alerts
  const display = (contextSymbols?.size && contextSymbols.size > 0 && scoped.length === 0 ? alerts : scoped).slice(0, 6)
  const hasRows = !isLoading && display.length > 0
  const forecastRows = hasRows && display.some((a) => !isSessionMove(a))
  const rowsLive = hasRows && !forecastRows && display.every((a) => isLiveMove(a, today))
  const HeaderIcon = forecastRows ? Target : Activity

  return (
    <div className="hud-panel h-full flex flex-col">
      <div className="p-4 border-b border-line-subtle flex items-center justify-between shrink-0">
        <div className="flex items-center gap-2">
          <HeaderIcon className={forecastRows ? 'w-4 h-4 text-violet-400' : 'w-4 h-4 text-fg-secondary'} />
          <h3 className="font-bold text-fg-primary text-sm">{isLoading ? 'Alerts' : alertsHeading(alerts, today)}</h3>
          {/* No chip until there are rows. "LIVE QUOTES" only while the session is in progress; after the close nothing says live. */}
          {hasRows &&
            (forecastRows ? (
              <span className="px-1.5 py-0.5 text-[9px] bg-violet-500/20 text-violet-400 rounded font-bold">LIVE</span>
            ) : rowsLive ? (
              <span className="px-1.5 py-0.5 text-[9px] bg-surface-raised text-fg-muted rounded font-bold">
                LIVE QUOTES
              </span>
            ) : null)}
        </div>
        <Link
          href="/research"
          className="text-[10px] text-violet-400 hover:text-fg-primary font-medium transition-colors"
        >
          Research →
        </Link>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-line-subtle">
        {isLoading ? (
          <div className="p-4 space-y-3">
            {[1, 2, 3].map((i) => (
              <div key={i} className="h-10 rounded bg-surface-hover animate-pulse" />
            ))}
          </div>
        ) : (() => {
            if (display.length === 0) {
              return (
                <div className="flex flex-col items-center justify-center h-full py-8 text-center px-4">
                  <Activity className="w-8 h-8 text-fg-muted mb-2" />
                  <p className="text-fg-muted text-xs">{alertsEmptyText()}</p>
                </div>
              )
            }
            return display.map((alert, idx) => (
              <Link
                prefetch={false}
                key={`${alert.symbol}-${idx}`}
                href={`/research?symbol=${alert.symbol}`}
                className="flex items-start gap-2.5 p-3 hover:bg-surface-hover transition-colors group"
              >
                <TickerLogo symbol={alert.symbol} companyName={alert.name} size={24} className="mt-0.5 shrink-0" />
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-1.5">
                    <span className="font-bold text-fg-primary text-xs group-hover:text-violet-400 transition-colors font-mono">
                      {alert.symbol}
                    </span>
                    <span className={`px-1 py-0.5 text-[8px] font-bold rounded border ${alertChipClass(alert)}`}>
                      {alertBadgeLabel(alert).toUpperCase()}
                    </span>
                    <span
                      className={`text-[9px] font-bold ${
                        alertDirectionUp(alert.direction) ? 'text-emerald-400' : 'text-red-400'
                      }`}
                    >
                      {alertDirectionUp(alert.direction) ? '▲' : '▼'}{' '}
                      {isSessionMove(alert)
                        ? moveText(alert).replace(/^[+-]/, '')
                        : formatPercent(alert.expected_return, 1)}
                    </span>
                  </div>
                  <p className="text-[10px] text-fg-muted line-clamp-1 mt-0.5">
                    {isSessionMove(alert) ? `${alert.symbol} ${alertSummary(alert, today)}` : alert.message}
                  </p>
                </div>
                {!isSessionMove(alert) && typeof alert.confidence === 'number' && (
                  <div className="text-right shrink-0">
                    <div className="text-xs font-bold font-mono text-violet-400">
                      {Math.round(alert.confidence * 100)}%
                    </div>
                    <div className="text-[9px] text-fg-muted">conf</div>
                  </div>
                )}
              </Link>
            ))
          })()}
      </div>
    </div>
  )
}
