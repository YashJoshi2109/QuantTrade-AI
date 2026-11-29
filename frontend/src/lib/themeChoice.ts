/**
 * Theme defaults and explicit choices.
 *
 * - Phones (< 768px) start in dark until the user picks a theme; desktop keeps
 *   the light default. The first paint is handled by MOBILE_DARK_DEFAULT_SCRIPT
 *   (inline in <head>, before next-themes reads localStorage), so there is no
 *   light flash.
 * - A pick in Settings or the header toggle is an explicit choice (CHOSEN_KEY).
 *   The account preference column defaults to "light", so "light" from the
 *   server cannot be told apart from "never chose": on a phone without an
 *   explicit choice it must not override the dark default.
 */
export const CHOSEN_KEY = 'qt:theme-chosen'
export const MOBILE_QUERY = '(max-width: 767px)'

/** Inline <head> script: phone + no stored theme -> store dark before first paint. */
export const MOBILE_DARK_DEFAULT_SCRIPT =
  `try{if(!localStorage.getItem('theme')&&window.matchMedia('${MOBILE_QUERY}').matches){localStorage.setItem('theme','dark')}}catch(e){}`

export function markThemeChosen(): void {
  try {
    window.localStorage.setItem(CHOSEN_KEY, '1')
  } catch {
    /* storage blocked: the choice still applies for this visit */
  }
}

export function themeWasChosen(): boolean {
  try {
    return window.localStorage.getItem(CHOSEN_KEY) === '1'
  } catch {
    return false
  }
}

/** Set the theme as the user's own choice (Settings, header toggles). */
export function chooseTheme(setTheme: (t: string) => void, theme: 'light' | 'dark'): void {
  markThemeChosen()
  setTheme(theme)
}

/**
 * Whether the account's stored theme should replace the current one on load.
 * Dark always applies; light applies on desktop, or on a phone only when the
 * user has explicitly chosen a theme on this device.
 */
export function shouldApplyServerTheme(server: 'light' | 'dark', current: string | undefined, opts: { isMobile: boolean; chosen: boolean }): boolean {
  if (server === current) return false
  if (server === 'dark') return true
  return !opts.isMobile || opts.chosen
}
