'use client'

/**
 * Glass card with a titled list of label / value rows (research Company Folio):
 * "Size & growth", "Earnings & cash flow", "Valuation & leverage",
 * "Balance sheet & ownership". Each row can carry a plain-language ⓘ meaning.
 */
import type { ReactNode } from 'react'
import { InfoTip } from '@/components/ui/info-tip'
import { cn } from '@/lib/utils'

export interface MetricRow {
  label: string
  value: string
  /** Plain-language meaning shown in the ⓘ popover. */
  hint?: string
  tone?: 'up' | 'down' | null
}

export function MetricGroupCard({ icon, title, rows, testId }: { icon: ReactNode; title: string; rows: MetricRow[]; testId?: string }) {
  if (rows.length === 0) return null
  return (
    <section className="qt-glass relative overflow-hidden rounded-2xl p-4" data-testid={testId}>
      <span aria-hidden className="pointer-events-none absolute inset-x-6 top-0 h-px bg-gradient-to-r from-transparent via-coral/50 to-transparent" />
      <h5 className="mb-2 flex items-center gap-2 text-[13px] font-semibold text-fg-primary">
        <span className="grid h-7 w-7 place-items-center rounded-lg bg-coral/10 text-coral">{icon}</span>
        {title}
      </h5>
      <ul className="divide-y divide-line-subtle">
        {rows.map((m) => (
          <li key={m.label} className="flex items-center justify-between gap-3 py-2">
            <span className="flex min-w-0 items-center gap-1 text-[12px] text-fg-muted">
              <span className="truncate">{m.label}</span>
              {m.hint && <InfoTip title={m.label} meaning={m.hint} />}
            </span>
            <span className={cn(
              'shrink-0 font-mono text-[13px] font-semibold tabular-nums',
              m.tone === 'up' ? 'text-emerald-600 dark:text-emerald-400' : m.tone === 'down' ? 'text-coral' : 'text-fg-primary',
            )}>
              {m.value}
            </span>
          </li>
        ))}
      </ul>
    </section>
  )
}
