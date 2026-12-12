import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { OtpInput } from './OtpInput'

afterEach(cleanup)

function boxes() {
  return screen.getAllByLabelText(/OTP digit/) as HTMLInputElement[]
}

describe('OtpInput', () => {
  it('fills every box from a pasted 6-digit code, whichever box has focus', () => {
    const onComplete = vi.fn()
    render(<OtpInput onComplete={onComplete} onResend={() => {}} />)
    fireEvent.paste(boxes()[3], { clipboardData: { getData: () => '123 456' } })
    expect(boxes().map((b) => b.value).join('')).toBe('123456')
    expect(onComplete).toHaveBeenCalledWith('123456')
  })

  it('spreads an OS-autofilled code typed into the first box', () => {
    const onComplete = vi.fn()
    render(<OtpInput onComplete={onComplete} onResend={() => {}} />)
    fireEvent.change(boxes()[0], { target: { value: '654321' } })
    expect(boxes().map((b) => b.value).join('')).toBe('654321')
    expect(onComplete).toHaveBeenCalledWith('654321')
    expect(boxes()[0]).toHaveAttribute('autocomplete', 'one-time-code')
  })

  it('ignores non-digits and reports partial codes', () => {
    const onChange = vi.fn()
    const onComplete = vi.fn()
    render(<OtpInput onComplete={onComplete} onChange={onChange} onResend={() => {}} />)
    fireEvent.change(boxes()[0], { target: { value: 'a' } })
    expect(boxes()[0].value).toBe('')
    fireEvent.change(boxes()[0], { target: { value: '7' } })
    expect(onChange).toHaveBeenLastCalledWith('7')
    expect(onComplete).not.toHaveBeenCalled()
  })

  it('announces the error and links it to the boxes', () => {
    render(<OtpInput onComplete={() => {}} onResend={() => {}} error="Invalid or expired verification code" />)
    const alert = screen.getByRole('alert')
    expect(alert).toHaveTextContent('Invalid or expired verification code')
    for (const b of boxes()) {
      expect(b).toHaveAttribute('aria-invalid', 'true')
      expect(b.getAttribute('aria-describedby')).toBe(alert.id)
    }
  })
})
