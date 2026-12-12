'use client'

/**
 * React Query wiring for linked brokerage accounts, shared by the desktop and
 * mobile views. Every write invalidates linkedKeys.all so the settings list,
 * the portfolio section and the connect flow stay in step.
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { holdingsPollInterval, isLinkedDisabled, linkedApi, linkedKeys, type ExchangeBody } from '@/lib/linked'

/** Mutations that finish a connection. The connect sheet must not close while one is running. */
export const WRITE_KEY = ['linked', 'connect-write'] as const

const noRetryWhenDisabled = (count: number, e: unknown) => !isLinkedDisabled(e) && count < 1

export function useBrokers(enabled = true) {
  return useQuery({ queryKey: linkedKeys.brokers, queryFn: linkedApi.brokers, enabled, staleTime: 60_000, retry: noRetryWhenDisabled })
}

export function useConnections(enabled = true) {
  return useQuery({ queryKey: linkedKeys.connections, queryFn: linkedApi.connections, enabled, staleTime: 20_000, retry: noRetryWhenDisabled })
}

/** pollSince: timestamp when polling started (right after connecting), or null for no polling. */
export function useLinkedHoldings(enabled = true, pollSince: number | null = null) {
  return useQuery({
    queryKey: linkedKeys.holdings,
    queryFn: linkedApi.holdings,
    enabled,
    staleTime: 20_000,
    retry: noRetryWhenDisabled,
    refetchInterval: (q) => holdingsPollInterval(pollSince, q.state.data?.holdings.length),
  })
}

export function useLinkedMutations() {
  const qc = useQueryClient()
  const invalidate = () => qc.invalidateQueries({ queryKey: linkedKeys.all })
  return {
    exchange: useMutation({ mutationKey: WRITE_KEY, mutationFn: (body: ExchangeBody) => linkedApi.exchange(body), onSuccess: invalidate }),
    snaptradeComplete: useMutation({ mutationKey: WRITE_KEY, mutationFn: (body: { authorization_id: string; broker_slug: string }) => linkedApi.snaptradeComplete(body), onSuccess: invalidate }),
    sync: useMutation({ mutationFn: (id: string) => linkedApi.sync(id), onSuccess: invalidate }),
    remove: useMutation({ mutationFn: (id: string) => linkedApi.remove(id), onSuccess: invalidate }),
    invalidate,
  }
}
