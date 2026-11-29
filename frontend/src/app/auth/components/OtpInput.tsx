'use client'

import { useRef, useState, useEffect, useCallback, useId, KeyboardEvent, ClipboardEvent } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { CheckCircle2, RefreshCw } from 'lucide-react'
import { sanitizeOtp } from '@/lib/authValidation'

interface OtpInputProps {
  length?: number
  onComplete: (otp: string) => void
  /** Called on every change with the digits entered so far. */
  onChange?: (otp: string) => void
  onResend: () => void
  resendCooldown?: number // seconds
  isVerified?: boolean
  isLoading?: boolean
  error?: string
  /** Change this to clear the boxes (e.g. after the server rejects the code). */
  resetKey?: number
  /** Text shown once the code is accepted. */
  verifiedLabel?: string
}

export function OtpInput({
  length = 6,
  onComplete,
  onResend,
  resendCooldown = 30,
  isVerified = false,
  isLoading = false,
  error,
  onChange,
  resetKey = 0,
  verifiedLabel = 'Email verified!',
}: OtpInputProps) {
  const [digits, setDigits] = useState<string[]>(Array(length).fill(''))
  const errorId = useId()
  const [countdown, setCountdown] = useState(resendCooldown)
  const [canResend, setCanResend] = useState(false)
  const inputRefs = useRef<(HTMLInputElement | null)[]>([])

  // Countdown timer
  useEffect(() => {
    if (countdown <= 0) {
      setCanResend(true)
      return
    }
    const t = setTimeout(() => setCountdown((c) => c - 1), 1000)
    return () => clearTimeout(t)
  }, [countdown])

  // Parent asked for a clean slate (wrong/expired code): clear and refocus.
  useEffect(() => {
    if (resetKey === 0) return
    setDigits(Array(length).fill(''))
    onChange?.('')
    inputRefs.current[0]?.focus()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [resetKey, length])

  const handleResend = () => {
    if (!canResend) return
    setDigits(Array(length).fill(''))
    onChange?.('')
    setCountdown(resendCooldown)
    setCanResend(false)
    inputRefs.current[0]?.focus()
    onResend()
  }

  const focusAt = (index: number) => {
    const el = inputRefs.current[Math.min(Math.max(index, 0), length - 1)]
    el?.focus()
    el?.select()
  }

  /** Spread several digits from `index` on (paste, or iOS/Android code autofill). */
  const fillFrom = useCallback(
    (index: number, raw: string) => {
      const incoming = sanitizeOtp(raw).slice(0, length - index)
      if (!incoming) return
      const next = [...digits]
      incoming.split('').forEach((d, i) => { next[index + i] = d })
      setDigits(next)
      const full = next.join('')
      onChange?.(full)
      focusAt(Math.min(index + incoming.length, length - 1))
      if (full.length === length && !next.includes('')) onComplete(full)
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [digits, length, onComplete, onChange]
  )

  const updateDigits = useCallback(
    (index: number, value: string) => {
      const clean = sanitizeOtp(value)
      if (clean.length > 1) { fillFrom(index, clean); return }
      const next = [...digits]
      next[index] = clean
      setDigits(next)

      if (clean && index < length - 1) focusAt(index + 1)

      const full = next.join('')
      onChange?.(full)
      if (full.length === length && !next.includes('')) {
        onComplete(full)
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [digits, length, onComplete, onChange, fillFrom]
  )

  const handleKeyDown = (index: number, e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Backspace') {
      e.preventDefault()
      if (digits[index]) {
        updateDigits(index, '')
      } else if (index > 0) {
        focusAt(index - 1)
        updateDigits(index - 1, '')
      }
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault()
      focusAt(index - 1)
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      focusAt(index + 1)
    }
  }

  const handlePaste = (index: number, e: ClipboardEvent<HTMLInputElement>) => {
    e.preventDefault()
    const pasted = sanitizeOtp(e.clipboardData.getData('text'))
    if (!pasted) return
    // A full code always fills every box, whichever box had focus.
    fillFrom(pasted.length === length ? 0 : index, pasted)
  }

  const progressPct = (digits.filter(Boolean).length / length) * 100
  const timerText = `${Math.floor(countdown / 60)}:${String(countdown % 60).padStart(2, '0')}`

  return (
    <div className="space-y-4">
      {/* Digit boxes */}
      <div className="flex gap-2.5 justify-center" role="group" aria-label="Verification code">
        {digits.map((digit, i) => (
          <motion.div
            key={i}
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.05, duration: 0.3, ease: 'easeOut' }}
            className="relative"
          >
            <input
              ref={(el) => { inputRefs.current[i] = el }}
              type="text"
              inputMode="numeric"
              pattern="[0-9]*"
              // Only the first box takes the OS one-time-code autofill (whole code at once).
              autoComplete={i === 0 ? 'one-time-code' : 'off'}
              maxLength={i === 0 ? length : 1}
              value={digit}
              onChange={(e) => updateDigits(i, e.target.value)}
              onKeyDown={(e) => handleKeyDown(i, e)}
              onPaste={(e) => handlePaste(i, e)}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              onFocus={(e) => e.target.select()}
              disabled={isVerified || isLoading}
              aria-label={`OTP digit ${i + 1}`}
              className={[
                'w-11 h-13 text-center text-lg font-bold rounded-xl border outline-none transition-all duration-200',
                'bg-[var(--auth-panel)] text-[var(--auth-ink)]',
                'focus:border-[#00D4FF] focus:shadow-[0_0_0_3px_rgba(0,212,255,0.12)]',
                'disabled:opacity-60 disabled:cursor-not-allowed',
                error
                  ? 'border-[#FF4757] shadow-[0_0_0_2px_rgba(255,71,87,0.15)]'
                  : isVerified
                  ? 'border-[#00E5A0]'
                  : digit
                  ? 'border-[#00D4FF]/60'
                  : 'border-[var(--auth-line)]',
              ].join(' ')}
              style={{ fontFamily: 'JetBrains Mono, monospace', height: '52px', width: '44px' }}
            />
            {/* Active caret indicator */}
            {!digit && !isVerified && (
              <motion.div
                className="absolute bottom-2 left-1/2 -translate-x-1/2 w-4 h-0.5 bg-[#00D4FF]/40 rounded-full"
                animate={{ opacity: [1, 0, 1] }}
                transition={{ duration: 1.2, repeat: Infinity }}
              />
            )}
          </motion.div>
        ))}
      </div>

      {/* Progress bar */}
      <div className="h-0.5 bg-[#1E293B] rounded-full overflow-hidden">
        <motion.div
          className="h-full bg-gradient-to-r from-[#00D4FF] to-[#00E5A0] rounded-full"
          animate={{ width: `${progressPct}%` }}
          transition={{ duration: 0.2 }}
        />
      </div>

      {/* Error */}
      <AnimatePresence>
        {error && (
          <motion.p
            id={errorId}
            role="alert"
            initial={{ opacity: 0, height: 0 }}
            animate={{ opacity: 1, height: 'auto' }}
            exit={{ opacity: 0, height: 0 }}
            className="text-[var(--auth-err)] text-xs text-center"
          >
            {error}
          </motion.p>
        )}
      </AnimatePresence>

      {/* Verified state */}
      <AnimatePresence>
        {isVerified && (
          <motion.div
            initial={{ opacity: 0, scale: 0.8 }}
            animate={{ opacity: 1, scale: 1 }}
            className="flex items-center justify-center gap-2 text-[var(--auth-ok)] text-sm font-medium"
          >
            <CheckCircle2 className="w-4 h-4" />
            {verifiedLabel}
          </motion.div>
        )}
      </AnimatePresence>

      {/* Resend */}
      {!isVerified && (
        <div className="text-center">
          {canResend ? (
            <button
              type="button"
              onClick={handleResend}
              className="inline-flex items-center gap-1.5 text-[var(--auth-accent)] text-xs font-medium hover:text-[#00D4FF]/80 transition-colors"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              Resend code
            </button>
          ) : (
            <p className="text-[var(--auth-ink-3)] text-xs">
              Resend in{' '}
              <span className="text-[var(--auth-ink-3)] font-semibold" style={{ fontFamily: 'JetBrains Mono, monospace' }}>
                {timerText}
              </span>
            </p>
          )}
        </div>
      )}
    </div>
  )
}
