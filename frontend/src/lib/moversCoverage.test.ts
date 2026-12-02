import { describe, expect, it } from 'vitest'
import { moversCoverageNote } from './moversCoverage'

describe('moversCoverageNote', () => {
  it('is silent for complete, missing or unflagged payloads', () => {
    expect(moversCoverageNote(null)).toBeNull()
    expect(moversCoverageNote(undefined)).toBeNull()
    expect(moversCoverageNote({})).toBeNull()
    expect(moversCoverageNote({ partial: false, usable_quotes: 700, universe_size: 727 })).toBeNull()
  })
  it('says how many stocks are covered when partial', () => {
    expect(moversCoverageNote({ partial: true, usable_quotes: 266, universe_size: 727 })).toBe(
      'Updating, 266 of 727 stocks',
    )
  })
  it('names the previous session, alone or together with the coverage', () => {
    expect(moversCoverageNote({ previous_session: true, session_date: '2026-12-01', partial: false })).toBe(
      'Previous session',
    )
    expect(moversCoverageNote({ previous_session: true, partial: true, usable_quotes: 300, universe_size: 727 })).toBe(
      'Previous session · Updating, 300 of 727 stocks',
    )
    expect(moversCoverageNote({ previous_session: false, partial: false })).toBeNull()
  })
  it('falls back to a bare note without counts', () => {
    expect(moversCoverageNote({ partial: true })).toBe('Updating')
  })
})
