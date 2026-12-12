/**
 * GET /api/v1/forecast/{ticker} answers HTTP 202 {"status":"pending"} when the fit
 * is still running (it carries on in the background and fills the cache). One
 * fetch helper for every caller (research panel, compare table, desktop and
 * mobile) so they all poll the same way instead of treating 202 as a forecast.
 */
export interface PendingForecast {
  status: 'pending'
  ticker?: string
  retry_after_s?: number
}

export type ForecastFetchResult<T> = { status: 'ready'; data: T } | { status: 'pending' }

export function isPendingForecast(x: unknown): x is PendingForecast {
  return typeof x === 'object' && x !== null && (x as { status?: unknown }).status === 'pending'
}

export interface ForecastFetchOptions {
  fetchImpl?: typeof fetch
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>
  /** how many times to ask again while pending (default 8, about 2 minutes at 15 s) */
  maxPolls?: number
  signal?: AbortSignal
}

const abortError = () => new DOMException('The forecast request was aborted', 'AbortError')

/** A sleep that ends early (rejecting) when the signal aborts, so polling stops on unmount. */
const defaultSleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(abortError())
    const t = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(t)
      reject(abortError())
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })

/** Seconds to wait before asking again: the server's hint, kept within 5 to 30 s. */
export function pollDelayMs(retryAfterS: unknown): number {
  const n = typeof retryAfterS === 'number' && Number.isFinite(retryAfterS) ? retryAfterS : 15
  return Math.min(30, Math.max(5, n)) * 1000
}

export async function fetchForecastJson<T>(url: string, opts: ForecastFetchOptions = {}): Promise<ForecastFetchResult<T>> {
  const f = opts.fetchImpl ?? fetch
  const sleep = opts.sleep ?? defaultSleep
  const maxPolls = opts.maxPolls ?? 8
  for (let attempt = 0; ; attempt++) {
    if (opts.signal?.aborted) throw abortError()
    const res = await f(url, { signal: opts.signal })
    if (res.status === 202) {
      const body = await res.json().catch(() => ({}))
      if (attempt >= maxPolls) return { status: 'pending' }
      await sleep(pollDelayMs((body as PendingForecast)?.retry_after_s), opts.signal)
      if (opts.signal?.aborted) throw abortError()
      continue
    }
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new Error(typeof body?.detail === 'string' ? body.detail : `Forecast unavailable (${res.status})`)
    }
    return { status: 'ready', data: (await res.json()) as T }
  }
}
