/**
 * Turn auth API failures into one specific, human message.
 *
 * - String `detail` from the server is shown as-is (it is already written
 *   for people, e.g. "Username already taken", 404 "No account found…").
 * - FastAPI 422 arrays (`detail: [{loc, msg}]`) show the first `msg`, minus
 *   Pydantic's "Value error, " prefix — never "[object Object]".
 * - 429 says how long to wait (server text, else Retry-After).
 * - A failed fetch (offline, DNS, CORS) gets NETWORK_ERROR_MESSAGE.
 */

import { parseRetryAfter } from './httpError'

export const NETWORK_ERROR_MESSAGE = "Can't reach QuantTrade right now. Check your connection and try again."

export type AuthField = 'email' | 'password' | 'username' | 'fullName' | 'otp' | 'confirmPassword'

export class AuthApiError extends Error {
  readonly status: number
  /** The form field the error belongs to, when it can be told. */
  readonly field: AuthField | null

  constructor(message: string, status: number, field: AuthField | null = null) {
    super(message)
    this.name = 'AuthApiError'
    this.status = status
    this.field = field
  }
}

const LOC_FIELDS: Record<string, AuthField> = {
  email: 'email',
  password: 'password',
  new_password: 'password',
  username: 'username',
  full_name: 'fullName',
  otp: 'otp',
}

function cleanPydanticMsg(msg: string): string {
  const text = msg.replace(/^Value error,\s*/i, '').trim()
  if (/valid email address/i.test(text)) return 'Enter a valid email address, like name@example.com.'
  if (/^field required$/i.test(text)) return 'Please fill in all required fields.'
  return text
}

interface DetailInfo { message: string | null; field: AuthField | null }

/** Read a FastAPI `detail` (string | [{loc,msg}] | {msg|message}) into plain words. */
export function readDetail(detail: unknown): DetailInfo {
  if (typeof detail === 'string') {
    const message = detail.trim() || null
    return { message, field: message ? fieldFromText(message) : null }
  }
  if (Array.isArray(detail)) {
    for (const item of detail) {
      if (item && typeof item === 'object' && typeof (item as { msg?: unknown }).msg === 'string') {
        const loc = (item as { loc?: unknown }).loc
        const last = Array.isArray(loc) ? String(loc[loc.length - 1]) : ''
        return { message: cleanPydanticMsg((item as { msg: string }).msg), field: LOC_FIELDS[last] ?? null }
      }
      if (typeof item === 'string' && item.trim()) return { message: item.trim(), field: fieldFromText(item) }
    }
    return { message: null, field: null }
  }
  if (detail && typeof detail === 'object') {
    const o = detail as { msg?: unknown; message?: unknown }
    const text = typeof o.msg === 'string' ? o.msg : typeof o.message === 'string' ? o.message : null
    return { message: text ? cleanPydanticMsg(text) : null, field: text ? fieldFromText(text) : null }
  }
  return { message: null, field: null }
}

function fieldFromText(text: string): AuthField | null {
  const t = text.toLowerCase()
  // Deliberately vague sign-in failure: don't pin it on either field.
  if (t.includes('email or password')) return null
  if (t.includes('already registered') || t.includes('no account found')) return 'email'
  if (t.includes('verification code') || t.includes('6 digits')) return 'otp'
  if (t.includes('username')) return 'username'
  if (t.includes('full name')) return 'fullName'
  if (t.includes('password')) return 'password'
  if (t.includes('email')) return 'email'
  return null
}

function waitText(ms: number): string {
  const s = Math.max(1, Math.ceil(ms / 1000))
  if (s < 90) return `${s} second${s === 1 ? '' : 's'}`
  const m = Math.ceil(s / 60)
  return `${m} minute${m === 1 ? '' : 's'}`
}

const STATUS_FALLBACKS: Record<number, string> = {
  400: "That request couldn't be completed. Check the details and try again.",
  401: 'Incorrect email or password.',
  403: "This account can't sign in right now. Contact support if this keeps happening.",
  404: "We couldn't find that. Check the details and try again.",
  409: 'An account with these details already exists.',
  422: 'Some details look invalid. Check the form and try again.',
}
const SERVER_FALLBACK = 'QuantTrade is having trouble right now. Please try again in a few minutes.'

/** Build an AuthApiError from a non-2xx response's status, parsed body and Retry-After header. */
export function authErrorFrom(
  status: number,
  body: unknown,
  retryAfter?: string | null,
  fallback?: string,
): AuthApiError {
  const detail = body && typeof body === 'object' ? (body as { detail?: unknown }).detail : undefined
  const { message, field } = readDetail(detail)

  if (status === 429) {
    if (message && /\d/.test(message)) return new AuthApiError(message, status, field)
    const ms = parseRetryAfter(retryAfter ?? null)
    const text = ms != null
      ? `Too many attempts. Please wait ${waitText(ms)} and try again.`
      : 'Too many attempts. Please wait a minute and try again.'
    return new AuthApiError(text, status, field)
  }
  if (message) return new AuthApiError(message, status, field)
  if (status >= 500) return new AuthApiError(SERVER_FALLBACK, status)
  return new AuthApiError(STATUS_FALLBACKS[status] ?? fallback ?? STATUS_FALLBACKS[400], status)
}

/** Read a fetch Response (JSON or not) into an AuthApiError. */
export async function authErrorFromResponse(response: Response, fallback?: string): Promise<AuthApiError> {
  let body: unknown = null
  const ct = response.headers.get('content-type') ?? ''
  if (ct.includes('application/json')) {
    try { body = await response.json() } catch { body = null }
  }
  return authErrorFrom(response.status, body, response.headers.get('Retry-After'), fallback)
}

function isNetworkFailure(err: unknown): boolean {
  if (typeof TypeError !== 'undefined' && err instanceof TypeError) return true
  const msg = err instanceof Error ? err.message : ''
  return /failed to fetch|networkerror|load failed|network request failed/i.test(msg)
}

/** The message to show for anything an auth call threw. */
export function authErrorMessage(err: unknown, fallback = 'Something went wrong. Please try again.'): string {
  if (err instanceof AuthApiError) return err.message
  if (isNetworkFailure(err)) return NETWORK_ERROR_MESSAGE
  if (err instanceof Error) {
    const m = err.message?.trim()
    if (m && m !== '[object Object]') return m
  }
  return fallback
}

export function authErrorField(err: unknown): AuthField | null {
  return err instanceof AuthApiError ? err.field : null
}

/** Wrap fetch so a network failure becomes a readable AuthApiError (status 0). */
export async function authFetch(input: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init)
  } catch {
    throw new AuthApiError(NETWORK_ERROR_MESSAGE, 0)
  }
}
