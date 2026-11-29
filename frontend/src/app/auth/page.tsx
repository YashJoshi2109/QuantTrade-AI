'use client'

/**
 * QuantTrade AI — Production-Grade Authentication Page
 *
 * Auth methods:
 *   1. Email + Password  (JWT)
 *   2. Email OTP         (step-wizard with animated digit boxes)
 *   3. Google OAuth      (GSI One-Tap + button)
 *   4. Passkey/WebAuthn  (platform biometrics)
 *
 * Security (OWASP):
 *   - Shared field rules (lib/authValidation, mirrored server-side) checked
 *     before any request; specific inline errors, focus on the first one
 *   - Password: 8+ chars and 3 of upper / lower / number / special — live checklist
 *   - Rate-limit UX on OTP resend
 *   - No sensitive data logged to console
 *   - CSRF-safe (JWT in localStorage, SameSite headers on API)
 *
 * Design:
 *   - Font: Syne (display) + DM Sans (body) + JetBrains Mono (code)
 *   - Split layout: animated brand panel left, form right
 *   - Framer Motion step machine with AnimatePresence
 */

import { useState, useEffect, useRef, useCallback } from 'react'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { motion, AnimatePresence } from 'framer-motion'
import {
  Mail, Lock, User, Eye, EyeOff, Loader2, AlertCircle,
  ArrowRight, ArrowLeft, CheckCircle2, TrendingUp, ChevronDown, Fingerprint,
} from 'lucide-react'

import { useAuth } from '@/contexts/AuthContext'
import { sendOtp } from '@/lib/auth'
import { redirectFromLocation } from '@/lib/authRedirect'
import { registerPasskey, isPasskeySupported } from '@/lib/passkey'
import { AuthBrandPanel } from './components/AuthBrandPanel'
import { OtpInput } from './components/OtpInput'
import { PasskeyButton } from './components/PasskeyButton'
import { PasswordStrength } from './components/PasswordStrength'
import {
  isCompleteOtp, normalizeEmail, normalizeFullName, normalizeUsername,
  validateEmail, validateFullName, validateLoginPassword, validateNewPassword, validateUsername,
  FULL_NAME_MAX_LENGTH, USERNAME_MAX_LENGTH,
} from '@/lib/authValidation'
import { authErrorField, authErrorMessage } from '@/lib/authErrors'
import TurnstileWidget from '@/components/TurnstileWidget'
import { usePrefetchAuthPages } from '@/components/loading/PrefetchEngine'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { TabGroup, TabIndicator } from '@/components/motion/TabIndicator'

declare global {
  interface Window { google: any }
}

// ─── Step Machine ──────────────────────────────────────────────────────────────
type Step = 'METHOD' | 'EMAIL_FORM' | 'OTP_VERIFY' | 'PASSKEY_SETUP' | 'SUCCESS'
type Mode  = 'signin' | 'signup'
type FieldKey = 'fullName' | 'username' | 'email' | 'password' | 'otp' | 'terms'
/** Focus order for "move to the first invalid field". */
const FIELD_ORDER: FieldKey[] = ['fullName', 'username', 'email', 'password', 'otp', 'terms']
const TURNSTILE_ENABLED = Boolean(process.env.NEXT_PUBLIC_TURNSTILE_SITE_KEY)

const GENDER_OPTIONS = [
  { value: '', label: 'Prefer not to say', emoji: '🤐' },
  { value: 'male', label: 'Male', emoji: '♂️' },
  { value: 'female', label: 'Female', emoji: '♀️' },
  { value: 'non-binary', label: 'Non-binary', emoji: '⚧' },
]
const OTP_RESEND_COOLDOWN_SECONDS = 30

// ─── Framer Motion Variants ────────────────────────────────────────────────────
const pageTransition = { duration: 0.38, ease: 'easeOut' as const }
const pageVariants = {
  initial: { opacity: 0, x: 24 },
  animate: { opacity: 1, x: 0, transition: pageTransition },
  exit:    { opacity: 0, x: -24, transition: { duration: 0.22 } },
}

// Field reveal: used with motion.div + initial/animate + transition prop directly
function fieldTransition(i: number) {
  return { delay: i * 0.07, duration: 0.35, ease: 'easeOut' as const }
}
function fieldInitial() { return { opacity: 0, y: 10 } }
function fieldAnimate() { return { opacity: 1, y: 0 } }

// ─── Field error line (linked to its input via aria-describedby) ────────────
function FieldError({ id, message }: { id: string; message?: string }) {
  if (!message) return null
  return (
    <p id={id} role="alert" className="flex items-start gap-1.5 mt-1.5 text-[12px] text-[var(--auth-err)]">
      <AlertCircle aria-hidden className="w-3.5 h-3.5 mt-[1px] shrink-0" />
      <span>{message}</span>
    </p>
  )
}

// ─── Google One-Tap / Button ───────────────────────────────────────────────────
const GOOGLE_CLIENT_ID = process.env.NEXT_PUBLIC_GOOGLE_CLIENT_ID || ''

export default function AuthPage() {
  const router = useRouter()
  const { login, register, googleVerify, loginWithToken, user, isAuthenticated, isLoading } = useAuth()
  const prefetchAuth = usePrefetchAuthPages()

  useEffect(() => {
    if (!isLoading && isAuthenticated) {
      router.replace(redirectFromLocation())
    }
  }, [isLoading, isAuthenticated, router])

  // ── Mode + Step ────────────────────────────────────────────────────────────
  const [mode, setMode] = useState<Mode>('signin')
  const [step, setStep] = useState<Step>('METHOD')

  // ── Field State ────────────────────────────────────────────────────────────
  const [email, setEmail]         = useState('')
  const [password, setPassword]   = useState('')
  const [fullName, setFullName]   = useState('')
  const [username, setUsername]   = useState('')
  const [showPw, setShowPw]       = useState(false)
  const [dateOfBirth, setDateOfBirth] = useState('')
  const [gender, setGender]       = useState('')

  // ── Prefetch auth-required pages when email looks valid ─────────────────
  useEffect(() => {
    if (!validateEmail(email)) {
      prefetchAuth()
    }
  }, [email, prefetchAuth])

  // ── OTP ────────────────────────────────────────────────────────────────────
  const [otpSent, setOtpSent]     = useState(false)
  const [otpVerified, setOtpVerified] = useState(false)
  const [otpError, setOtpError]   = useState('')
  const [capturedOtp, setCapturedOtp] = useState('')
  const [otpDraft, setOtpDraft]   = useState('')
  const [sendingOtp, setSendingOtp] = useState(false)

  // ── Loading / Errors ───────────────────────────────────────────────────────
  const [isSubmitting, setIsSubmitting]   = useState(false)
  const [error, setError]           = useState('')
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<FieldKey, string>>>({})
  const [googleLoading, setGoogleLoading] = useState(false)

  // ── Terms ──────────────────────────────────────────────────────────────────
  const [termsAccepted, setTermsAccepted] = useState(false)

  // ── Turnstile CAPTCHA ─────────────────────────────────────────────────────
  const [turnstileToken, setTurnstileToken] = useState('')
  const [turnstileResetKey, setTurnstileResetKey] = useState(0)

  // ── Field refs (focus the first invalid field on submit) ──────────────────
  const fullNameRef = useRef<HTMLInputElement>(null)
  const usernameRef = useRef<HTMLInputElement>(null)
  const emailRef    = useRef<HTMLInputElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)
  const otpRef      = useRef<HTMLButtonElement>(null)
  const termsRef    = useRef<HTMLInputElement>(null)
  const fieldRefs: Record<FieldKey, React.RefObject<HTMLInputElement | HTMLButtonElement | null>> = {
    fullName: fullNameRef, username: usernameRef, email: emailRef,
    password: passwordRef, otp: otpRef, terms: termsRef,
  }

  const clearFieldError = (key: FieldKey) =>
    setFieldErrors((prev) => {
      if (!prev[key]) return prev
      const next = { ...prev }
      delete next[key]
      return next
    })

  const showFieldErrors = (errs: Partial<Record<FieldKey, string>>) => {
    setFieldErrors(errs)
    const first = FIELD_ORDER.find((k) => errs[k])
    if (first) requestAnimationFrame(() => fieldRefs[first].current?.focus())
  }

  /** id / aria-invalid / aria-describedby for a field. */
  const a11y = (key: FieldKey, extraDescribedBy?: string) => ({
    id: `auth-${key}`,
    'aria-invalid': fieldErrors[key] ? true : undefined,
    'aria-describedby': [fieldErrors[key] ? `auth-${key}-error` : null, extraDescribedBy ?? null]
      .filter(Boolean).join(' ') || undefined,
  })

  const resetTurnstile = () => {
    if (!TURNSTILE_ENABLED) return
    // Tokens are single-use: after the server has seen one, get a fresh challenge.
    setTurnstileToken('')
    setTurnstileResetKey((k) => k + 1)
  }

  // ── Google Button Ref ──────────────────────────────────────────────────────
  const googleBtnRef = useRef<HTMLDivElement>(null)

  // ── Mode switch: reset state ───────────────────────────────────────────────
  const switchMode = (m: Mode) => {
    setMode(m)
    setStep('METHOD')
    setError('')
    setFieldErrors({})
    setOtpDraft('')
    setEmail('')
    setPassword('')
    setFullName('')
    setUsername('')
    setDateOfBirth('')
    setGender('')
    setOtpSent(false)
    setOtpVerified(false)
    setOtpError('')
    setCapturedOtp('')
    setTermsAccepted(false)
  }

  // ── Email edits invalidate a code entered for the previous address ────────
  const handleEmailChange = (value: string) => {
    setEmail(value)
    clearFieldError('email')
    if (otpVerified || capturedOtp) {
      setOtpVerified(false)
      setCapturedOtp('')
      setOtpDraft('')
    }
  }

  // ── Advance to OTP step ────────────────────────────────────────────────────
  const handleContinueToOtp = async () => {
    const emailErr = validateEmail(email)
    if (emailErr) { showFieldErrors({ email: emailErr }); return }
    setError('')
    clearFieldError('otp')
    setSendingOtp(true)
    try {
      await sendOtp(normalizeEmail(email))
      setOtpSent(true)
      setOtpError('')
      setOtpDraft('')
      setStep('OTP_VERIFY')
    } catch (err) {
      const msg = authErrorMessage(err, "We couldn't send the verification code. Please try again.")
      // e.g. 409 "This email is already registered…" belongs to the email field.
      if (authErrorField(err) === 'email') showFieldErrors({ email: msg })
      else showFieldErrors({ otp: msg })
    } finally {
      setSendingOtp(false)
    }
  }

  // ── Resend OTP (shown inside OTP step — errors go to otpError) ─────────────
  const handleResendOtp = async () => {
    setOtpError('')
    try {
      await sendOtp(normalizeEmail(email))
    } catch (err) {
      setOtpError(authErrorMessage(err, "We couldn't resend the code. Please try again."))
    }
  }

  // ── Accept a full code (the server checks it when the account is created;
  //    checking it earlier would consume the one-time code) ─────────────────
  const acceptOtp = (otp: string) => {
    if (!isCompleteOtp(otp)) { setOtpError('Enter all 6 digits of the code.'); return }
    setCapturedOtp(otp)
    setOtpVerified(true)
    setOtpError('')
    clearFieldError('otp')
    setTimeout(() => setStep('EMAIL_FORM'), 800)
  }

  // ── Final submit ───────────────────────────────────────────────────────────
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')

    // Front-end validation: same rules the server enforces (lib/authValidation).
    const errs: Partial<Record<FieldKey, string>> = {}
    if (mode === 'signup') {
      const nameErr = validateFullName(fullName)
      if (nameErr) errs.fullName = nameErr
      const userErr = validateUsername(username)
      if (userErr) errs.username = userErr
    }
    const emailErr = validateEmail(email)
    if (emailErr) errs.email = emailErr
    const pwErr = mode === 'signup' ? validateNewPassword(password) : validateLoginPassword(password)
    if (pwErr) errs.password = pwErr
    if (mode === 'signup') {
      if (!otpVerified && !emailErr) errs.otp = 'Verify your email first: send a code and enter it here.'
      if (!termsAccepted) errs.terms = 'Accept the Terms of Service and Privacy Policy to create an account.'
    }
    if (Object.keys(errs).length) { showFieldErrors(errs); return }
    setFieldErrors({})

    if (TURNSTILE_ENABLED && !turnstileToken) {
      setError('Please complete the security check below, then try again.')
      return
    }

    setIsSubmitting(true)
    try {
      if (mode === 'signin') {
        await login(normalizeEmail(email), password, turnstileToken || undefined)
        setStep('SUCCESS')
        setTimeout(() => router.push(redirectFromLocation()), 1200)
      } else {
        await register(normalizeEmail(email), normalizeUsername(username), password, normalizeFullName(fullName), {
          otp: capturedOtp || undefined,
          dateOfBirth: dateOfBirth || undefined,
          gender: gender || undefined,
          turnstileToken: turnstileToken || undefined,
        })
        // Step 2: offer passkey setup for the new account
        setStep('PASSKEY_SETUP')
      }
    } catch (err) {
      resetTurnstile()
      const msg = authErrorMessage(
        err,
        mode === 'signin' ? "We couldn't sign you in. Please try again." : "We couldn't create your account. Please try again.",
      )
      const field = authErrorField(err)
      if (mode === 'signup' && field === 'otp') {
        // Wrong/expired code: let them request a new one.
        setOtpVerified(false)
        setCapturedOtp('')
        setOtpDraft('')
        showFieldErrors({ otp: msg })
      } else if (mode === 'signup' && field && field in fieldRefs) {
        showFieldErrors({ [field]: msg })
      } else {
        setError(msg)
      }
    } finally {
      setIsSubmitting(false)
    }
  }

  // ── Passkey setup after registration ──────────────────────────────────────
  const [passkeyLoading, setPasskeyLoading] = useState(false)
  const [passkeySupported, setPasskeySupported] = useState(true)

  useEffect(() => {
    isPasskeySupported().then(setPasskeySupported)
  }, [])

  const handlePasskeySetup = async () => {
    if (!user) return
    setPasskeyLoading(true)
    setError('')
    const result = await registerPasskey(user.id, user.email, '')
    setPasskeyLoading(false)
    if (result.success) {
      setStep('SUCCESS')
      setTimeout(() => router.push(redirectFromLocation()), 1200)
    } else {
      setError(result.error || 'Passkey setup failed')
    }
  }

  const handleSkipPasskey = () => {
    setStep('SUCCESS')
    setTimeout(() => router.push(redirectFromLocation()), 1200)
  }

  const handleGoogleCredential = useCallback(async (response: any) => {
    if (!response.credential) { setError('Failed to get Google credential'); return }
    setGoogleLoading(true)
    setError('')
    try {
      await googleVerify(response.credential)
      setStep('SUCCESS')
      setTimeout(() => router.push(redirectFromLocation()), 1200)
    } catch (err: unknown) {
      setError(authErrorMessage(err, 'Google sign-in failed. Please try again.'))
    } finally {
      setGoogleLoading(false)
    }
  }, [googleVerify, router])

  const gsiInitializedRef = useRef(false)

  // ── Google GSI ────────────────────────────────────────────────────────────
  useEffect(() => {
    if (!GOOGLE_CLIENT_ID || typeof window === 'undefined') return
    if (step !== 'METHOD') return

    const mountButton = () => {
      if (!window.google?.accounts?.id || !googleBtnRef.current) return false
      try {
        if (!gsiInitializedRef.current) {
          // FedCM can trigger "Failed to load the initial data" in Safari/strict privacy
          window.google.accounts.id.initialize({
            client_id: GOOGLE_CLIENT_ID,
            callback: handleGoogleCredential,
            use_fedcm_for_prompt: false,
          })
          gsiInitializedRef.current = true
        }
        googleBtnRef.current.innerHTML = ''
        window.google.accounts.id.renderButton(googleBtnRef.current, {
          type: 'standard',
          theme: 'filled_black',
          size: 'large',
          text: mode === 'signup' ? 'signup_with' : 'signin_with',
          shape: 'rectangular',
          width: '100%',
        })
        return true
      } catch (e) {
        console.error('Google GSI initialize/render failed:', e)
        setError('Google Sign-In could not start. Try email login or another browser.')
        return true
      }
    }

    const scheduleMount = () => {
      requestAnimationFrame(() => {
        if (!mountButton()) setTimeout(mountButton, 120)
      })
    }

    const existing = document.querySelector<HTMLScriptElement>('script[data-qt-gis-client]')
    if (existing) {
      if (window.google?.accounts?.id) scheduleMount()
      else existing.addEventListener('load', scheduleMount, { once: true })
      return
    }

    const script = document.createElement('script')
    script.src = 'https://accounts.google.com/gsi/client'
    script.async = true
    script.defer = true
    script.dataset.qtGisClient = '1'
    script.onerror = () => {
      setError('Could not load Google Sign-In script. Check network, ad blockers, and VPN.')
    }
    script.onload = scheduleMount
    document.body.appendChild(script)
    return () => {
      if (document.body.contains(script)) {
        document.body.removeChild(script)
        gsiInitializedRef.current = false
      }
    }
  }, [GOOGLE_CLIENT_ID, mode, step, handleGoogleCredential])

  const handleGoogleClick = () => {
    if (!GOOGLE_CLIENT_ID) { setError('Google OAuth is not configured.'); return }
    if (window.google) window.google.accounts.id.prompt()
    else setError('Google Sign-In is still loading. Please wait.')
  }

  // ── Passkey handlers ──────────────────────────────────────────────────────
  const handlePasskeySuccess = async (token: string) => {
    try {
      await loginWithToken(token)
      setStep('SUCCESS')
      setTimeout(() => router.push(redirectFromLocation()), 1200)
    } catch {
      setError('Passkey verified but session setup failed. Please try again.')
    }
  }
  const handlePasskeyError = (msg: string) => { setError(msg) }

  // ─────────────────────────────────────────────────────────────────────────

  // Block auth page for already-authenticated users
  if (isLoading || isAuthenticated) {
    return (
      <div className="auth-surface min-h-screen bg-[var(--auth-bg)] flex items-center justify-center">
        <Loader2 className="w-8 h-8 text-[#007AFF] animate-spin" />
      </div>
    )
  }

  return (
    <div className="auth-surface min-h-[100dvh] bg-[var(--auth-bg)] flex flex-col lg:flex-row lg:items-stretch" style={{ fontFamily: "'DM Sans', system-ui, sans-serif" }}>
      {/* Google font imports */}
      <style>{`
        @import url('https://fonts.googleapis.com/css2?family=Syne:wght@400;600;700;800&family=DM+Sans:ital,opsz,wght@0,9..40,300;0,9..40,400;0,9..40,500;0,9..40,600;0,9..40,700;1,9..40,400&family=JetBrains+Mono:wght@400;500;600;700&display=swap');

        .qt-input {
          width: 100%;
          padding: 12px 16px 12px 44px;
          background: var(--auth-panel);
          border: 1px solid var(--auth-line);
          border-radius: 12px;
          color: var(--auth-ink);
          font-size: 14px;
          font-family: 'DM Sans', system-ui, sans-serif;
          outline: none;
          transition: border-color 0.2s, box-shadow 0.2s;
        }
        .qt-input::placeholder { color: var(--auth-ink-3); }
        .qt-input:focus {
          border-color: rgba(0,212,255,0.6);
          box-shadow: 0 0 0 3px rgba(0,212,255,0.08);
        }
        .qt-input.error { border-color: rgba(255,71,87,0.7); box-shadow: 0 0 0 3px rgba(255,71,87,0.08); }
        .qt-input.success { border-color: rgba(0,229,160,0.6); }
        .qt-input:disabled { opacity: 0.45; cursor: not-allowed; }

        .qt-btn-primary {
          width: 100%;
          padding: 13px 24px;
          background: linear-gradient(135deg, #00D4FF 0%, #0A7CFF 100%);
          border: none;
          border-radius: 12px;
          color: #060B12;
          font-size: 15px;
          font-weight: 700;
          font-family: 'DM Sans', system-ui, sans-serif;
          cursor: pointer;
          display: flex;
          align-items: center;
          justify-content: center;
          gap: 8px;
          transition: opacity 0.2s, transform 0.15s;
          position: relative;
          overflow: hidden;
        }
        .qt-btn-primary:disabled { opacity: 0.5; cursor: not-allowed; }
        .qt-btn-primary:not(:disabled):hover { opacity: 0.92; transform: translateY(-1px); }
        .qt-btn-primary:not(:disabled):active { transform: translateY(0); }

        .qt-btn-secondary {
          width: 100%;
          padding: 12px 24px;
          background: transparent;
          border: 1px solid var(--auth-line);
          border-radius: 12px;
          color: var(--auth-ink-2);
          font-size: 14px;
          font-weight: 500;
          font-family: 'DM Sans', system-ui, sans-serif;
          cursor: pointer;
          display: flex;
          align-items: center;
          justify-content: center;
          gap: 8px;
          transition: background 0.2s, border-color 0.2s, color 0.2s;
        }
        .qt-btn-secondary:hover { background: var(--auth-panel); border-color: var(--auth-line-strong); color: var(--auth-ink); }

        .qt-divider {
          display: flex;
          align-items: center;
          gap: 12px;
          margin: 16px 0;
          color: var(--auth-ink-3);
          font-size: 12px;
        }
        .qt-divider::before, .qt-divider::after {
          content: '';
          flex: 1;
          height: 1px;
          background: var(--auth-line);
        }

        .tab-active {
          background: rgba(0,212,255,0.1);
          color: var(--auth-accent);
          border-color: rgba(0,212,255,0.25);
        }
        .tab-active-text { color: var(--auth-accent); }
        .tab-inactive {
          background: transparent;
          color: var(--auth-ink-3);
          border-color: transparent;
        }
        .tab-inactive:hover { color: var(--auth-ink-2); }
      `}</style>

      {/* ── Left Brand Panel (desktop only) ── */}
      <div className="force-dark force-dark-band hidden lg:flex w-[480px] shrink-0 border-r border-[var(--auth-line)] lg:min-h-0 lg:h-[100dvh] lg:sticky lg:top-0">
        <AuthBrandPanel />
      </div>

      {/* ── Right Auth Panel (scroll when signup form is tall — avoid vertical centering gap + clipping) ── */}
      <div className="flex-1 flex flex-col w-full min-h-[100dvh] lg:min-h-0 overflow-y-auto overflow-x-hidden p-6 pb-10 lg:p-10 lg:py-8 relative">
        {/* Background ambient glow */}
        <div className="absolute top-1/4 right-1/4 w-80 h-80 bg-[#00D4FF]/4 rounded-full blur-3xl pointer-events-none" />
        <div className="absolute bottom-1/4 left-1/4 w-64 h-64 bg-[#0A7CFF]/4 rounded-full blur-3xl pointer-events-none" />

        <div className="w-full max-w-[420px] relative z-10 mx-auto flex-1 flex flex-col justify-start">

          {/* ── Mobile logo ── */}
          <div className="lg:hidden flex items-center gap-2 mb-8">
            <div className="w-7 h-7 rounded-lg bg-[#00D4FF]/10 border border-[#00D4FF]/30 flex items-center justify-center">
              <TrendingUp className="w-4 h-4 text-[var(--auth-accent)]" />
            </div>
            <span className="text-[var(--auth-ink)] font-bold" style={{ fontFamily: 'Syne, sans-serif' }}>
              QuantTrade AI
            </span>
          </div>

          {/* ── Mode tab switcher ── */}
          <TabGroup>
          <div className="flex gap-2 p-1 bg-[var(--auth-panel)] border border-[var(--auth-line)] rounded-2xl mb-5 lg:mb-6">
            {(['signin', 'signup'] as const).map((m) => (
              <button
                key={m}
                type="button"
                aria-pressed={mode === m}
                onClick={() => switchMode(m)}
                className={`relative flex-1 py-2.5 rounded-xl border border-transparent text-sm font-semibold transition-colors ${
                  mode === m ? 'tab-active-text' : 'tab-inactive'
                }`}
                style={{ fontFamily: 'DM Sans, system-ui, sans-serif' }}
              >
                {mode === m && <TabIndicator className="tab-active rounded-xl border" />}
                <span className="relative">{m === 'signin' ? 'Sign In' : 'Sign Up'}</span>
              </button>
            ))}
          </div>
          </TabGroup>

          {/* ── Step Content ── */}
          <AnimatePresence mode="wait">

            {/* ── STEP: METHOD SELECTION ── */}
            {step === 'METHOD' && (
              <motion.div key="method" variants={pageVariants} initial="initial" animate="animate" exit="exit">
                {/* Heading */}
                <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(0)} className="mb-6">
                  <h2 className="text-2xl font-bold text-[var(--auth-ink)]" style={{ fontFamily: 'Syne, sans-serif' }}>
                    {mode === 'signin' ? 'Welcome back' : 'Create account'}
                  </h2>
                  <p className="text-[var(--auth-ink-2)] text-sm mt-1">
                    {mode === 'signin'
                      ? 'Sign in to your research workspace'
                      : 'Free account: AI research, backtests and alerts'}
                  </p>
                </motion.div>

                {/* Error */}
                <AnimatePresence>
                  {error && (
                    <motion.div
                      role="alert"
                      initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -6 }}
                      className="flex items-center gap-2.5 p-3 mb-4 rounded-xl bg-[#FF4757]/10 border border-[#FF4757]/25 text-[var(--auth-err)] text-sm"
                    >
                      <AlertCircle className="w-4 h-4 shrink-0" />
                      {error}
                    </motion.div>
                  )}
                </AnimatePresence>

                {/* Continue with email → form */}
                <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(1)} className="space-y-3">
                  <button
                    type="button"
                    onClick={() => { setError(''); setStep('EMAIL_FORM') }}
                    className="qt-btn-secondary"
                  >
                    <Mail className="w-4 h-4" />
                    Continue with Email
                  </button>

                  {/* ── Optional Alternative Auth Methods ── */}
                  {(GOOGLE_CLIENT_ID || mode === 'signin') && (
                    <>
                      <div className="qt-divider">or</div>

                      {/* Google */}
                      {GOOGLE_CLIENT_ID && (
                        <div className="relative mb-3">
                          {googleLoading ? (
                            <div className="w-full py-3 flex items-center justify-center gap-2 rounded-xl border border-[var(--auth-line)] bg-[var(--auth-panel)] text-[var(--auth-ink-2)] text-sm">
                              <Loader2 className="w-4 h-4 animate-spin" />
                              Signing in with Google…
                            </div>
                          ) : (
                            <div ref={googleBtnRef} className="w-full flex justify-center [&>div]:w-full [&>div>div]:w-full" />
                          )}
                        </div>
                      )}

                      {/* Passkey — sign-in only */}
                      {mode === 'signin' && (
                        <PasskeyButton
                          label="Sign in with Passkey / Biometrics"
                          onSuccess={handlePasskeySuccess}
                          onError={handlePasskeyError}
                        />
                      )}
                    </>
                  )}
                </motion.div>

                {/* Terms hint */}
                {mode === 'signup' && (
                  <motion.p initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(2)}
                    className="text-center text-[11px] text-[var(--auth-ink-3)] mt-5">
                    By continuing you agree to our{' '}
                    <Link href="/terms" target="_blank" rel="noopener noreferrer"
                      className="text-[var(--auth-accent)] hover:underline">Terms of Service</Link>
                    {' '}and{' '}
                    <Link href="/privacy" target="_blank" rel="noopener noreferrer"
                      className="text-[var(--auth-accent)] hover:underline">Privacy Policy</Link>
                  </motion.p>
                )}
              </motion.div>
            )}

            {/* ── STEP: EMAIL FORM ── */}
            {step === 'EMAIL_FORM' && (
              <motion.div key="email-form" variants={pageVariants} initial="initial" animate="animate" exit="exit">

                {/* Back + Heading */}
                <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(0)} className="mb-5">
                  <button
                    type="button"
                    onClick={() => { setStep('METHOD'); setError(''); setFieldErrors({}) }}
                    className="flex items-center gap-1.5 text-[var(--auth-ink-3)] text-sm mb-3 hover:text-[var(--auth-ink-2)] transition-colors"
                  >
                    <ArrowLeft className="w-3.5 h-3.5" />
                    Back
                  </button>
                  <h2 className="text-2xl font-bold text-[var(--auth-ink)]" style={{ fontFamily: 'Syne, sans-serif' }}>
                    {mode === 'signin' ? 'Sign in with email' : 'Create your account'}
                  </h2>
                </motion.div>

                {/* Error */}
                <AnimatePresence>
                  {error && (
                    <motion.div
                      role="alert"
                      initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -6 }}
                      className="flex items-center gap-2.5 p-3 mb-4 rounded-xl bg-[#FF4757]/10 border border-[#FF4757]/25 text-[var(--auth-err)] text-sm"
                    >
                      <AlertCircle className="w-4 h-4 shrink-0" />
                      {error}
                    </motion.div>
                  )}
                </AnimatePresence>

                <form onSubmit={handleSubmit} noValidate className="space-y-3.5 lg:space-y-4">

                  {/* Sign-up extra fields */}
                  {mode === 'signup' && (
                    <>
                      <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(1)}>
                        <label htmlFor="auth-fullName" className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                          Full Name
                        </label>
                        <div className="relative">
                          <User className="absolute left-3.5 top-1/2 -translate-y-1/2 w-4 h-4 text-[var(--auth-ink-3)] pointer-events-none" />
                          <input
                            ref={fullNameRef}
                            {...a11y('fullName')}
                            type="text"
                            value={fullName}
                            onChange={(e) => { setFullName(e.target.value); clearFieldError('fullName') }}
                            placeholder="John Doe"
                            maxLength={FULL_NAME_MAX_LENGTH}
                            required
                            className={`qt-input${fieldErrors.fullName ? ' error' : ''}`}
                            autoComplete="name"
                          />
                        </div>
                        <FieldError id="auth-fullName-error" message={fieldErrors.fullName} />
                      </motion.div>

                      <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(2)}>
                        <label htmlFor="auth-username" className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                          Username
                        </label>
                        <div className="relative">
                          <span className="absolute left-3.5 top-1/2 -translate-y-1/2 text-[var(--auth-ink-3)] text-sm pointer-events-none">@</span>
                          <input
                            ref={usernameRef}
                            {...a11y('username', 'auth-username-hint')}
                            type="text"
                            value={username}
                            onChange={(e) => { setUsername(e.target.value.toLowerCase().replace(/\s/g, '')); clearFieldError('username') }}
                            placeholder="johndoe"
                            maxLength={USERNAME_MAX_LENGTH}
                            required
                            className={`qt-input${fieldErrors.username ? ' error' : ''}`}
                            autoComplete="username"
                            autoCapitalize="none"
                            spellCheck={false}
                          />
                        </div>
                        <FieldError id="auth-username-error" message={fieldErrors.username} />
                        <p id="auth-username-hint" className="mt-1 text-[11px] text-[var(--auth-ink-3)]">
                          3–30 characters: letters, numbers, _ . -
                        </p>
                      </motion.div>

                      {/* DOB — used for automatic life-stage assignment in QLife game */}
                      <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(3)}>
                        <label className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                          Date of Birth <span className="normal-case text-[var(--auth-ink-3)] font-normal">(for QuantTrade Life)</span>
                        </label>
                        <input
                          type="date"
                          value={dateOfBirth}
                          onChange={(e) => setDateOfBirth(e.target.value)}
                          max={new Date().toISOString().split('T')[0]}
                          className="qt-input"
                          style={{ paddingLeft: '16px' }}
                          autoComplete="bday"
                        />
                      </motion.div>

                      {/* Gender — used only for avatar presentation defaults */}
                      <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(4)}>
                        <label className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                          Gender <span className="normal-case text-[var(--auth-ink-3)] font-normal">(avatar only)</span>
                        </label>
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <button
                              type="button"
                              className="qt-input flex items-center justify-between w-full text-left"
                              style={{ paddingLeft: '16px', paddingRight: '16px' }}
                            >
                              <span className="flex items-center gap-2">
                                <span>{GENDER_OPTIONS.find(g => g.value === gender)?.emoji}</span>
                                <span className={gender ? 'text-[var(--auth-ink)]' : 'text-[var(--auth-ink-3)]'}>
                                  {GENDER_OPTIONS.find(g => g.value === gender)?.label || 'Prefer not to say'}
                                </span>
                              </span>
                              <ChevronDown className="w-4 h-4 text-[var(--auth-ink-3)] shrink-0" />
                            </button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent
                            className="w-[var(--radix-dropdown-menu-trigger-width)] bg-[var(--auth-panel)] border-[var(--auth-line)] text-[var(--auth-ink)] rounded-xl shadow-xl shadow-black/40"
                            sideOffset={4}
                          >
                            {GENDER_OPTIONS.map((opt) => (
                              <DropdownMenuItem
                                key={opt.value}
                                onSelect={() => setGender(opt.value)}
                                className={`flex items-center gap-3 px-3 py-2.5 rounded-lg cursor-pointer transition-colors ${
                                  gender === opt.value
                                    ? 'bg-[#00D4FF]/15 text-[var(--auth-accent)]'
                                    : 'hover:bg-white/5 text-[var(--auth-ink-2)] hover:text-[var(--auth-ink)]'
                                }`}
                              >
                                <span className="text-base leading-none">{opt.emoji}</span>
                                <span className="text-sm font-medium">{opt.label}</span>
                                {gender === opt.value && (
                                  <CheckCircle2 className="w-3.5 h-3.5 ml-auto text-[var(--auth-accent)]" />
                                )}
                              </DropdownMenuItem>
                            ))}
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </motion.div>
                    </>
                  )}

                  {/* Email */}
                  <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(mode === 'signup' ? 3 : 1)}>
                    <label htmlFor="auth-email" className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                      Email address
                    </label>
                    <div className="relative">
                      <Mail className="absolute left-3.5 top-1/2 -translate-y-1/2 w-4 h-4 text-[var(--auth-ink-3)] pointer-events-none" />
                      <input
                        ref={emailRef}
                        {...a11y('email')}
                        type="email"
                        value={email}
                        onChange={(e) => handleEmailChange(e.target.value)}
                        onBlur={() => {
                          const err = email.trim() ? validateEmail(email) : null
                          if (err) setFieldErrors((p) => ({ ...p, email: err }))
                        }}
                        placeholder="you@example.com"
                        required
                        maxLength={254}
                        className={`qt-input${fieldErrors.email ? ' error' : ''}`}
                        autoComplete="email"
                        inputMode="email"
                        autoCapitalize="none"
                        spellCheck={false}
                      />
                    </div>
                    <FieldError id="auth-email-error" message={fieldErrors.email} />
                  </motion.div>

                  {/* Password */}
                  <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(mode === 'signup' ? 4 : 2)}>
                    <label htmlFor="auth-password" className="block text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest mb-1.5">
                      Password
                    </label>
                    <div className="relative">
                      <Lock className="absolute left-3.5 top-1/2 -translate-y-1/2 w-4 h-4 text-[var(--auth-ink-3)] pointer-events-none" />
                      <input
                        ref={passwordRef}
                        {...a11y('password', mode === 'signup' ? 'auth-password-rules' : undefined)}
                        type={showPw ? 'text' : 'password'}
                        value={password}
                        onChange={(e) => { setPassword(e.target.value); clearFieldError('password') }}
                        placeholder={mode === 'signup' ? 'Min. 8 characters' : '••••••••'}
                        required
                        className={`qt-input pr-12${fieldErrors.password ? ' error' : ''}`}
                        autoComplete={mode === 'signup' ? 'new-password' : 'current-password'}
                      />
                      <button
                        type="button"
                        onClick={() => setShowPw(!showPw)}
                        className="absolute right-3.5 top-1/2 -translate-y-1/2 text-[var(--auth-ink-3)] hover:text-[var(--auth-ink-2)] transition-colors"
                        aria-label={showPw ? 'Hide password' : 'Show password'}
                      >
                        {showPw ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                      </button>
                    </div>
                    <FieldError id="auth-password-error" message={fieldErrors.password} />
                    {/* Password rules checklist (sign-up only) */}
                    {mode === 'signup' && (
                      <div className="mt-2">
                        <PasswordStrength id="auth-password-rules" password={password} />
                      </div>
                    )}
                    {/* Forgot password (sign-in only) */}
                    {mode === 'signin' && (
                      <div className="flex justify-end mt-1.5">
                        <Link href="/auth/forgot-password" className="text-xs text-[var(--auth-accent)] hover:text-[#00D4FF]/80 transition-colors">
                          Forgot password?
                        </Link>
                      </div>
                    )}
                  </motion.div>

                  {/* Sign-up: OTP section (mandatory) */}
                  {mode === 'signup' && (
                    <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(5)}
                      className={`rounded-xl border p-4 space-y-3 transition-all ${
                        otpVerified
                          ? 'border-[#00E5A0]/40 bg-[#00E5A0]/5'
                          : 'border-[#00D4FF]/25 bg-[#0D1828]/50'
                      }`}>
                      <div className="flex items-center justify-between">
                        <div>
                          <p className="text-xs font-semibold text-[var(--auth-ink-3)] uppercase tracking-widest flex items-center gap-1.5">
                            Email Verification
                            <span className="text-[var(--auth-err)] text-[10px] normal-case font-bold tracking-normal">required</span>
                          </p>
                          <p className="text-[11px] text-[var(--auth-ink-3)] mt-0.5">
                            {otpVerified
                              ? "Code entered. We'll confirm it when you create your account."
                              : 'Step 1 of 2 — verify your email to continue'}
                          </p>
                        </div>
                        {otpVerified
                          ? <CheckCircle2 className="w-5 h-5 text-[var(--auth-ok)] shrink-0" />
                          : <span className="text-[10px] text-[var(--auth-ink-3)] border border-[var(--auth-line)] rounded-full px-2 py-0.5">1/2</span>
                        }
                      </div>
                      {!otpVerified && (
                        <button
                          ref={otpRef}
                          type="button"
                          onClick={handleContinueToOtp}
                          disabled={sendingOtp}
                          aria-invalid={fieldErrors.otp ? true : undefined}
                          aria-describedby={fieldErrors.otp ? 'auth-otp-error' : undefined}
                          className="qt-btn-secondary text-sm py-2"
                        >
                          {sendingOtp
                            ? <><Loader2 className="w-3.5 h-3.5 animate-spin" /> Sending code…</>
                            : <><Mail className="w-3.5 h-3.5" /> {otpSent ? 'Send a new code' : 'Send verification code'}</>}
                        </button>
                      )}
                      <FieldError id="auth-otp-error" message={fieldErrors.otp} />
                    </motion.div>
                  )}

                  {/* Terms checkbox (sign-up) */}
                  {mode === 'signup' && (
                    <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(6)}>
                      {/* The label toggles the input natively; no extra onClick (it would toggle twice and cancel out). */}
                      <label htmlFor="terms-checkbox" className="flex items-start gap-2.5 cursor-pointer group py-1.5 -my-1.5 select-none [-webkit-tap-highlight-color:transparent]">
                        <div className="relative mt-0.5 shrink-0 p-1 -m-1">
                          <input
                            ref={termsRef}
                            type="checkbox"
                            checked={termsAccepted}
                            onChange={(e) => { setTermsAccepted(e.target.checked); clearFieldError('terms') }}
                            className="peer sr-only"
                            id="terms-checkbox"
                            aria-invalid={fieldErrors.terms ? true : undefined}
                            aria-describedby={fieldErrors.terms ? 'terms-checkbox-text auth-terms-error' : 'terms-checkbox-text'}
                          />
                          <div
                            aria-hidden
                            className={`w-4.5 h-4.5 rounded-md border transition-all duration-200 flex items-center justify-center peer-focus-visible:ring-2 peer-focus-visible:ring-[#00D4FF]/60 peer-focus-visible:ring-offset-1 ${
                              termsAccepted
                                ? 'bg-[#00D4FF] border-[#00D4FF]'
                                : fieldErrors.terms
                                ? 'border-[var(--auth-err)] bg-[var(--auth-panel)]'
                                : 'border-[var(--auth-line)] bg-[var(--auth-panel)] group-hover:border-[var(--auth-line-strong)]'
                            }`}
                            style={{ width: 18, height: 18 }}
                          >
                            {termsAccepted && (
                              <motion.svg
                                initial={{ scale: 0 }} animate={{ scale: 1 }}
                                className="w-3 h-3 text-[#060B12]" viewBox="0 0 12 12" fill="none">
                                <path d="M2 6l3 3 5-5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/>
                              </motion.svg>
                            )}
                          </div>
                        </div>
                        <span id="terms-checkbox-text" className="text-[12px] text-[var(--auth-ink-3)] leading-relaxed">
                          I agree to the{' '}
                          <Link href="/terms" target="_blank" rel="noopener noreferrer"
                            className="text-[var(--auth-accent)] hover:underline" onClick={(e) => e.stopPropagation()}>
                            Terms of Service
                          </Link>
                          {' '}and{' '}
                          <Link href="/privacy" target="_blank" rel="noopener noreferrer"
                            className="text-[var(--auth-accent)] hover:underline" onClick={(e) => e.stopPropagation()}>
                            Privacy Policy
                          </Link>
                          . I understand this is a financial information platform, not investment advice.
                        </span>
                      </label>
                      <FieldError id="auth-terms-error" message={fieldErrors.terms} />
                    </motion.div>
                  )}

                  {/* Cloudflare Turnstile CAPTCHA */}
                  <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(mode === 'signup' ? 7 : 3)}>
                    <TurnstileWidget
                      onVerify={(token) => setTurnstileToken(token)}
                      onExpire={() => setTurnstileToken('')}
                      onError={() => setTurnstileToken('')}
                      theme="auto"
                      resetKey={turnstileResetKey}
                    />
                  </motion.div>

                  {/* Submit */}
                  <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(mode === 'signup' ? 8 : 4)}>
                    <button
                      type="submit"
                      // Stays clickable so a click explains what's missing instead of doing nothing.
                      disabled={isSubmitting}
                      className="qt-btn-primary"
                    >
                      {isSubmitting ? (
                        <><Loader2 className="w-4 h-4 animate-spin" /> {mode === 'signin' ? 'Signing in…' : 'Creating account…'}</>
                      ) : mode === 'signup' ? (
                        <>Step 2: Set Up Passkey <ArrowRight className="w-4 h-4" /></>
                      ) : (
                        <>Sign In <ArrowRight className="w-4 h-4" /></>
                      )}
                    </button>
                    {mode === 'signup' && !otpVerified && (
                      <p className="text-center text-[11px] text-[var(--auth-ink-3)] mt-2">
                        Verify your email above to continue
                      </p>
                    )}
                  </motion.div>
                </form>
              </motion.div>
            )}

            {/* ── STEP: OTP VERIFY ── */}
            {step === 'OTP_VERIFY' && (
              <motion.div key="otp" variants={pageVariants} initial="initial" animate="animate" exit="exit">
                <button
                  type="button"
                  onClick={() => { setStep('EMAIL_FORM'); setOtpError('') }}
                  className="flex items-center gap-1.5 text-[var(--auth-ink-3)] text-sm mb-6 hover:text-[var(--auth-ink-2)] transition-colors"
                >
                  <ArrowLeft className="w-3.5 h-3.5" />
                  Back
                </button>
                <div className="mb-6">
                  <h2 className="text-2xl font-bold text-[var(--auth-ink)]" style={{ fontFamily: 'Syne, sans-serif' }}>
                    Check your inbox
                  </h2>
                  <p className="text-[var(--auth-ink-3)] text-sm mt-2">
                    We sent a 6-digit code to{' '}
                    <span className="text-[var(--auth-ink-2)] font-medium" style={{ fontFamily: 'JetBrains Mono, monospace' }}>
                      {email}
                    </span>
                  </p>
                  <p className="text-[var(--auth-ink-3)] text-xs mt-1">Check your spam folder if you don't see it.</p>
                </div>

                <OtpInput
                  onComplete={acceptOtp}
                  onChange={(code) => { setOtpDraft(code); if (otpError) setOtpError('') }}
                  onResend={handleResendOtp}
                  resendCooldown={OTP_RESEND_COOLDOWN_SECONDS}
                  isVerified={otpVerified}
                  error={otpError}
                  verifiedLabel="Code entered"
                />
                {!otpVerified && (
                  <button
                    type="button"
                    onClick={() => acceptOtp(otpDraft)}
                    disabled={!isCompleteOtp(otpDraft)}
                    className="qt-btn-primary mt-5"
                  >
                    Continue <ArrowRight className="w-4 h-4" />
                  </button>
                )}
              </motion.div>
            )}

            {/* ── STEP: PASSKEY SETUP (Step 2 of signup) ── */}
            {step === 'PASSKEY_SETUP' && (
              <motion.div key="passkey-setup" variants={pageVariants} initial="initial" animate="animate" exit="exit">
                <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(0)} className="mb-6">
                  <div className="flex items-center gap-3 mb-4">
                    <div className="w-10 h-10 rounded-xl bg-[#00D4FF]/10 border border-[#00D4FF]/20 flex items-center justify-center">
                      <Fingerprint className="w-5 h-5 text-[var(--auth-accent)]" />
                    </div>
                    <div>
                      <div className="text-[10px] text-[var(--auth-ink-3)] uppercase tracking-widest font-semibold">Step 2 of 2</div>
                      <h2 className="text-xl font-bold text-[var(--auth-ink)]" style={{ fontFamily: 'Syne, sans-serif' }}>
                        Secure with Passkey
                      </h2>
                    </div>
                  </div>
                  <p className="text-[var(--auth-ink-3)] text-sm leading-relaxed">
                    Add biometric authentication — fingerprint or Face ID — for faster, password-free logins.
                    Your credentials never leave your device.
                  </p>
                </motion.div>

                {error && (
                  <motion.div
                    role="alert"
                    initial={{ opacity: 0, y: -6 }} animate={{ opacity: 1, y: 0 }}
                    className="flex items-center gap-2.5 p-3 mb-4 rounded-xl bg-[#FF4757]/10 border border-[#FF4757]/25 text-[var(--auth-err)] text-sm"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0" />
                    {error}
                  </motion.div>
                )}

                <motion.div initial={fieldInitial()} animate={fieldAnimate()} transition={fieldTransition(1)} className="space-y-3">
                  {passkeySupported ? (
                    <button
                      type="button"
                      onClick={handlePasskeySetup}
                      disabled={passkeyLoading}
                      className="qt-btn-primary"
                    >
                      {passkeyLoading ? (
                        <><Loader2 className="w-4 h-4 animate-spin" /> Setting up passkey…</>
                      ) : (
                        <><Fingerprint className="w-4 h-4" /> Set Up Passkey</>
                      )}
                    </button>
                  ) : (
                    <div className="w-full py-3 px-4 rounded-xl border border-[var(--auth-line)] bg-[#0D1828]/50 text-[var(--auth-ink-3)] text-sm text-center">
                      Passkey not available on this device
                    </div>
                  )}

                  <button
                    type="button"
                    onClick={handleSkipPasskey}
                    className="qt-btn-secondary text-sm"
                  >
                    Skip for now
                  </button>

                  <p className="text-center text-[11px] text-[var(--auth-ink-3)]">
                    You can always set up a passkey later in Settings
                  </p>
                </motion.div>
              </motion.div>
            )}

            {/* ── STEP: SUCCESS ── */}
            {step === 'SUCCESS' && (
              <motion.div
                key="success"
                initial={{ opacity: 0, scale: 0.92 }}
                animate={{ opacity: 1, scale: 1 }}
                className="text-center py-8"
              >
                <motion.div
                  initial={{ scale: 0 }}
                  animate={{ scale: 1 }}
                  transition={{ type: 'spring', stiffness: 300, damping: 20 }}
                  className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-[#00E5A0]/15 border border-[#00E5A0]/40 mb-5"
                >
                  <CheckCircle2 className="w-8 h-8 text-[var(--auth-ok)]" />
                </motion.div>
                <h2 className="text-2xl font-bold text-[var(--auth-ink)] mb-2" style={{ fontFamily: 'Syne, sans-serif' }}>
                  {mode === 'signup' ? 'Account created!' : 'Welcome back!'}
                </h2>
                <p className="text-[var(--auth-ink-3)] text-sm">Redirecting to your dashboard…</p>
                <div className="mt-4 flex justify-center">
                  <motion.div
                    className="h-0.5 bg-gradient-to-r from-[#00D4FF] to-[#00E5A0] rounded-full"
                    initial={{ width: 0 }}
                    animate={{ width: '80px' }}
                    transition={{ duration: 1.2 }}
                  />
                </div>
              </motion.div>
            )}

          </AnimatePresence>

          {/* ── Footer nav ── */}
          {step !== 'SUCCESS' && step !== 'PASSKEY_SETUP' && (
            <div className="mt-6 pt-5 border-t border-[var(--auth-line)] flex items-center justify-center gap-4 text-xs text-[var(--auth-ink-3)] shrink-0">
              <Link href="/" className="inline-flex min-h-[44px] items-center px-1 hover:text-[var(--auth-ink)] transition-colors">← Dashboard</Link>
              <span>·</span>
              <Link href="/terms" className="inline-flex min-h-[44px] items-center px-1 hover:text-[var(--auth-ink)] transition-colors">Terms</Link>
              <span>·</span>
              <Link href="/privacy" className="inline-flex min-h-[44px] items-center px-1 hover:text-[var(--auth-ink)] transition-colors">Privacy</Link>
            </div>
          )}

        </div>
      </div>
    </div>
  )
}
