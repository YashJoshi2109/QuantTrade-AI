import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import LinkedHoldingsTable from './LinkedHoldingsTable'
import type { LinkedHolding } from '@/lib/linked'

const base: LinkedHolding = {
  account_id: 'a', institution_name: null, symbol: 'AAPL', display_name: null, security_type: 'equity', quantity: 2, price: 10,
  market_value: 20, cost_basis: 15, currency: 'USD', option_underlying: null, option_type: null,
  option_strike: null, option_expiry: null, as_of: null,
}
const holdings: LinkedHolding[] = [
  base,
  { ...base, symbol: null, display_name: 'Acme Bond 2030', security_type: 'fixed_income', market_value: 500 },
  {
    ...base, symbol: null, security_type: 'option', option_underlying: 'AAPL', option_type: 'call',
    option_strike: 150, option_expiry: '2027-01-15', market_value: 90,
  },
]

afterEach(cleanup)

describe('LinkedHoldingsTable', () => {
  it('shows display_name for a null symbol and a formatted option label', () => {
    render(<LinkedHoldingsTable holdings={holdings} />)
    expect(screen.getByText('Acme Bond 2030')).toBeInTheDocument()
    expect(screen.getByText('AAPL 150C 2027-01-15')).toBeInTheDocument()
    expect(screen.getByText('Read-only. Informational only, not investment advice.')).toBeInTheDocument()
  })

  it('has the required columns and sorts by value descending', () => {
    render(<LinkedHoldingsTable holdings={holdings} />)
    for (const h of ['Symbol / name', 'Type', 'Quantity', 'Price', 'Value', 'Cost basis']) {
      expect(screen.getByRole('columnheader', { name: h })).toBeInTheDocument()
    }
    const rows = screen.getAllByRole('row').slice(1)
    expect(rows[0]).toHaveTextContent('Acme Bond 2030')
    expect(rows[1]).toHaveTextContent('AAPL 150C 2027-01-15')
    expect(rows[2]).toHaveTextContent('AAPL')
  })

  it('shows readable type labels, never the raw enum', () => {
    const mixed = [{ ...base, security_type: 'mutual_fund' }, { ...base, security_type: 'etf', symbol: 'VTI' }]
    for (const layout of ['table', 'stacked'] as const) {
      const { unmount } = render(<LinkedHoldingsTable holdings={[...holdings, ...mixed]} layout={layout} />)
      for (const label of ['Fixed income', 'Mutual fund', 'ETF', 'Option', 'Equity']) {
        expect(screen.getAllByText(new RegExp(`^${label}`)).length).toBeGreaterThan(0)
      }
      expect(document.body.textContent).not.toMatch(/_|Etf|fixed income/)
      unmount()
    }
  })

  it('labels each holding with its institution on desktop and mobile', () => {
    const two = [{ ...base, institution_name: 'Fidelity' }, { ...base, institution_name: 'Tartan Bank', market_value: 30 }]
    for (const layout of ['table', 'stacked'] as const) {
      const { unmount } = render(<LinkedHoldingsTable holdings={two} layout={layout} />)
      expect(screen.getByText(/Tartan Bank/)).toBeInTheDocument()
      expect(screen.getByText(/Fidelity/)).toBeInTheDocument()
      unmount()
    }
  })

  it('renders stacked rows without a table in the stacked layout', () => {
    render(<LinkedHoldingsTable holdings={holdings} layout="stacked" />)
    expect(screen.queryByRole('table')).toBeNull()
    expect(screen.getByText('Acme Bond 2030')).toBeInTheDocument()
    expect(screen.getByText('AAPL 150C 2027-01-15')).toBeInTheDocument()
  })

  it('table: caption, row headers, focusable scroll region', () => {
    render(<LinkedHoldingsTable holdings={holdings} />)
    expect(screen.getByRole('table', { name: 'Linked brokerage holdings, sorted by value' })).toBeInTheDocument()
    const region = screen.getByRole('region', { name: 'Holdings' })
    expect(region).toHaveAttribute('tabindex', '0')
    expect(screen.getByRole('rowheader', { name: /Acme Bond 2030/ })).toBeInTheDocument()
  })

  it('stacked: the market value is announced as a value', () => {
    render(<LinkedHoldingsTable holdings={holdings} layout="stacked" />)
    expect(screen.getAllByText('Value', { exact: false }).some((n) => n.className.includes('sr-only'))).toBe(true)
  })

  it('shows "As of" only when the server sent a time', () => {
    const { rerender } = render(<LinkedHoldingsTable holdings={holdings} />)
    expect(screen.queryByText(/^As of/)).toBeNull()
    rerender(<LinkedHoldingsTable holdings={holdings} asOf="2026-11-30T14:15:00" />)
    expect(screen.getByText(/^As of Nov 30, 2026/)).toBeInTheDocument()
  })
})
