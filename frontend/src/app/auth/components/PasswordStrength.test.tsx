import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { PasswordStrength } from './PasswordStrength'

afterEach(cleanup)

describe('PasswordStrength checklist', () => {
  it('shows every rule before anything is typed', () => {
    render(<PasswordStrength password="" id="rules" />)
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(5)
    expect(items[0]).toHaveTextContent('At least 12 characters')
    expect(items[0]).toHaveTextContent('(required)')
  })

  it('only says Strong when every rule passes', () => {
    const { rerender } = render(<PasswordStrength password="abcdefghijk1" />)
    expect(screen.queryByText('Strong')).toBeNull()
    rerender(<PasswordStrength password="S3cure-pass!" />)
    expect(screen.getByText('Strong')).toBeInTheDocument()
    expect(screen.getAllByText(/\(done\)/)).toHaveLength(5)
  })
})
