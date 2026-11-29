import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { applyThemeAction, isAllowedPath, parseCopilotAction } from './copilot-actions'
import { streamCopilotAnalysis, type CopilotRoute } from './copilot-engine'
import type { CopilotAction } from './copilot-actions'

describe('parseCopilotAction', () => {
  it('accepts allowlisted actions only', () => {
    expect(parseCopilotAction({ type: 'set_theme', theme: 'dark', label: 'Switched to dark mode' })).toEqual({
      type: 'set_theme', theme: 'dark', label: 'Switched to dark mode',
    })
    expect(parseCopilotAction({ type: 'navigate', path: '/watchlist', label: 'Open Watchlist' })?.type).toBe('navigate')
    expect(parseCopilotAction({ type: 'open_settings', section: 'billing' })).toMatchObject({ path: '/settings#billing' })
    expect(parseCopilotAction({ type: 'navigate', path: '/stocks/AAPL' })).not.toBeNull()
  })

  it('ignores unknown or unsafe actions', () => {
    expect(parseCopilotAction({ type: 'cancel_subscription' })).toBeNull()
    expect(parseCopilotAction({ type: 'place_order', ticker: 'AAPL' })).toBeNull()
    expect(parseCopilotAction({ type: 'set_theme', theme: 'neon' })).toBeNull()
    expect(parseCopilotAction({ type: 'open_settings', section: 'danger' })).toBeNull()
    for (const path of ['/admin', 'https://evil.example', '//evil.example', 'javascript:alert(1)', '/settings/../admin']) {
      expect(isAllowedPath(path)).toBe(false)
      expect(parseCopilotAction({ type: 'navigate', path })).toBeNull()
    }
    expect(parseCopilotAction(null)).toBeNull()
    expect(parseCopilotAction('set_theme')).toBeNull()
  })
})

describe('applyThemeAction', () => {
  beforeEach(() => window.localStorage.clear())

  it('applies the theme as an explicit choice and undo restores the previous one', () => {
    const setTheme = vi.fn()
    const undo = applyThemeAction({ type: 'set_theme', theme: 'dark', label: '' }, setTheme, 'light')
    expect(setTheme).toHaveBeenLastCalledWith('dark')
    expect(window.localStorage.getItem('qt:theme-chosen')).toBe('1')
    expect(undo).toBeTypeOf('function')
    undo?.()
    expect(setTheme).toHaveBeenLastCalledWith('light')
  })

  it('offers no undo when the theme was already set', () => {
    const setTheme = vi.fn()
    expect(applyThemeAction({ type: 'set_theme', theme: 'light', label: '' }, setTheme, 'light')).toBeUndefined()
    expect(setTheme).toHaveBeenCalledWith('light')
  })
})

describe('streamCopilotAnalysis route / action events', () => {
  const realFetch = globalThis.fetch
  afterEach(() => {
    globalThis.fetch = realFetch
  })

  function sse(events: Array<[string, unknown]>): Response {
    const body = events.map(([e, d]) => `event: ${e}\ndata: ${JSON.stringify(d)}\n\n`).join('')
    return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
  }

  it('delivers validated actions and the route, and drops unknown actions', async () => {
    globalThis.fetch = vi.fn(async () => sse([
      ['intent', { intent: 'site_action', symbol: null, symbols: [] }],
      ['route', { lane: 'site_action', tier: null, model_label: null }],
      ['action', { type: 'set_theme', theme: 'dark', label: 'Switched to dark mode' }],
      ['action', { type: 'delete_account' }],
      ['action', { type: 'navigate', path: '/admin' }],
      ['action', { type: 'navigate', path: '/watchlist', label: 'Open Watchlist' }],
      ['token', { text: 'Done' }],
      ['done', { request_id: 'r', conversation_id: 'c', citations: [] }],
    ])) as unknown as typeof fetch
    const actions: CopilotAction[] = []
    const routes: CopilotRoute[] = []
    await streamCopilotAnalysis({ message: 'turn the lights off' }, {
      onAction: (a) => actions.push(a),
      onRoute: (r) => routes.push(r),
    })
    expect(routes).toEqual([{ lane: 'site_action', tier: null, model_label: null }])
    expect(actions.map((a) => a.type)).toEqual(['set_theme', 'navigate'])
  })
})
