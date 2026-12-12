'use client'

/**
 * ONE app-wide subscription to /api/v1/system/status. The pill, the popover,
 * the mobile sheet, /status and the Copilot banner all read this context.
 * An open tab polls every 5 s, or every second while a component that shows
 * the per-service details is mounted (useLiveSystemStatus: /status page, open
 * popover/sheet). None while hidden (React Query skips interval refetches when
 * the document is not visible); 10 s after a failed request.
 */
import { createContext, ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  appendHistory,
  fetchSystemStatus,
  pollInterval,
  type History,
  type SystemStatus,
} from '@/lib/systemStatus'

interface Ctx {
  data: SystemStatus | undefined
  /** Date.now() when `data` arrived (for skew-free "checked Xs ago"). */
  receivedAt: number
  isLoading: boolean
  /** Last request failed (data may still hold the previous snapshot). */
  failed: boolean
  history: History
  /** Register a viewer of the live details; returns the unregister fn. */
  watchLive: () => () => void
}

const SystemStatusContext = createContext<Ctx | null>(null)

export const SYSTEM_STATUS_QUERY_KEY = ['system-status'] as const

export function SystemStatusProvider({ children }: { children: ReactNode }) {
  const [liveViewers, setLiveViewers] = useState(0)
  const watchLive = useCallback(() => {
    setLiveViewers((n) => n + 1)
    return () => setLiveViewers((n) => Math.max(0, n - 1))
  }, [])
  const live = liveViewers > 0
  const q = useQuery({
    queryKey: SYSTEM_STATUS_QUERY_KEY,
    queryFn: ({ signal }) => fetchSystemStatus(signal),
    refetchInterval: (query) => pollInterval(query.state.status === 'error' || query.state.fetchFailureCount > 0, live),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
    refetchOnMount: true,
    staleTime: 0,
    retry: false,
    // background poll: GlobalDataLoadingBar ignores it
    meta: { background: true },
  })
  const [history, setHistory] = useState<History>({})
  const receivedAt = useRef(0)
  const updatedAt = q.dataUpdatedAt

  useEffect(() => {
    if (!q.data || !updatedAt) return
    receivedAt.current = updatedAt
    setHistory((prev) => appendHistory(prev, q.data as SystemStatus, Date.now()))
  }, [q.data, updatedAt])

  const value = useMemo<Ctx>(
    () => ({
      data: q.data,
      receivedAt: updatedAt || receivedAt.current,
      isLoading: q.isLoading,
      failed: q.isError || q.failureCount > 0,
      history,
      watchLive,
    }),
    [q.data, updatedAt, q.isLoading, q.isError, q.failureCount, history, watchLive],
  )
  return <SystemStatusContext.Provider value={value}>{children}</SystemStatusContext.Provider>
}

const EMPTY: Ctx = { data: undefined, receivedAt: 0, isLoading: true, failed: false, history: {}, watchLive: () => () => {} }

export function useSystemStatus(): Ctx {
  return useContext(SystemStatusContext) ?? EMPTY
}

/** Poll every second while the calling component is mounted and `active`. */
export function useLiveSystemStatus(active = true): void {
  const { watchLive } = useSystemStatus()
  useEffect(() => {
    if (!active) return
    return watchLive()
  }, [active, watchLive])
}

/** Re-render every `ms` so ages tick even when no new snapshot arrives. */
export function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), ms)
    return () => window.clearInterval(id)
  }, [ms])
  return now
}
