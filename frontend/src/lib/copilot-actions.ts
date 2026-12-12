/**
 * In-app actions the Copilot can ask for (SSE `action` event).
 *
 * The backend only emits; the client applies. Allowlist only, mirrored from
 * backend/app/services/copilot/actions.py (a backend test checks the two lists match):
 *   set_theme      {theme: 'light' | 'dark'}  applied at once, with an Undo
 *   navigate       {path}                      a button the user taps
 *   open_settings  {section}                   a button -> /settings#<section>
 * Anything else (billing changes, deletions, trades) is never accepted.
 * Shared by the desktop and mobile Copilot views.
 */
import { chooseTheme } from '@/lib/themeChoice'

export type CopilotTheme = 'light' | 'dark'

export type CopilotAction =
  | { type: 'set_theme'; theme: CopilotTheme; label: string }
  | { type: 'navigate'; path: string; label: string }
  | { type: 'open_settings'; section: string; path: string; label: string }

export type CopilotLinkAction = Extract<CopilotAction, { type: 'navigate' | 'open_settings' }>

export const NAV_PATHS: ReadonlySet<string> = new Set([
  '/', '/about', '/alerts', '/auth', '/auth/forgot-password', '/backtest', '/backtest/classic',
  '/community', '/compare', '/copilot', '/dividends', '/earnings', '/game', '/glossary', '/help',
  '/ideas-lab', '/markets', '/markets/movers', '/methodology', '/monitor', '/notifications', '/outlook',
  '/portfolio', '/pricing', '/privacy', '/research', '/screener', '/settings', '/settings/notifications',
  '/settings/profile', '/status', '/stocks', '/terms', '/watchlist',
])

export const SETTINGS_SECTIONS: readonly string[] = ['appearance', 'profile', 'security', 'copilot', 'billing', 'brokerage', 'notifications']

const STOCK_PATH = /^\/stocks\/[A-Z][A-Z0-9.-]{0,9}$/

export function isAllowedPath(path: unknown): path is string {
  return typeof path === 'string' && (NAV_PATHS.has(path) || STOCK_PATH.test(path))
}

function label(raw: unknown, fallback: string): string {
  return typeof raw === 'string' && raw.trim() ? raw.trim().slice(0, 60) : fallback
}

/** Validated action from an SSE payload, or null (unknown / not allowlisted). */
export function parseCopilotAction(data: unknown): CopilotAction | null {
  if (!data || typeof data !== 'object') return null
  const d = data as Record<string, unknown>
  switch (d.type) {
    case 'set_theme':
      if (d.theme !== 'light' && d.theme !== 'dark') return null
      return { type: 'set_theme', theme: d.theme, label: label(d.label, `Switched to ${d.theme} mode`) }
    case 'navigate':
      if (!isAllowedPath(d.path)) return null
      return { type: 'navigate', path: d.path, label: label(d.label, 'Open page') }
    case 'open_settings': {
      const section = typeof d.section === 'string' ? d.section : ''
      if (!SETTINGS_SECTIONS.includes(section)) return null
      return { type: 'open_settings', section, path: `/settings#${section}`, label: label(d.label, 'Open settings') }
    }
    default:
      return null
  }
}

export function isLinkAction(a: CopilotAction): a is CopilotLinkAction {
  return a.type === 'navigate' || a.type === 'open_settings'
}

/**
 * Apply a theme action as the user's own choice. Returns an undo function that
 * restores the theme in use before (undefined when nothing changed).
 */
export function applyThemeAction(
  action: Extract<CopilotAction, { type: 'set_theme' }>,
  setTheme: (t: string) => void,
  current: string | undefined,
): (() => void) | undefined {
  const previous: CopilotTheme = current === 'dark' ? 'dark' : 'light'
  chooseTheme(setTheme, action.theme)
  if (previous === action.theme) return undefined
  return () => chooseTheme(setTheme, previous)
}
