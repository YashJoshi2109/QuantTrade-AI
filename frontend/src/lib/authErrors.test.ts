import { describe, expect, it, vi, afterEach } from 'vitest'
import {
  AuthApiError, NETWORK_ERROR_MESSAGE, authErrorField, authErrorFrom, authErrorFromResponse,
  authErrorMessage, authFetch, readDetail,
} from './authErrors'

afterEach(() => { vi.unstubAllGlobals() })

describe('readDetail', () => {
  it('passes string details through', () => {
    expect(readDetail('Username already taken')).toEqual({ message: 'Username already taken', field: 'username' })
  })
  it('turns a FastAPI 422 array into its first msg, without the Pydantic prefix', () => {
    const detail = [
      { loc: ['body', 'password'], msg: 'Value error, Password must be at least 12 characters.', type: 'value_error' },
      { loc: ['body', 'username'], msg: 'Value error, Choose a username.', type: 'value_error' },
    ]
    expect(readDetail(detail)).toEqual({ message: 'Password must be at least 12 characters.', field: 'password' })
  })
  it('rewrites the raw email-validator message', () => {
    const detail = [{ loc: ['body', 'email'], msg: 'value is not a valid email address: An email address must have an @-sign.' }]
    expect(readDetail(detail)).toEqual({ message: 'Enter a valid email address, like name@example.com.', field: 'email' })
  })
  it('pins text details on the right field', () => {
    expect(readDetail('Invalid email or password').field).toBeNull()
    expect(readDetail('Email already registered. Sign in instead, or reset your password.').field).toBe('email')
    expect(readDetail('This email is already registered. Please sign in instead.').field).toBe('email')
    expect(readDetail('Invalid or expired verification code. Please request a new one.').field).toBe('otp')
    expect(readDetail('Password must include a number (0-9).').field).toBe('password')
  })
  it('maps new_password to the password field', () => {
    expect(readDetail([{ loc: ['body', 'new_password'], msg: 'x' }]).field).toBe('password')
  })
  it('handles empty / odd shapes', () => {
    expect(readDetail(undefined).message).toBeNull()
    expect(readDetail([]).message).toBeNull()
    expect(readDetail({ message: 'Nope' }).message).toBe('Nope')
  })
})

describe('authErrorFrom', () => {
  it('never produces [object Object] for a 422', () => {
    const err = authErrorFrom(422, { detail: [{ loc: ['body', 'otp'], msg: 'Value error, Verification code must be exactly 6 digits.' }] })
    expect(err.message).toBe('Verification code must be exactly 6 digits.')
    expect(err.field).toBe('otp')
    expect(err.message).not.toContain('[object')
  })
  it('surfaces 409 and 404 server text verbatim', () => {
    expect(authErrorFrom(409, { detail: 'Username already taken' }).message).toBe('Username already taken')
    const nf = 'No account found with this email. Check the address or create an account.'
    expect(authErrorFrom(404, { detail: nf }).message).toBe(nf)
    expect(authErrorFrom(404, { detail: nf }).field).toBe('email')
  })
  it('shows the wait time for 429', () => {
    expect(authErrorFrom(429, { detail: 'Please wait 12 seconds before requesting another code' }).message)
      .toBe('Please wait 12 seconds before requesting another code')
    expect(authErrorFrom(429, { detail: 'Too many requests' }, '45').message)
      .toBe('Too many attempts. Please wait 45 seconds and try again.')
    expect(authErrorFrom(429, null, '600').message).toBe('Too many attempts. Please wait 10 minutes and try again.')
    expect(authErrorFrom(429, null).message).toBe('Too many attempts. Please wait a minute and try again.')
  })
  it('falls back to status-specific words when the body has no detail', () => {
    expect(authErrorFrom(401, {}).message).toBe('Incorrect email or password.')
    expect(authErrorFrom(403, null).message).toMatch(/can't sign in/)
    expect(authErrorFrom(409, null).message).toMatch(/already exists/)
    expect(authErrorFrom(422, null).message).toMatch(/invalid/)
    expect(authErrorFrom(503, null).message).toMatch(/try again in a few minutes/)
    expect(authErrorFrom(502, '<html>').message).toMatch(/try again in a few minutes/)
  })
  it('keeps 503 server text when it has some', () => {
    expect(authErrorFrom(503, { detail: "We couldn't send the verification email right now." }).message)
      .toBe("We couldn't send the verification email right now.")
  })
})

describe('authErrorFromResponse', () => {
  it('reads JSON bodies and ignores HTML ones', async () => {
    const json = new Response(JSON.stringify({ detail: 'Invalid email or password' }), {
      status: 401, headers: { 'content-type': 'application/json' },
    })
    expect((await authErrorFromResponse(json)).message).toBe('Invalid email or password')
    const html = new Response('<html>Bad gateway</html>', { status: 502, headers: { 'content-type': 'text/html' } })
    expect((await authErrorFromResponse(html)).message).toMatch(/try again in a few minutes/)
  })
})

describe('authErrorMessage / authFetch', () => {
  it('maps a failed fetch to the network message', async () => {
    expect(authErrorMessage(new TypeError('Failed to fetch'))).toBe(NETWORK_ERROR_MESSAGE)
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Load failed')))
    const err = await authFetch('/x').catch((e) => e)
    expect(err).toBeInstanceOf(AuthApiError)
    expect(authErrorMessage(err)).toBe(NETWORK_ERROR_MESSAGE)
  })
  it('uses AuthApiError text and field, else the fallback', () => {
    const e = new AuthApiError('Username already taken', 409, 'username')
    expect(authErrorMessage(e)).toBe('Username already taken')
    expect(authErrorField(e)).toBe('username')
    expect(authErrorMessage(new Error('[object Object]'), 'Fallback')).toBe('Fallback')
    expect(authErrorMessage(null, 'Fallback')).toBe('Fallback')
    expect(authErrorField(new Error('x'))).toBeNull()
  })
})
