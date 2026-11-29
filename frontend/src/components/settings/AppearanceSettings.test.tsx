import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

const setTheme = vi.fn()
let resolvedTheme = 'light'
vi.mock('next-themes', () => ({ useTheme: () => ({ resolvedTheme, setTheme, theme: resolvedTheme }) }))

import AppearanceSettings from './AppearanceSettings'

describe('AppearanceSettings', () => {
  afterEach(() => { cleanup(); setTheme.mockClear() })

  it('is a labelled radio group reflecting the current theme', () => {
    resolvedTheme = 'dark'
    render(<AppearanceSettings />)
    expect(screen.getByRole('radiogroup', { name: 'Theme' })).toBeTruthy()
    expect(screen.getByRole('radio', { name: /Dark/ }).getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('radio', { name: /Light/ }).getAttribute('aria-checked')).toBe('false')
  })

  it('switches the theme on click', () => {
    resolvedTheme = 'light'
    render(<AppearanceSettings />)
    fireEvent.click(screen.getByRole('radio', { name: /Dark/ }))
    expect(setTheme).toHaveBeenCalledWith('dark')
  })
})
