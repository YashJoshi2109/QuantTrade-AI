'use client'

import { useMemo } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { CheckCircle2, Circle } from 'lucide-react'
import { isPasswordValid, passwordClassCount, passwordRules } from '@/lib/authValidation'

function getStrength(pw: string) {
  const rules = passwordRules(pw)
  const met = rules.filter((r) => r.met).length
  if (!pw) return { score: 0, label: '', color: '', rules }
  // "Strong" when the password passes the same test the server applies.
  if (isPasswordValid(pw)) return { score: 4, label: 'Strong', color: '#00E5A0', rules }
  if (met <= 2) return { score: 1, label: 'Too weak', color: '#FF4757', rules }
  if (met === 3) return { score: 2, label: 'Weak', color: '#FF8C42', rules }
  return { score: 3, label: 'Almost there', color: '#FFD166', rules }
}

interface PasswordStrengthProps {
  password: string
  className?: string
  /** Lets the password input point at this checklist via aria-describedby. */
  id?: string
}

/**
 * Live checklist of the shared password rules (lib/authValidation).
 * Always rendered so people see the rules before they type.
 */
export function PasswordStrength({ password, className = '', id }: PasswordStrengthProps) {
  const { score, label, color, rules } = useMemo(() => getStrength(password), [password])
  const classCount = passwordClassCount(password)

  return (
    <div id={id} className={`space-y-2.5 ${className}`}>
      {/* Strength bar */}
      <AnimatePresence>
        {password && (
          <motion.div
            initial={{ opacity: 0, height: 0 }}
            animate={{ opacity: 1, height: 'auto' }}
            exit={{ opacity: 0, height: 0 }}
            transition={{ duration: 0.25 }}
            className="space-y-1.5 overflow-hidden"
          >
            <div className="flex items-center justify-between">
              <p className="text-[11px] text-[var(--auth-ink-3)]">Password strength</p>
              <p className="text-[11px] font-semibold" style={{ color }}>{label}</p>
            </div>
            <div className="flex gap-1" aria-hidden>
              {[1, 2, 3, 4].map((seg) => (
                <div key={seg} className="flex-1 h-1 rounded-full bg-[#1E293B] overflow-hidden">
                  <motion.div
                    className="h-full rounded-full"
                    style={{ backgroundColor: color }}
                    initial={{ width: '0%' }}
                    animate={{ width: score >= seg ? '100%' : '0%' }}
                    transition={{ duration: 0.35, delay: seg * 0.05 }}
                  />
                </div>
              ))}
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Rules checklist: length is required, plus at least 3 of the 4 character types */}
      <ul className="grid grid-cols-1 gap-1" aria-label="Password requirements">
        {rules.slice(0, 1).map((rule) => {
          const Icon = rule.met ? CheckCircle2 : Circle
          return (
            <li key={rule.id} className="flex items-center gap-2" style={{ opacity: rule.met ? 1 : 0.7 }}>
              <Icon
                aria-hidden
                className="w-3.5 h-3.5 shrink-0 transition-colors duration-300"
                style={{ color: rule.met ? 'var(--auth-ok)' : 'var(--auth-ink-3)' }}
              />
              <span
                className="text-[11px] transition-colors duration-300"
                style={{ color: rule.met ? 'var(--auth-ink-2)' : 'var(--auth-ink-3)' }}
              >
                {rule.label}
                <span className="sr-only">{rule.met ? ' (done)' : ' (required)'}</span>
              </span>
            </li>
          )
        })}
        <li className="pt-1 text-[11px] font-medium" style={{ color: 'var(--auth-ink-3)' }}>
          And at least 3 of these ({classCount}/4):
        </li>
        {rules.slice(1).map((rule) => {
          const Icon = rule.met ? CheckCircle2 : Circle
          return (
            <li key={rule.id} className="flex items-center gap-2" style={{ opacity: rule.met ? 1 : 0.7 }}>
              <Icon
                aria-hidden
                className="w-3.5 h-3.5 shrink-0 transition-colors duration-300"
                style={{ color: rule.met ? 'var(--auth-ok)' : 'var(--auth-ink-3)' }}
              />
              <span
                className="text-[11px] transition-colors duration-300"
                style={{ color: rule.met ? 'var(--auth-ink-2)' : 'var(--auth-ink-3)' }}
              >
                {rule.label}
                <span className="sr-only">{rule.met ? ' (done)' : ' (one of 4)'}</span>
              </span>
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/** @deprecated use isPasswordValid from '@/lib/authValidation'. */
export const isPasswordStrong = isPasswordValid
