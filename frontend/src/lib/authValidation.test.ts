import { describe, expect, it } from 'vitest'
import {
  isCompleteOtp, isPasswordValid, normalizeEmail, normalizeFullName, normalizeUsername,
  passwordRules, sanitizeOtp, validateEmail, validateFullName, validateLoginPassword,
  validateNewPassword, validateOtp, validatePasswordConfirm, validateUsername,
} from './authValidation'

describe('email', () => {
  it('trims and lowercases', () => {
    expect(normalizeEmail('  Jane@Example.COM ')).toBe('jane@example.com')
  })
  it('asks for an email when empty or blank', () => {
    expect(validateEmail('')).toBe('Enter your email address.')
    expect(validateEmail('   ')).toBe('Enter your email address.')
  })
  it('rejects malformed addresses with a clear example', () => {
    for (const bad of ['jane', 'jane@', 'jane@example', 'jane@example.', 'ja ne@example.com', '@example.com', 'a@@b.com']) {
      expect(validateEmail(bad), bad).toMatch(/valid email address/)
    }
  })
  it('accepts normal addresses, with surrounding spaces', () => {
    for (const ok of ['jane@example.com', ' jane.doe+qt@mail.example.co.uk ', 'a@b.io']) {
      expect(validateEmail(ok), ok).toBeNull()
    }
  })
})

describe('new password', () => {
  it('exposes the five-rule checklist', () => {
    const rules = passwordRules('abc')
    expect(rules.map((r) => r.id)).toEqual(['length', 'upper', 'lower', 'number', 'special'])
    expect(rules.find((r) => r.id === 'lower')?.met).toBe(true)
    expect(rules.find((r) => r.id === 'length')?.met).toBe(false)
  })
  it('names the first unmet rule', () => {
    expect(validateNewPassword('')).toBe('Enter a password.')
    expect(validateNewPassword('Ab1!')).toMatch(/at least 8/)
    expect(validateNewPassword('alllowercase')).toMatch(/at least 3 of/)
    expect(validateNewPassword('12345678!!')).toMatch(/at least 3 of/)
  })
  it('8+ characters with 3 of the 4 character types is enough', () => {
    expect(isPasswordValid('Ab1')).toBe(false)
    expect(isPasswordValid('Password1')).toBe(true)      // upper + lower + number
    expect(isPasswordValid('password1!')).toBe(true)     // lower + number + special
    expect(isPasswordValid('password12')).toBe(false)    // only two types
  })
  it('caps at 72 bytes like the server (bcrypt)', () => {
    expect(validateNewPassword('Aa1!' + 'x'.repeat(68))).toBeNull()
    expect(validateNewPassword('Aa1!' + 'x'.repeat(69))).toMatch(/too long/)
    expect(validateNewPassword('Aa1!' + '€'.repeat(25))).toMatch(/too long/)
  })
  it('sign-in only checks presence', () => {
    expect(validateLoginPassword('')).toBe('Enter your password.')
    expect(validateLoginPassword('short')).toBeNull()
  })
  it('confirm must match', () => {
    expect(validatePasswordConfirm('S3cure-pass!', '')).toMatch(/Re-enter/)
    expect(validatePasswordConfirm('S3cure-pass!', 'S3cure-pass?')).toBe("Passwords don't match.")
    expect(validatePasswordConfirm('S3cure-pass!', 'S3cure-pass!')).toBeNull()
  })
})

describe('username', () => {
  it('normalizes', () => {
    expect(normalizeUsername('  Trader_1 ')).toBe('trader_1')
  })
  it('enforces length, characters and the reserved suffix', () => {
    expect(validateUsername('')).toBe('Choose a username.')
    expect(validateUsername('ab')).toMatch(/at least 3/)
    expect(validateUsername('a'.repeat(31))).toMatch(/at most 30/)
    expect(validateUsername('no spaces')).toMatch(/only use letters/)
    expect(validateUsername("o'neil")).toMatch(/only use letters/)
    expect(validateUsername('helper_bot')).toMatch(/_bot/)
    expect(validateUsername('Trader.One-2')).toBeNull()
  })
})

describe('full name', () => {
  it('is required, collapsed, capped and free of angle brackets', () => {
    expect(validateFullName('   ')).toBe('Enter your full name.')
    expect(validateFullName('a'.repeat(81))).toMatch(/at most 80/)
    expect(validateFullName('<b>Jane</b>')).toMatch(/< or >/)
    expect(validateFullName("Siobhán O'Brien-Smith")).toBeNull()
    expect(normalizeFullName('  Jane   Doe ')).toBe('Jane Doe')
  })
})

describe('otp', () => {
  it('keeps digits only, max six', () => {
    expect(sanitizeOtp('12 34-56')).toBe('123456')
    expect(sanitizeOtp('abc1234567')).toBe('123456')
    expect(sanitizeOtp('x')).toBe('')
  })
  it('knows when a code is complete', () => {
    expect(isCompleteOtp('123456')).toBe(true)
    expect(isCompleteOtp('12345')).toBe(false)
    expect(validateOtp('')).toMatch(/6-digit code/)
    expect(validateOtp('123')).toMatch(/all 6 digits/)
    expect(validateOtp('123456')).toBeNull()
  })
})
