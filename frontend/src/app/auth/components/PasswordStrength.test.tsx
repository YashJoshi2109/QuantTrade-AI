import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { PasswordStrength } from './PasswordStrength'

afterEach(cleanup)

describe('PasswordStrength checklist', () => {
  it('shows every rule before anything is typed', () => {
    render(<PasswordStrength password="" id="rules" />)
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(6)                        // length + "3 of these" heading + 4 types
    expect(items[0]).toHaveTextContent('At least 8 characters')
    expect(items[0]).toHaveTextContent('(required)')
    expect(items[1]).toHaveTextContent('And at least 3 of these (0/4)')
  })

  it('only says Strong when every rule passes', () => {
    const { rerender } = render(<PasswordStrength password="abcdefgh" />)
    expect(screen.queryByText('Strong')).toBeNull()
    rerender(<PasswordStrength password="S3cure-pass!" />)
    expect(screen.getByText('Strong')).toBeInTheDocument()
    expect(screen.getAllByText(/\(done\)/)).toHaveLength(5)
  })
})
