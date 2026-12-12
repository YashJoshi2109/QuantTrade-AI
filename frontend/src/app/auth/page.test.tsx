import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AuthApiError, NETWORK_ERROR_MESSAGE } from '@/lib/authErrors'

const login = vi.fn()
const register = vi.fn()
const sendOtp = vi.fn()

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({
    login, register, googleVerify: vi.fn(), loginWithToken: vi.fn(),
    user: null, isAuthenticated: false, isLoading: false,
  }),
}))
vi.mock('@/lib/auth', () => ({ sendOtp: (...a: unknown[]) => sendOtp(...a) }))
vi.mock('@/lib/passkey', () => ({
  registerPasskey: vi.fn(), isPasskeySupported: () => Promise.resolve(false),
}))
vi.mock('@/components/loading/PrefetchEngine', () => ({ usePrefetchAuthPages: () => () => {} }))
vi.mock('./components/AuthBrandPanel', () => ({ AuthBrandPanel: () => null }))
vi.mock('./components/PasskeyButton', () => ({ PasskeyButton: () => null }))
vi.mock('@/components/TurnstileWidget', () => ({ default: () => null }))

import AuthPage from './page'

beforeEach(() => {
  login.mockReset(); register.mockReset(); sendOtp.mockReset()
  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => { cb(0); return 0 })
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

function submitButton(): HTMLButtonElement {
  // The mode tab is also called "Sign In"; the form's submit button is the one to press.
  return document.querySelector('form button[type="submit"]') as HTMLButtonElement
}

async function openEmailForm(mode: 'signin' | 'signup' = 'signin') {
  render(<AuthPage />)
  if (mode === 'signup') fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }))
  fireEvent.click(await screen.findByRole('button', { name: /Continue with Email/ }))
  return screen.findByLabelText('Email address')
}

describe('sign in', () => {
  it('blocks an empty submit with field messages and focuses the email field', async () => {
    const email = await openEmailForm()
    fireEvent.click(submitButton())
    expect((await screen.findByText('Enter your email address.')).closest('[role="alert"]')).not.toBeNull()
    expect(screen.getByText('Enter your password.')).toBeInTheDocument()
    expect(email).toHaveAttribute('aria-invalid', 'true')
    expect(email.getAttribute('aria-describedby')).toContain('auth-email-error')
    expect(document.activeElement).toBe(email)
    expect(login).not.toHaveBeenCalled()
  })

  it('rejects a malformed email before any request', async () => {
    const email = await openEmailForm()
    fireEvent.change(email, { target: { value: 'jane@example' } })
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'whatever' } })
    fireEvent.click(submitButton())
    expect(await screen.findByText(/valid email address/)).toBeInTheDocument()
    expect(login).not.toHaveBeenCalled()
  })

  it('trims/lowercases the email and shows the server message on 401', async () => {
    login.mockRejectedValue(new AuthApiError('Invalid email or password', 401))
    const email = await openEmailForm()
    fireEvent.change(email, { target: { value: '  Jane@Example.com ' } })
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'whatever' } })
    await act(async () => { fireEvent.click(submitButton()) })
    expect(login).toHaveBeenCalledWith('jane@example.com', 'whatever', undefined)
    const alerts = await screen.findAllByRole('alert')
    expect(alerts.some((a) => a.textContent?.includes('Invalid email or password'))).toBe(true)
  })

  it('shows the network message when the server is unreachable', async () => {
    login.mockRejectedValue(new TypeError('Failed to fetch'))
    const email = await openEmailForm()
    fireEvent.change(email, { target: { value: 'jane@example.com' } })
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'x' } })
    await act(async () => { fireEvent.click(submitButton()) })
    expect(await screen.findByText(NETWORK_ERROR_MESSAGE)).toBeInTheDocument()
  })
})

describe('sign up', () => {
  it('lists every missing piece and focuses the first invalid field', async () => {
    await openEmailForm('signup')
    fireEvent.click(screen.getByRole('button', { name: /Set Up Passkey/ }))
    expect(await screen.findByText('Enter your full name.')).toBeInTheDocument()
    expect(screen.getByText('Choose a username.')).toBeInTheDocument()
    expect(screen.getByText('Enter your email address.')).toBeInTheDocument()
    expect(screen.getByText('Enter a password.')).toBeInTheDocument()
    expect(screen.getByText(/Accept the Terms/)).toBeInTheDocument()
    expect(document.activeElement).toBe(screen.getByLabelText('Full Name'))
    expect(register).not.toHaveBeenCalled()
  })

  it('validates the email before sending a code, and pins a 409 on the email field', async () => {
    const email = await openEmailForm('signup')
    fireEvent.click(screen.getByRole('button', { name: /Send verification code/ }))
    expect(await screen.findByText('Enter your email address.')).toBeInTheDocument()
    expect(sendOtp).not.toHaveBeenCalled()

    sendOtp.mockRejectedValue(new AuthApiError('This email is already registered. Please sign in instead.', 409, 'email'))
    fireEvent.change(email, { target: { value: 'Taken@Example.com' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Send verification code/ })) })
    expect(sendOtp).toHaveBeenCalledWith('taken@example.com')
    await waitFor(() => expect(email).toHaveAttribute('aria-invalid', 'true'))
    expect(screen.getByText(/already registered/)).toBeInTheDocument()
  })

  it('keeps Continue disabled until all 6 digits are entered', async () => {
    sendOtp.mockResolvedValue(undefined)
    const email = await openEmailForm('signup')
    fireEvent.change(email, { target: { value: 'new@example.com' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Send verification code/ })) })
    const cont = await screen.findByRole('button', { name: /Continue/ })
    expect(cont).toBeDisabled()
    const digits = screen.getAllByLabelText(/OTP digit/)
    fireEvent.change(digits[0], { target: { value: '12345' } })
    expect(cont).toBeDisabled()
    fireEvent.change(digits[5], { target: { value: '6' } })
    await waitFor(() => expect(screen.getByText('Code entered')).toBeInTheDocument())
  })
})
