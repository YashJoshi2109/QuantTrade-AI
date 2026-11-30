import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import BrokerPicker from './BrokerPicker'
import type { Broker } from '@/lib/linked'

const brokers: Broker[] = [
  { slug: 'zions', name: 'Zions', provider: null, status: 'waitlist' },
  { slug: 'fidelity', name: 'Fidelity', provider: 'plaid', status: 'linked' },
  { slug: 'robinhood', name: 'Robinhood', provider: 'plaid', status: 'available' },
  { slug: 'ally', name: 'Ally Invest', provider: 'plaid', status: 'available' },
]

afterEach(cleanup)

describe('BrokerPicker', () => {
  it('disables waitlist brokers and does not call onPick for them', () => {
    const onPick = vi.fn()
    render(<BrokerPicker brokers={brokers} onPick={onPick} />)
    const row = screen.getByRole('button', { name: /Zions/ })
    expect(row).toHaveAttribute('aria-disabled', 'true')
    expect(row).not.toBeDisabled()
    expect(row).toHaveAccessibleName('Zions At capacity')
    fireEvent.click(row)
    expect(onPick).not.toHaveBeenCalled()
  })

  it('marks connected brokers and lists frequent brokers before the rest', () => {
    render(<BrokerPicker brokers={brokers} onPick={() => {}} />)
    expect(screen.getByRole('button', { name: /Fidelity/ })).toHaveTextContent('Connected')
    const names = screen.getAllByRole('button').map((x) => x.textContent ?? '')
    expect(names.findIndex((t) => t.includes('Robinhood'))).toBeLessThan(names.findIndex((t) => t.includes('Ally')))
  })

  it('filters by search and picks an available broker', () => {
    const onPick = vi.fn()
    render(<BrokerPicker brokers={brokers} onPick={onPick} />)
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'ally' } })
    expect(screen.queryByText('Robinhood')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Ally Invest/ }))
    expect(onPick).toHaveBeenCalledWith(expect.objectContaining({ slug: 'ally' }))
  })
})
