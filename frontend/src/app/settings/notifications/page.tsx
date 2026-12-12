'use client'

/**
 * Notification preferences (desktop + mobile, one responsive layout).
 * Reads and writes the same `notifications` preferences as /settings
 * (GET / PATCH /api/v1/users/me/preferences), so a change here is saved to the
 * account and shows up there too. The status line reports what really
 * happened: loading, saving, saved, or the error.
 */
import { useEffect, useId, useState } from 'react'
import Link from 'next/link'
import { ArrowLeft, Bell, Check, Loader2, AlertTriangle } from 'lucide-react'
import AppLayout from '@/components/AppLayout'
import MobileLayout from '@/components/layout/MobileLayout'
import { Switch } from '@/components/ui/switch'
import { useAuth } from '@/contexts/AuthContext'
import { getUserPreferences, putUserPreferences } from '@/lib/api'
import { cn } from '@/lib/utils'

type Key = 'volatility' | 'earnings' | 'security' | 'updates'
const DEFAULTS: Record<Key, boolean> = { volatility: true, earnings: true, security: true, updates: false }
const ITEMS: { id: Key; label: string; desc: string }[] = [
  { id: 'volatility', label: 'Market volatility alerts', desc: 'When a watched symbol moves more than 5% within an hour' },
  { id: 'earnings', label: 'Earnings reports', desc: 'Daily summary of upcoming earnings for your watchlist' },
  { id: 'security', label: 'Security sign-in alerts', desc: 'Email whenever a new device signs in to your account' },
  { id: 'updates', label: 'Product updates', desc: 'New features and improvements' },
]

type Status = 'loading' | 'idle' | 'saving' | 'saved' | 'error' | 'signed-out'

function Row({ item, checked, disabled, onChange }: { item: (typeof ITEMS)[number]; checked: boolean; disabled: boolean; onChange: (v: boolean) => void }) {
  const id = useId()
  return (
    <li className="flex items-center justify-between gap-4 px-4 py-3.5">
      <div className="min-w-0">
        <p id={`${id}-l`} className="text-[14px] font-semibold text-fg-primary">{item.label}</p>
        <p id={`${id}-d`} className="mt-0.5 text-[12px] leading-snug text-fg-muted">{item.desc}</p>
      </div>
      <Switch checked={checked} disabled={disabled} onChange={onChange} labelledBy={`${id}-l`} describedBy={`${id}-d`} />
    </li>
  )
}

function StatusLine({ status }: { status: Status }) {
  const map: Record<Status, { icon: React.ReactNode; text: string; cls: string }> = {
    loading: { icon: <Loader2 className="h-3.5 w-3.5 animate-spin" />, text: 'Loading your preferences…', cls: 'text-fg-muted' },
    idle: { icon: <Check className="h-3.5 w-3.5" />, text: 'Changes save to your account automatically.', cls: 'text-fg-muted' },
    saving: { icon: <Loader2 className="h-3.5 w-3.5 animate-spin" />, text: 'Saving…', cls: 'text-fg-muted' },
    saved: { icon: <Check className="h-3.5 w-3.5" />, text: 'Saved to your account.', cls: 'text-emerald-600 dark:text-emerald-400' },
    error: { icon: <AlertTriangle className="h-3.5 w-3.5" />, text: 'Could not save. Check your connection and try again.', cls: 'text-red-600 dark:text-red-400' },
    'signed-out': { icon: <AlertTriangle className="h-3.5 w-3.5" />, text: 'Sign in to save notification preferences.', cls: 'text-amber-600 dark:text-amber-400' },
  }
  const m = map[status]
  return <p className={cn('flex items-center gap-1.5 px-1 text-[12px]', m.cls)} role="status" aria-live="polite">{m.icon}{m.text}</p>
}

function useNotificationPrefs() {
  const { isAuthenticated, isLoading: authLoading } = useAuth()
  const [prefs, setPrefs] = useState<Record<Key, boolean>>(DEFAULTS)
  const [status, setStatus] = useState<Status>('loading')

  useEffect(() => {
    if (authLoading) return
    if (!isAuthenticated) { setStatus('signed-out'); return }
    let alive = true
    getUserPreferences()
      .then((p) => {
        if (!alive) return
        const n = (p as { notifications?: Partial<Record<Key, boolean>> })?.notifications ?? {}
        setPrefs({ ...DEFAULTS, ...n })
        setStatus('idle')
      })
      .catch(() => alive && setStatus('idle'))
    return () => { alive = false }
  }, [authLoading, isAuthenticated])

  const set = async (k: Key, v: boolean) => {
    const prev = prefs
    const next = { ...prefs, [k]: v }
    setPrefs(next)
    setStatus('saving')
    try {
      await putUserPreferences({ notifications: next })
      setStatus('saved')
    } catch {
      setPrefs(prev)               // roll back: never show a setting that was not saved
      setStatus('error')
    }
  }
  return { prefs, status, set, disabled: status === 'loading' || status === 'signed-out' }
}

function Panel() {
  const { prefs, status, set, disabled } = useNotificationPrefs()
  return (
    <div className="space-y-3">
      <ul className="qt-glass divide-y divide-line-subtle overflow-hidden rounded-2xl">
        {ITEMS.map((item) => (
          <Row key={item.id} item={item} checked={prefs[item.id]} disabled={disabled} onChange={(v) => set(item.id, v)} />
        ))}
      </ul>
      <StatusLine status={status} />
    </div>
  )
}

export default function NotificationsPage() {
  return (
    <>
      <div className="hidden md:block">
        <AppLayout>
          <div className="p-6">
            <div className="mx-auto max-w-2xl space-y-4">
              <div className="flex items-center gap-3">
                <Link href="/settings" aria-label="Back to settings"
                  className="grid h-9 w-9 place-items-center rounded-full border border-line-subtle bg-surface-raised text-fg-primary hover:bg-surface-hover">
                  <ArrowLeft className="h-4 w-4" />
                </Link>
                <h1 className="flex items-center gap-2 text-2xl font-bold text-fg-primary">
                  <Bell className="h-5 w-5 text-amber-500" aria-hidden /> Notifications
                </h1>
              </div>
              <Panel />
            </div>
          </div>
        </AppLayout>
      </div>
      <div className="md:hidden">
        <MobileLayout showNav={false}>
          <div className="space-y-4 pb-4">
            <header className="sticky top-0 z-30 flex items-center gap-2 border-b border-line-subtle bg-chrome/95 px-1 pb-2 pt-safe backdrop-blur-xl">
              <Link href="/settings" aria-label="Back to settings"
                className="grid h-9 w-9 place-items-center rounded-full border border-line-subtle bg-surface-raised text-fg-primary">
                <ArrowLeft className="h-4 w-4" />
              </Link>
              <h1 className="flex items-center gap-2 text-[18px] font-semibold text-fg-primary">
                <Bell className="h-4 w-4 text-amber-500" aria-hidden /> Notifications
              </h1>
            </header>
            <div className="px-1"><Panel /></div>
          </div>
        </MobileLayout>
      </div>
    </>
  )
}
