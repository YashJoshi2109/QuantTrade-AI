/**
 * Run `cb` once the main thread is idle (after hydration and first paint).
 * Falls back to a timeout where requestIdleCallback is missing (Safari).
 * Returns a cancel function, so it can be returned from a useEffect.
 */
export function onIdle(cb: () => void, timeout = 3000): () => void {
  if (typeof window === 'undefined') return () => {}
  const w = window as Window & {
    requestIdleCallback?: (fn: () => void, opts?: { timeout: number }) => number
    cancelIdleCallback?: (id: number) => void
  }
  if (typeof w.requestIdleCallback === 'function') {
    const id = w.requestIdleCallback(cb, { timeout })
    return () => w.cancelIdleCallback?.(id)
  }
  const id = window.setTimeout(cb, 1200)
  return () => window.clearTimeout(id)
}

/**
 * Run `cb` once the page has not scrolled for `quietMs`, then when the main
 * thread is idle. Heavy mounts (WebGL globe) wait for this so they never land
 * in the middle of a scroll gesture. Returns a cancel function.
 */
export function onScrollIdle(cb: () => void, quietMs = 300, idleTimeout = 3000): () => void {
  if (typeof window === 'undefined') return () => {}
  let timer = 0
  let cancelIdle: (() => void) | null = null
  let done = false
  const stopListening = () => {
    window.removeEventListener('scroll', arm, true)
    window.removeEventListener('touchmove', arm, true)
  }
  function arm() {
    window.clearTimeout(timer)
    timer = window.setTimeout(() => {
      stopListening()
      cancelIdle = onIdle(() => {
        done = true
        cb()
      }, idleTimeout)
    }, quietMs)
  }
  window.addEventListener('scroll', arm, { capture: true, passive: true })
  window.addEventListener('touchmove', arm, { capture: true, passive: true })
  arm()
  return () => {
    if (done) return
    window.clearTimeout(timer)
    stopListening()
    cancelIdle?.()
  }
}
