/**
 * Shared client-side rules for sign-in, sign-up and password reset.
 *
 * Mirrors backend/app/services/auth_validation.py — keep the two in step.
 * The client shows these rules as a live checklist and blocks bad input
 * before any request; the server enforces the same rules.
 *
 * Every validator returns a human message, or null when the value is fine.
 */

export const PASSWORD_MIN_LENGTH = 8
/** At least this many character types (upper / lower / number / special). */
export const PASSWORD_MIN_CLASSES = 3
/** bcrypt reads at most 72 bytes; the server rejects longer passwords. */
export const PASSWORD_MAX_BYTES = 72
export const USERNAME_MIN_LENGTH = 3
export const USERNAME_MAX_LENGTH = 30
export const FULL_NAME_MAX_LENGTH = 80
export const OTP_LENGTH = 6

const USERNAME_PATTERN = /^[a-z0-9_.-]+$/
// Angle brackets and control characters have no place in a display name.
// eslint-disable-next-line no-control-regex
const FULL_NAME_FORBIDDEN = /[<>\u0000-\u001f\u007f]/
// Practical format check; the server's EmailStr is the final word.
const EMAIL_PATTERN = /^[^\s@]+@[^\s@.]+(\.[^\s@.]+)*\.[^\s@.]{2,}$/

// ── Email ────────────────────────────────────────────────────────────────────

export function normalizeEmail(value: string): string {
  return value.trim().toLowerCase()
}

export function validateEmail(value: string): string | null {
  const email = value.trim()
  if (!email) return 'Enter your email address.'
  if (email.length > 254 || !EMAIL_PATTERN.test(email)) {
    return 'Enter a valid email address, like name@example.com.'
  }
  return null
}

// ── Password ─────────────────────────────────────────────────────────────────

export interface PasswordRule {
  id: 'length' | 'upper' | 'lower' | 'number' | 'special'
  label: string
  met: boolean
}

function utf8Length(value: string): number {
  return new TextEncoder().encode(value).length
}

/** The checklist shown under every new-password field: length is required,
 *  plus at least PASSWORD_MIN_CLASSES of the four character types. */
export function passwordRules(password: string): PasswordRule[] {
  return [
    { id: 'length', label: `At least ${PASSWORD_MIN_LENGTH} characters`, met: password.length >= PASSWORD_MIN_LENGTH },
    { id: 'upper', label: 'Uppercase letter (A–Z)', met: /[A-Z]/.test(password) },
    { id: 'lower', label: 'Lowercase letter (a–z)', met: /[a-z]/.test(password) },
    { id: 'number', label: 'Number (0–9)', met: /[0-9]/.test(password) },
    { id: 'special', label: 'Special character (!@#$…)', met: /[^A-Za-z0-9]/.test(password) },
  ]
}

const CLASS_IDS = ['upper', 'lower', 'number', 'special'] as const

/** How many of the four character types the password uses. */
export function passwordClassCount(password: string): number {
  return passwordRules(password).filter((r) => (CLASS_IDS as readonly string[]).includes(r.id) && r.met).length
}

/** For sign-up and reset: 8+ characters and at least 3 of the 4 character types. */
export function validateNewPassword(password: string): string | null {
  if (!password) return 'Enter a password.'
  if (password.length < PASSWORD_MIN_LENGTH) return `Password must be at least ${PASSWORD_MIN_LENGTH} characters.`
  if (utf8Length(password) > PASSWORD_MAX_BYTES) {
    return `Password is too long. Use at most ${PASSWORD_MAX_BYTES} characters.`
  }
  if (passwordClassCount(password) < PASSWORD_MIN_CLASSES) {
    return 'Password must mix at least 3 of: uppercase letters, lowercase letters, numbers and special characters (like ! @ # or $).'
  }
  return null
}

export function isPasswordValid(password: string): boolean {
  return validateNewPassword(password) === null
}

/** For sign-in: presence only — older accounts may predate the current rules. */
export function validateLoginPassword(password: string): string | null {
  return password ? null : 'Enter your password.'
}

export function validatePasswordConfirm(password: string, confirm: string): string | null {
  if (!confirm) return 'Re-enter your new password.'
  return password === confirm ? null : "Passwords don't match."
}

// ── Username / full name ─────────────────────────────────────────────────────

export function normalizeUsername(value: string): string {
  return value.trim().toLowerCase()
}

export function validateUsername(value: string): string | null {
  const name = normalizeUsername(value)
  if (!name) return 'Choose a username.'
  if (name.length < USERNAME_MIN_LENGTH) return `Username must be at least ${USERNAME_MIN_LENGTH} characters.`
  if (name.length > USERNAME_MAX_LENGTH) return `Username must be at most ${USERNAME_MAX_LENGTH} characters.`
  if (!USERNAME_PATTERN.test(name)) {
    return 'Username can only use letters, numbers, underscores (_), periods (.) and hyphens (-).'
  }
  if (name.endsWith('_bot')) return 'Usernames ending in _bot are reserved for automated accounts.'
  return null
}

export function normalizeFullName(value: string): string {
  return value.trim().split(/\s+/).filter(Boolean).join(' ')
}

export function validateFullName(value: string): string | null {
  const name = normalizeFullName(value)
  if (!name) return 'Enter your full name.'
  if (name.length > FULL_NAME_MAX_LENGTH) return `Full name must be at most ${FULL_NAME_MAX_LENGTH} characters.`
  if (FULL_NAME_FORBIDDEN.test(name)) return "Full name can't contain < or > characters."
  return null
}

// ── One-time code ────────────────────────────────────────────────────────────

/** Keep digits only, capped at the code length (handles pasted "123 456"). */
export function sanitizeOtp(value: string): string {
  return value.replace(/\D/g, '').slice(0, OTP_LENGTH)
}

export function isCompleteOtp(value: string): boolean {
  return new RegExp(`^\\d{${OTP_LENGTH}}$`).test(value)
}

export function validateOtp(value: string): string | null {
  if (!value) return `Enter the ${OTP_LENGTH}-digit code from your email.`
  return isCompleteOtp(value) ? null : `Enter all ${OTP_LENGTH} digits of the code.`
}
