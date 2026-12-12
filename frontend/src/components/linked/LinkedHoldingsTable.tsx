'use client'

import { fmtDateTime, fmtMoney, fmtQty } from '@/lib/portfolio'
import { READ_ONLY_CAPTION, holdingTitle, securityTypeLabel, sortHoldings, type LinkedHolding } from '@/lib/linked'

/**
 * Read-only holdings from linked brokerage accounts, sorted by value.
 * layout="table" for desktop, "stacked" for phones (no horizontal scroll).
 */
export default function LinkedHoldingsTable({
  holdings,
  layout = 'table',
  asOf,
}: {
  holdings: LinkedHolding[]
  layout?: 'table' | 'stacked'
  /** ISO time of the newest successful sync, when the server says. */
  asOf?: string | null
}) {
  const rows = sortHoldings(holdings)
  const key = (h: LinkedHolding, i: number) => `${h.account_id}-${holdingTitle(h)}-${i}`
  return (
    <div>
      {layout === 'table' ? (
        <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Holdings">
          <table className="w-full text-sm">
            <caption className="sr-only">Linked brokerage holdings, sorted by value</caption>
            <thead>
              <tr className="border-b border-line-subtle text-left text-xs text-fg-muted">
                <th scope="col" className="px-3 py-2 font-medium">Symbol / name</th>
                <th scope="col" className="px-3 py-2 font-medium">Type</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Quantity</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Price</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Value</th>
                <th scope="col" className="px-3 py-2 text-right font-medium">Cost basis</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((h, i) => (
                <tr key={key(h, i)} className="border-b border-line-subtle last:border-0">
                  <th scope="row" className="px-3 py-2.5 text-left font-normal">
                    <span className="block font-medium text-fg-primary">{holdingTitle(h)}</span>
                    {h.institution_name && <span className="block text-xs text-fg-muted">{h.institution_name}</span>}
                  </th>
                  <td className="px-3 py-2.5 text-fg-secondary">{securityTypeLabel(h.security_type)}</td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-fg-secondary">{fmtQty(h.quantity)}</td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-fg-secondary">{fmtMoney(h.price)}</td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-fg-primary">{fmtMoney(h.market_value)}</td>
                  <td className="px-3 py-2.5 text-right tabular-nums text-fg-secondary">{fmtMoney(h.cost_basis)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <ul className="divide-y divide-line-subtle">
          {rows.map((h, i) => (
            <li key={key(h, i)} className="py-3">
              <div className="flex items-baseline justify-between gap-3">
                <span className="min-w-0 break-words text-sm font-semibold text-fg-primary">{holdingTitle(h)}</span>
                <span className="shrink-0 text-sm tabular-nums text-fg-primary"><span className="sr-only">Value </span>{fmtMoney(h.market_value)}</span>
              </div>
              <p className="mt-0.5 break-words text-xs text-fg-muted">
                {securityTypeLabel(h.security_type)}
                {h.institution_name && <> · {h.institution_name}</>}
              </p>
              <dl className="mt-1.5 grid grid-cols-3 gap-2 text-xs">
                <div className="min-w-0 break-words"><dt className="text-fg-muted">Quantity</dt><dd className="tabular-nums text-fg-secondary">{fmtQty(h.quantity)}</dd></div>
                <div className="min-w-0 break-words"><dt className="text-fg-muted">Price</dt><dd className="tabular-nums text-fg-secondary">{fmtMoney(h.price)}</dd></div>
                <div className="min-w-0 break-words"><dt className="text-fg-muted">Cost basis</dt><dd className="tabular-nums text-fg-secondary">{fmtMoney(h.cost_basis)}</dd></div>
              </dl>
            </li>
          ))}
        </ul>
      )}
      {asOf && fmtDateTime(asOf) !== '—' && <p className="mt-3 text-xs text-fg-muted">As of {fmtDateTime(asOf)}</p>}
      <p className={`${asOf ? 'mt-1' : 'mt-3'} text-xs text-fg-muted`}>{READ_ONLY_CAPTION}</p>
    </div>
  )
}
