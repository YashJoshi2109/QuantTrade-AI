'use client'

import { useState, type KeyboardEvent } from 'react'
import { Search } from 'lucide-react'
import { FREQUENT_BROKERS, filterBrokers, sortBrokers, type Broker } from '@/lib/linked'
import { usePressGuard } from '@/lib/pressGuard'
import { StatusRegion } from './ui'

const rowCls =
  'flex min-h-11 w-full items-center justify-between gap-3 rounded-xl px-3 py-2 text-left text-sm text-fg-primary transition-colors duration-base ease-standard hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500 aria-disabled:cursor-not-allowed aria-disabled:text-fg-muted aria-disabled:hover:bg-transparent'

function Row({ broker, onPick }: { broker: Broker; onPick: (b: Broker) => void }) {
  // aria-disabled, not disabled: the row stays reachable and is announced as unavailable.
  const unavailable = broker.status !== 'available'
  const chip = broker.status === 'linked' ? 'Connected' : broker.status === 'waitlist' ? 'At capacity' : null
  return (
    <li>
      <button
        type="button"
        className={rowCls}
        aria-disabled={unavailable ? 'true' : undefined}
        onClick={(e) => {
          if (unavailable) {
            e.preventDefault()
            return
          }
          onPick(broker)
        }}
      >
        <span className="min-w-0 truncate" title={broker.name}>{broker.name}</span>{' '}
        {chip && (
          <span className={`shrink-0 text-xs ${broker.status === 'linked' ? 'font-medium text-emerald-700 dark:text-emerald-400' : 'text-fg-muted'}`}>{chip}</span>
        )}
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

  // Enter picks the one result you can actually choose.
  const onSearchKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key !== 'Enter' || !searching) return
    const available = results.filter((b) => b.status === 'available')
    if (available.length === 1) {
      e.preventDefault()
      onPick(available[0])
    }
  }

  const noMatch = searching && results.length === 0
  const announce = !searching ? '' : noMatch ? 'No brokerage matches that search.' : `${results.length} ${results.length === 1 ? 'brokerage matches' : 'brokerages match'}`
  return (
    <div {...guard}>
      <label className="relative block">
        <span className="sr-only">Search brokerages</span>
        <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-fg-muted" aria-hidden />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={onSearchKey}
          placeholder="Search brokerages"
          className="min-h-11 w-full rounded-xl border border-slate-500 bg-surface-raised pl-9 pr-3 text-sm text-fg-primary placeholder:text-fg-muted focus-visible:outline focus-visible:outline-2 focus-visible:outline-indigo-500 dark:border-slate-400"
        />
      </label>
      <StatusRegion className={noMatch ? 'mt-4 text-sm text-fg-muted' : 'sr-only'}>{announce}</StatusRegion>
      {searching ? (
        results.length > 0 && <ul className="mt-3">{results.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
      ) : (
        <>
          {popular.length > 0 && (
            <>
              <h4 className="mb-1 mt-4 px-3 text-xs font-medium text-fg-muted">Most used</h4>
              <ul>{popular.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
            </>
          )}
          {rest.length > 0 && (
            <>
              <h4 className="mb-1 mt-4 px-3 text-xs font-medium text-fg-muted">All brokerages</h4>
              <ul>{rest.map((b) => <Row key={b.slug} broker={b} onPick={onPick} />)}</ul>
            </>
          )}
        </>
      )}
    </div>
  )
}
