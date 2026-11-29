'use client'

/**
 * Copilot in-app actions (desktop and mobile Copilot share these):
 *  - CopilotActionButtons: navigate / open_settings actions as buttons the user taps.
 *  - CopilotThemeToast: "Switched to dark mode · Undo" after a set_theme action.
 */
import { useEffect } from 'react'
import { ArrowRight, Moon, Settings, Sun, Undo2, X } from 'lucide-react'
import type { CopilotLinkAction, CopilotTheme } from '@/lib/copilot-actions'
import { cn } from '@/lib/utils'

export function CopilotActionButtons({
  actions,
  onOpen,
  compact,
}: {
  actions: CopilotLinkAction[]
  onOpen: (path: string) => void
  compact?: boolean
}) {
  if (!actions.length) return null
  return (
    <ul className={cn('flex flex-wrap gap-2', compact ? 'mt-2.5' : 'mt-3')} aria-label="Suggested pages">
      {actions.map((a) => {
        const Icon = a.type === 'open_settings' ? Settings : ArrowRight
        return (
          <li key={`${a.type}:${a.path}`}>
            <button
              type="button"
              onClick={() => onOpen(a.path)}
              data-testid="copilot-action-button"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-full border border-[var(--cp-line-strong)] bg-[var(--cp-panel)] px-3.5 py-1.5 text-[14px] font-semibold text-[var(--cp-ink)] hover:border-[var(--cp-accent)] hover:text-[var(--cp-accent-ink)]"
            >
              {a.label}
              <Icon className="h-4 w-4" aria-hidden />
            </button>
          </li>
        )
      })}
    </ul>
  )
}

export function CopilotThemeToast({
  theme,
  onUndo,
  onDismiss,
  durationMs = 8000,
}: {
  theme: CopilotTheme
  onUndo?: () => void
  onDismiss: () => void
  durationMs?: number
}) {
  useEffect(() => {
    const t = setTimeout(onDismiss, durationMs)
    return () => clearTimeout(t)
  }, [onDismiss, durationMs, theme])
  const Icon = theme === 'dark' ? Moon : Sun
  return (
    <div
      role="status"
      aria-live="polite"
      className="pointer-events-auto flex items-center gap-3 rounded-xl border border-[var(--cp-line-strong)] bg-[var(--cp-panel)] px-3.5 py-2.5 text-[14px] text-[var(--cp-ink)] shadow-lg"
    >
      <Icon className="h-4 w-4 shrink-0" aria-hidden />
      <span>Switched to {theme} mode</span>
      {onUndo && (
        <button
          type="button"
          onClick={() => {
            onUndo()
            onDismiss()
          }}
          className="inline-flex min-h-[36px] items-center gap-1 rounded-lg px-2 font-semibold text-[var(--cp-accent-ink)] hover:bg-[var(--cp-sunken)]"
        >
          <Undo2 className="h-4 w-4" aria-hidden /> Undo
        </button>
      )}
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Dismiss"
        className="inline-flex min-h-[36px] min-w-[36px] items-center justify-center rounded-lg text-[var(--cp-ink-3)] hover:bg-[var(--cp-sunken)]"
      >
        <X className="h-4 w-4" aria-hidden />
      </button>
    </div>
  )
}
