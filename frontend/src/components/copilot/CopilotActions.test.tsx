import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AssistantAnswer, type CopilotMessageView } from './CopilotAnswer'
import { CopilotActionButtons, CopilotThemeToast } from './CopilotActions'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

const NOW = Date.parse('2026-11-29T15:00:00Z')

describe('Copilot action buttons', () => {
  it('renders a navigate button in the answer and opens the path on tap', () => {
    const msg: CopilotMessageView = {
      id: 'a1', role: 'assistant', timestamp: new Date(NOW), content: '1. Open /auth/forgot-password. [kb:reset-password]',
      done: { request_id: 'r', conversation_id: 'c', citations: [] },
      actions: [
        { type: 'navigate', path: '/auth/forgot-password', label: 'Open Reset password' },
        { type: 'open_settings', section: 'billing', path: '/settings#billing', label: 'Open Billing & Subscription settings' },
      ],
    }
    const onOpen = vi.fn()
    render(<AssistantAnswer msg={msg} now={NOW} onCitationClick={() => {}} onOpenAction={onOpen} />)
    fireEvent.click(screen.getByRole('button', { name: /open reset password/i }))
    expect(onOpen).toHaveBeenCalledWith('/auth/forgot-password')
    fireEvent.click(screen.getByRole('button', { name: /open billing & subscription settings/i }))
    expect(onOpen).toHaveBeenLastCalledWith('/settings#billing')
  })

  it('renders nothing without actions', () => {
    const { container } = render(<CopilotActionButtons actions={[]} onOpen={() => {}} />)
    expect(container.innerHTML).toBe('')
  })
})

describe('CopilotThemeToast', () => {
  it('offers Undo and auto-dismisses', () => {
    vi.useFakeTimers()
    const undo = vi.fn()
    const dismiss = vi.fn()
    render(<CopilotThemeToast theme="dark" onUndo={undo} onDismiss={dismiss} durationMs={1000} />)
    expect(screen.getByRole('status').textContent).toContain('Switched to dark mode')
    fireEvent.click(screen.getByRole('button', { name: /undo/i }))
    expect(undo).toHaveBeenCalledOnce()
    expect(dismiss).toHaveBeenCalled()
    dismiss.mockClear()
    act(() => {
      vi.advanceTimersByTime(1100)
    })
    expect(dismiss).toHaveBeenCalled()
  })

  it('hides Undo when nothing changed', () => {
    render(<CopilotThemeToast theme="light" onDismiss={() => {}} />)
    expect(screen.queryByRole('button', { name: /undo/i })).toBeNull()
  })
})
