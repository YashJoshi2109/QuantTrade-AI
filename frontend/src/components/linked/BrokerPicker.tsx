'use client'

import { useState } from 'react'
import { Search } from 'lucide-react'
import { FREQUENT_BROKERS, filterBrokers, sortBrokers, type Broker } from '@/lib/linked'
import { usePressGuard } from '@/lib/pressGuard'

const rowCls =
  'flex min-h-11 w-full items-center justify-between gap-3 rounded-xl px-3 py-2 text-left text-sm text-fg-primary transition-colors duration-base ease-standard hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500 disabled:cursor-not-allowed disabled:text-fg-muted disabled:hover:bg-transparent'

function Row({ broker, onPick }: { broker: Broker; onPick: (b: Broker) => void }) {
  const disabled = broker.status !== 'available'
  return (
    <li>
      <button type="button" className={rowCls} disabled={disabled} onClick={() => onPick(broker)}>
        <span className="min-w-0 truncate">{broker.name}</span>
        {broker.status === 'linked' && <span className="shrink-0 text-xs font-medium text-emerald-700 dark:text-emerald-400">Linked</span>}
        {broker.status === 'waitlist' && <span className="shrink-0 text-xs text-fg-muted">At capacity</span>}
      </button>
    </li>
  )
}

/** Searchable broker list: most-used six first, then everything else. */
export default function BrokerPicker({ brokers, onPick }: { brokers: Broker[]; onPick: (b: Broker) => void }) {
  const [query, setQuery] = useState('')
  // A row picks only on its own click, never on a click carried over from the
  // control that opened the sheet or from the step before (Back).
  const guard = usePressGuard()
  const sorted = sortBrokers(brokers)
  const searching = query.trim().length > 0
  const results = filterBrokers(sorted, query)
  const popular = sorted.filter((b) => (FREQUENT_BROKERS as readonly string[]).includes(b.slug))
  const rest = sorted.filter((b) => !(FREQUENT_BROKERS as readonly string[]).includes(b.slug))
  return (
    <div {...guard}>
      <label className="relative block">
        <span className="sr-only">Search brokerages</span>
        <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-muted" aria-hidden />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search brokerages"
          className="min-h-11 w-full rounded-xl border border-line-default bg-surface-raised pl-9 pr-3 text-sm text-fg-primary placeholder:text-fg-muted focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500"
        />
      </label>
      {searching ? (
        results.length ? (
          <ul className="mt-3">{results.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
        ) : (
          <p className="mt-4 text-sm text-fg-muted">No brokerage matches that search.</p>
        )
      ) : (
        <>
          {popular.length > 0 && (
            <>
              <h3 className="mb-1 mt-4 px-3 text-xs font-medium text-fg-muted">Most used</h3>
              <ul>{popular.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
            </>
          )}
          {rest.length > 0 && (
            <>
              <h3 className="mb-1 mt-4 px-3 text-xs font-medium text-fg-muted">All brokers</h3>
              <ul>{rest.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
            </>
          )}
        </>
      )}
    </div>
  )
}
