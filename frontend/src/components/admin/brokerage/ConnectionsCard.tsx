'use client'

import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Search, X } from 'lucide-react'
import {
  Card, CardSkeleton, ConfirmDialog, ErrorBox, StatusPill, TableWrap, cardCls, td, th, useAdminQuery, useDialogFocus,
} from '@/components/admin/AdminUI'
import { adminFetch, adminSend, fmtAgo, fmtDate, fmtInt } from '@/lib/admin'
import {
  DISCONNECT_COPY, SLOT_COPY, STATUS_LABEL, lifetimeText, userLabel, type ConnectionDetail, type ConnectionRow, type ConnectionsPage,
} from '@/lib/adminBrokerage'
import { cn } from '@/lib/utils'

const SORTS = [
  { key: 'created_at', label: 'Created' }, { key: 'last_synced_at', label: 'Last synced' },
  { key: 'institution', label: 'Institution' }, { key: 'status', label: 'Status' }, { key: 'user', label: 'User' },
]
const control = 'rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs dark:border-slate-700 dark:bg-[#0a1120]'
const btn = 'rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium hover:bg-slate-50 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800'

function statusTone(s: string) { return s === 'active' ? 'ok' : s === 'error' ? 'down' : 'degraded' } // eslint-disable-line

function DetailsDialog({ id, onClose }: { id: string | null; onClose: () => void }) {
  const [d, setD] = useState<ConnectionDetail | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const box = useDialogFocus(!!id, onClose, 'button')
  useEffect(() => {
    setD(null); setErr(null)
    if (!id) return
    let stop = false
    adminFetch<ConnectionDetail>(`/linked/connections/${id}`).then((r) => { if (!stop) setD(r) }).catch((e) => { if (!stop) setErr(e.message) })
    return () => { stop = true }
  }, [id])
  if (!id) return null
  return (
    <div className="fixed inset-0 z-[80] flex items-end justify-center bg-black/60 sm:items-center sm:p-4" role="dialog" aria-modal="true" aria-labelledby="conn-detail-title">
      <div ref={box} className={cn(cardCls, 'w-full max-w-md rounded-b-none p-5 sm:rounded-2xl')}>
        <div className="flex items-start justify-between gap-3">
          <h3 id="conn-detail-title" className="text-base font-semibold text-slate-900 dark:text-white">Connection details</h3>
          <button onClick={onClose} aria-label="Close details"><X className="h-4 w-4" /></button>
        </div>
        {err && <p role="alert" className="mt-3 text-xs text-rose-600">{err}</p>}
        {!d && !err && <p role="status" className="mt-3 text-xs text-slate-500">Loading…</p>}
        {d && (
          <dl className="mt-3 space-y-2 text-xs">
            {([
              ['Institution', d.institution_name || '—'], ['User', `${userLabel(d.user)} (#${d.user.id})`], ['Provider', d.provider],
              ['Provider item id', d.provider_item_id], ['Institution id', d.institution_id], ['Status', STATUS_LABEL[d.status] ?? d.status],
              ['Created', fmtDate(d.created_at)], ['Last synced', fmtDate(d.last_synced_at)], ['Last error code', d.last_error_code || '—'],
              ['Accounts', fmtInt(d.accounts)], ['Holdings', fmtInt(d.holdings)],
            ] as const).map(([k, v]) => (
              <div key={k} className="flex justify-between gap-4"><dt className="text-slate-500">{k}</dt><dd className="break-all text-right font-medium text-slate-900 dark:text-white">{v}</dd></div>
            ))}
          </dl>
        )}
        <p className="mt-3 text-[11px] text-slate-400">Opening this view is written to the audit log. Credentials are never shown.</p>
      </div>
    </div>
  )
}

export default function ConnectionsCard({ announce }: { announce: (m: string) => void }) {
  const qc = useQueryClient()
  const [q, setQ] = useState('')
  const [dq, setDq] = useState('')
  const [status, setStatus] = useState('')
  const [provider, setProvider] = useState('')
  const [sort, setSort] = useState('created_at')
  const [order, setOrder] = useState<'asc' | 'desc'>('desc')
  const [page, setPage] = useState(1)
  const [disconnecting, setDisconnecting] = useState<ConnectionRow | null>(null)
  const [details, setDetails] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  useEffect(() => { const t = setTimeout(() => { setDq(q.trim()); setPage(1) }, 250); return () => clearTimeout(t) }, [q])

  const qs = new URLSearchParams({ page: String(page), page_size: '25', sort, order })
  if (dq) qs.set('q', dq)
  if (status) qs.set('status', status)
  if (provider) qs.set('provider', provider)
  const list = useAdminQuery<ConnectionsPage>(`/linked/connections?${qs.toString()}`)
  const data = list.data
  const pages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1
  const toggleSort = (key: string) => {
    if (sort === key) setOrder(order === 'asc' ? 'desc' : 'asc')
    else { setSort(key); setOrder('desc') }
  }
  const refresh = () => qc.invalidateQueries({ queryKey: ['admin'] })
  const name = (c: ConnectionRow) => `${c.institution_name || c.broker_slug || 'connection'} for ${userLabel(c.user)}`

  const sync = async (c: ConnectionRow) => {
    setBusy(c.id)
    try {
      const r = await adminSend<{ status: string }>('POST', `/linked/connections/${c.id}/sync`)
      announce(`Synced ${name(c)}. Status is now ${STATUS_LABEL[r.status] ?? r.status}.`)
    } catch (e) {
      announce(e instanceof Error ? e.message : 'Sync failed')
    } finally { setBusy(null); refresh() }
  }

  const actions = (c: ConnectionRow) => (
    <div className="flex flex-wrap gap-1.5">
      <button className={btn} onClick={() => setDetails(c.id)} aria-label={`Details for ${name(c)}`}>Details</button>
      <button className={btn} disabled={busy === c.id} onClick={() => sync(c)} aria-label={`Sync ${name(c)}`}>{busy === c.id ? 'Syncing…' : 'Sync now'}</button>
      <button className={cn(btn, 'text-rose-600 dark:text-rose-400')} onClick={() => setDisconnecting(c)} aria-label={`Disconnect ${name(c)}`}>Disconnect</button>
    </div>
  )
  const sortHead = (k: string, label: string) => (
    <th scope="col" className={th} aria-sort={sort === k ? (order === 'asc' ? 'ascending' : 'descending') : 'none'}>
      <button onClick={() => toggleSort(k)} className={cn('uppercase', sort === k && 'text-blue-600 dark:text-cyan-400')}>
        {label}{sort === k ? (order === 'asc' ? ' ↑' : ' ↓') : ''}<span className="sr-only">, sort</span>
      </button>
    </th>
  )

  return (
    <Card title="Connections" subtitle={data ? `${fmtInt(data.total)} ${data.total === 1 ? 'connection' : 'connections'}. In-progress connections are not listed.` : 'Loading…'}
      right={
        <div className="flex flex-wrap items-center gap-2">
          <label className="relative">
            <span className="sr-only">Search by user or institution</span>
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-slate-400" aria-hidden />
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="User email or institution" maxLength={100} className={cn(control, 'w-48 pl-8')} />
          </label>
          <label><span className="sr-only">Status filter</span>
            <select value={status} onChange={(e) => { setStatus(e.target.value); setPage(1) }} className={control}>
              <option value="">All statuses</option>
              {Object.entries(STATUS_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
            </select></label>
          <label><span className="sr-only">Provider filter</span>
            <select value={provider} onChange={(e) => { setProvider(e.target.value); setPage(1) }} className={control}>
              <option value="">All providers</option><option value="plaid">Plaid</option><option value="snaptrade">SnapTrade</option>
            </select></label>
        </div>
      }>
      {list.error && <ErrorBox error={list.error} onRetry={() => list.refetch()} />}
      {!data ? <CardSkeleton rows={5} className="border-0 p-0 shadow-none" /> : data.items.length === 0 ? (
        <p className="py-10 text-center text-xs text-slate-400">{dq || status || provider ? 'No connections match these filters.' : 'No one has connected a brokerage yet.'}</p>
      ) : (
        <>
          <div className="hidden md:block">
            <TableWrap>
              <caption className="sr-only">Linked brokerage connections</caption>
              <thead><tr>
                {sortHead("user", "User")}{sortHead("institution", "Institution")}
                <th scope="col" className={th}>Provider</th>{sortHead("status", "Status")}
                {sortHead("created_at", "Created")}{sortHead("last_synced_at", "Last synced")}
                <th scope="col" className={th}>Last error</th><th scope="col" className={th}>Accounts</th><th scope="col" className={th}>Holdings</th>
                <th scope="col" className={th}>Lifetime used</th><th scope="col" className={th}>Actions</th>
              </tr></thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                {data.items.map((c) => (
                  <tr key={c.id}>
                    <th scope="row" className={cn(td, 'text-left font-normal')}>
                      <span className="font-semibold">{c.user.username}</span> <span className="text-slate-400">#{c.user.id}</span>
                      <span className="block text-[11px] text-slate-500">{c.user.email_masked}</span>
                    </th>
                    <td className={td}>{c.institution_name || '—'}{c.broker_slug && c.broker_slug !== 'other' ? <span className="block text-[11px] text-slate-400">{c.broker_slug}</span> : null}</td>
                    <td className={td}>{c.provider}</td>
                    <td className={td}><StatusPill tone={statusTone(c.status)} label={STATUS_LABEL[c.status] ?? c.status} /></td>
                    <td className={td} title={fmtDate(c.created_at)}>{fmtAgo(c.created_at)}</td>
                    <td className={td} title={fmtDate(c.last_synced_at)}>{c.last_synced_at ? fmtAgo(c.last_synced_at) : 'Never'}</td>
                    <td className={td}>{c.last_error_code || '—'}</td>
                    <td className={td}>{fmtInt(c.accounts)}</td><td className={td}>{fmtInt(c.holdings)}</td>
                    <td className={td}>{lifetimeText(c.user_budget_used, c.user_limit)}</td>
                    <td className={td}>{actions(c)}</td>
                  </tr>
                ))}
              </tbody>
            </TableWrap>
          </div>
          <ul className="space-y-2 md:hidden" aria-label="Linked brokerage connections">
            <li className="flex items-center gap-2 text-[11px] text-slate-500">
              <label htmlFor="conn-sort">Sort</label>
              <select id="conn-sort" value={sort} onChange={(e) => setSort(e.target.value)} className={control}>
                {SORTS.map((s) => <option key={s.key} value={s.key}>{s.label}</option>)}
              </select>
              <button className={btn} onClick={() => setOrder(order === 'asc' ? 'desc' : 'asc')} aria-label={`Order: ${order === 'asc' ? 'ascending' : 'descending'}. Switch`}>{order === 'asc' ? 'Ascending' : 'Descending'}</button>
            </li>
            {data.items.map((c) => (
              <li key={c.id} className="rounded-xl border border-slate-200 p-3 text-xs dark:border-slate-800">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-sm font-semibold">{c.institution_name || 'Unknown institution'}</span>
                  <StatusPill tone={statusTone(c.status)} label={STATUS_LABEL[c.status] ?? c.status} />
                </div>
                <p className="mt-0.5 truncate text-slate-500">{c.user.username} #{c.user.id} · {c.user.email_masked}</p>
                <p className="mt-1 tabular-nums text-slate-500">{c.provider} · {fmtInt(c.accounts)} accounts · {fmtInt(c.holdings)} holdings · lifetime {lifetimeText(c.user_budget_used, c.user_limit)}</p>
                <p className="text-slate-400">Created {fmtAgo(c.created_at)} · synced {c.last_synced_at ? fmtAgo(c.last_synced_at) : 'never'}{c.last_error_code ? ` · ${c.last_error_code}` : ''}</p>
                <div className="mt-2">{actions(c)}</div>
              </li>
            ))}
          </ul>
          <div className="mt-3 flex items-center justify-between text-xs text-slate-500">
            <span className="tabular-nums">Page {page} of {pages}</span>
            <div className="flex gap-2">
              <button disabled={page <= 1} onClick={() => setPage(page - 1)} className={btn}>Previous</button>
              <button disabled={page >= pages} onClick={() => setPage(page + 1)} className={btn}>Next</button>
            </div>
          </div>
        </>
      )}
      <DetailsDialog id={details} onClose={() => setDetails(null)} />
      <ConfirmDialog
        open={!!disconnecting} danger confirmLabel="Delete data and disconnect"
        title={disconnecting ? `Disconnect ${disconnecting.institution_name || 'connection'}?` : 'Disconnect'}
        description={<><p>{DISCONNECT_COPY}</p><p className="mt-2 font-medium">{SLOT_COPY}</p></>}
        onClose={() => setDisconnecting(null)}
        onConfirm={async (reason) => {
          if (!disconnecting) return
          await adminSend('POST', `/linked/connections/${disconnecting.id}/disconnect`, { reason })
          announce(`Disconnected ${name(disconnecting)}.`)
          refresh()
        }}
      />
    </Card>
  )
}
