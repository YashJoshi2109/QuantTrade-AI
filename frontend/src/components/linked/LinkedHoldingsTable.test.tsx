import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import LinkedHoldingsTable from './LinkedHoldingsTable'
import type { LinkedHolding } from '@/lib/linked'

const base: LinkedHolding = {
  account_id: 'a', symbol: 'AAPL', display_name: null, security_type: 'equity', quantity: 2, price: 10,
  market_value: 20, cost_basis: 15, currency: 'USD', option_underlying: null, option_type: null,
  option_strike: null, option_expiry: null, as_of: null,
}
const holdings: LinkedHolding[] = [
  base,
  { ...base, symbol: null, display_name: 'Acme Bond 2030', security_type: 'fixed income', market_value: 500 },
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

  it('renders stacked rows without a table in the stacked layout', () => {
    render(<LinkedHoldingsTable holdings={holdings} layout="stacked" />)
    expect(screen.queryByRole('table')).toBeNull()
    expect(screen.getByText('Acme Bond 2030')).toBeInTheDocument()
    expect(screen.getByText('AAPL 150C 2027-01-15')).toBeInTheDocument()
  })
})
