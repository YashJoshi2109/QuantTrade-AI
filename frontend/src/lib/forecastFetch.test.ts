import { describe, expect, it, vi } from 'vitest'
import { fetchForecastJson, isPendingForecast, pollDelayMs } from './forecastFetch'

const json = (status: number, body: unknown) =>
  ({ status, ok: status >= 200 && status < 300, json: async () => body }) as unknown as Response

describe('fetchForecastJson', () => {
  it('returns the forecast on 200', async () => {
    const f = vi.fn().mockResolvedValue(json(200, { ticker: 'AAPL' }))
    expect(await fetchForecastJson('/x', { fetchImpl: f as never })).toEqual({ status: 'ready', data: { ticker: 'AAPL' } })
    expect(f).toHaveBeenCalledTimes(1)
  })

  it('polls while the server says pending, waiting as long as it asks', async () => {
    const f = vi
      .fn()
      .mockResolvedValueOnce(json(202, { status: 'pending', retry_after_s: 12 }))
      .mockResolvedValueOnce(json(202, { status: 'pending', retry_after_s: 12 }))
      .mockResolvedValueOnce(json(200, { ticker: 'TSLA' }))
    const sleep = vi.fn().mockResolvedValue(undefined)
    const out = await fetchForecastJson('/x', { fetchImpl: f as never, sleep })
    expect(out).toEqual({ status: 'ready', data: { ticker: 'TSLA' } })
    expect(sleep.mock.calls.map((c) => c[0])).toEqual([12000, 12000])
  })

  it('gives up with pending after maxPolls instead of looping forever', async () => {
    const f = vi.fn().mockResolvedValue(json(202, { status: 'pending' }))
    const sleep = vi.fn().mockResolvedValue(undefined)
    const out = await fetchForecastJson('/x', { fetchImpl: f as never, sleep, maxPolls: 3 })
    expect(out).toEqual({ status: 'pending' })
    expect(f).toHaveBeenCalledTimes(4)
  })

  it('throws the server detail on errors', async () => {
    const f = vi.fn().mockResolvedValue(json(422, { detail: 'needs at least 500 closes' }))
    await expect(fetchForecastJson('/x', { fetchImpl: f as never })).rejects.toThrow('needs at least 500 closes')
  })

  it('stops polling as soon as the signal aborts (unmount)', async () => {
    const ctrl = new AbortController()
    const f = vi.fn().mockResolvedValue(json(202, { status: 'pending' }))
    const sleep = vi.fn().mockImplementation(async () => {
      ctrl.abort()
    })
    await expect(fetchForecastJson('/x', { fetchImpl: f as never, sleep, signal: ctrl.signal })).rejects.toThrow(/abort/i)
    expect(f).toHaveBeenCalledTimes(1)
  })

  it('does not even start when already aborted, and passes the signal to fetch', async () => {
    const ctrl = new AbortController()
    const f = vi.fn().mockResolvedValue(json(200, { ok: 1 }))
    await fetchForecastJson('/x', { fetchImpl: f as never, signal: ctrl.signal })
    expect(f.mock.calls[0][1]).toEqual({ signal: ctrl.signal })
    ctrl.abort()
    await expect(fetchForecastJson('/x', { fetchImpl: f as never, signal: ctrl.signal })).rejects.toThrow(/abort/i)
  })

  it('keeps the poll delay within 5 to 30 seconds', () => {
    expect(pollDelayMs(1)).toBe(5000)
    expect(pollDelayMs(900)).toBe(30000)
    expect(pollDelayMs(undefined)).toBe(15000)
    expect(isPendingForecast({ status: 'pending' })).toBe(true)
    expect(isPendingForecast({ ticker: 'A' })).toBe(false)
  })
})
