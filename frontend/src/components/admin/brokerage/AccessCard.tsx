'use client'

import { FormEvent, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Card, CardSkeleton, ConfirmDialog, ErrorBox, Note, TableWrap, td, th, useAdminQuery } from '@/components/admin/AdminUI'
import { AdminApiError, adminSend, fmtDate } from '@/lib/admin'
import {
  MODE_HELP, MODE_LABEL, defaultRuleText, putMode, slotsRemainingText, userLabel, type AccessMode, type AccessState, type GrantRow,
} from '@/lib/adminBrokerage'
import { cn } from '@/lib/utils'

const MODES: AccessMode[] = ['admins_only', 'allowlist', 'everyone']
const control = 'rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs dark:border-slate-700 dark:bg-[#0a1120]'
const btn = 'rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium hover:bg-slate-50 disabled:opacity-40 dark:border-slate-700 dark:hover:bg-slate-800'
const LIMITS = [1, 2, 3, 4, 5]

export default function AccessCard({ announce }: { announce: (m: string) => void }) {
  const q = useAdminQuery<AccessState>('/linked/access')
  const qc = useQueryClient()
  const [target, setTarget] = useState<AccessMode | null>(null)
  const [understood, setUnderstood] = useState(false)
  const [revoking, setRevoking] = useState<GrantRow | null>(null)
  const [who, setWho] = useState('')
  const [note, setNote] = useState('')
  const [limit, setLimit] = useState('')
  const [addReason, setAddReason] = useState('')
  const [limitChange, setLimitChange] = useState<{ g: GrantRow; value: string } | null>(null)
  const [formErr, setFormErr] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const refresh = () => qc.invalidateQueries({ queryKey: ['admin'] })
  const a = q.data

  const add = async (e: FormEvent) => {
    e.preventDefault()
    const v = who.trim()
    if (!v) { setFormErr('Enter an email address or a user id.'); return }
    if (addReason.trim().length < 5) { setFormErr('Give a reason of at least 5 characters. It is written to the audit log.'); return }
    setAdding(true); setFormErr(null)
    try {
      const body: Record<string, unknown> = { ...(/^\d+$/.test(v) ? { user_id: Number(v) } : { email: v }), reason: addReason.trim() }
      if (note.trim()) body.note = note.trim()
      if (limit) body.limit_override = Number(limit)
      const r = await adminSend<{ user: { email_masked: string | null; username: string | null; id: number }; created: boolean }>('PUT', '/linked/access/grants', body)
      announce(r.created ? `Added ${userLabel(r.user)} to the allowlist.` : `${userLabel(r.user)} was already on the allowlist. Updated.`)
      setWho(''); setNote(''); setLimit(''); setAddReason('')
      refresh()
    } catch (err) {
      setFormErr(err instanceof Error ? err.message : 'Could not add that user')
    } finally { setAdding(false) }
  }

  const setUserLimit = async (g: GrantRow, value: string, reason: string) => {
    try {
      await adminSend('PATCH', `/linked/access/grants/${g.user.id}`, { limit_override: value ? Number(value) : null, reason })
      announce(`${userLabel(g.user)} now has a lifetime limit of ${value || a?.user_default_limit}.`)
    } finally { refresh() }
  }

  const remaining = a?.slots_remaining ?? 0
  const everyone = target === 'everyone'
  return (
    <Card title="Users and access" subtitle="Who may create new connections. Existing connections keep working for everyone, whatever the mode.">
      {q.error && <ErrorBox error={q.error} onRetry={() => q.refetch()} />}
      {!a ? <CardSkeleton rows={4} className="border-0 p-0 shadow-none" /> : (
        <>
          <fieldset className="grid gap-2 md:grid-cols-3">
            <legend className="mb-2 text-xs font-semibold text-slate-700 dark:text-slate-200">Access mode</legend>
            {MODES.map((m) => {
              const checked = a.source === 'setting' && a.mode === m
              return (
                <label key={m} className={cn('flex cursor-pointer gap-2.5 rounded-xl border p-3 text-xs', checked ? 'border-blue-500 bg-blue-50/60 dark:bg-blue-500/10' : 'border-slate-200 dark:border-slate-800')}>
                  <input type="radio" name="linked-access-mode" className="mt-0.5" checked={checked}
                    onChange={() => { setUnderstood(false); setTarget(m) }} />
                  <span><span className="block font-semibold text-slate-900 dark:text-white">{MODE_LABEL[m]}</span>
                    <span className="mt-0.5 block text-slate-500 dark:text-slate-400">{MODE_HELP[m]}</span></span>
                </label>
              )
            })}
          </fieldset>
          <p className="mt-2 text-[11px] text-slate-500 dark:text-slate-400">
            {a.source === 'default'
              ? `${defaultRuleText(a.default_rule, a.env_listed_count ?? a.env_listed.length)} Choosing a mode here replaces that rule.`
              : 'Set by an admin. Users in LINKED_BETA_USER_IDS are still admitted when the mode is Allowlist.'}
            {a.plaid_env !== 'production' && ' The environment is sandbox, so every user may connect whatever the mode.'}
          </p>
          <p className="mt-1 text-[11px] font-medium text-slate-700 dark:text-slate-200" data-testid="slots-remaining">
            Plaid slots remaining: {remaining}. Slots are permanent: disconnecting does not free one.
          </p>

          <h3 className="mb-2 mt-5 text-xs font-semibold text-slate-700 dark:text-slate-200">Allowlist</h3>
          {a.source === 'setting' && a.mode === 'admins_only' && <p className="mb-2 text-[11px] text-amber-700 dark:text-amber-300">The allowlist is not used while the mode is Admins only. Limits set below still apply.</p>}
          {a.source === 'setting' && a.mode === 'everyone' && <p className="mb-2 text-[11px] text-slate-500">Everyone may connect. Only per-user limits below have an effect.</p>}
          {a.grants.length === 0 && a.env_listed.length === 0 ? (
            <p className="rounded-xl border border-dashed border-slate-200 py-5 text-center text-xs text-slate-400 dark:border-slate-800">No one is on the allowlist.</p>
          ) : (
            <>
              <div className="hidden md:block">
                <TableWrap>
                  <caption className="sr-only">Allowlist</caption>
                  <thead><tr>{['User', 'Added by', 'Added', 'Note', 'Lifetime used', 'Lifetime limit', 'Action'].map((h) => <th scope="col" key={h} className={th}>{h}</th>)}</tr></thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                    {a.grants.map((g) => (
                      <tr key={g.user.id}>
                        <th scope="row" className={cn(td, 'text-left font-normal')}><span className="font-semibold">{g.user.username}</span> <span className="text-slate-400">#{g.user.id}</span><span className="block text-[11px] text-slate-500">{g.user.email_masked}</span></th>
                        <td className={td}>{g.granted_by ? userLabel(g.granted_by) : '—'}</td>
                        <td className={td}>{fmtDate(g.granted_at)}</td>
                        <td className={`${td} max-w-[200px] truncate`} title={g.note || ''}>{g.note || '—'}</td>
                        <td className={td}>{g.used}</td>
                        <td className={td}>
                          <select className={control} value={g.limit_override ?? ''} aria-label={`Lifetime limit for ${userLabel(g.user)}`} onChange={(e) => setLimitChange({ g, value: e.target.value })}>
                            <option value="">Default ({a.user_default_limit})</option>
                            {LIMITS.map((n) => <option key={n} value={n}>{n}</option>)}
                          </select>
                        </td>
                        <td className={td}><button className={cn(btn, 'text-rose-600 dark:text-rose-400')} onClick={() => setRevoking(g)} aria-label={`Remove ${userLabel(g.user)} from the allowlist`}>Remove</button></td>
                      </tr>
                    ))}
                    {a.env_listed.map((r) => (
                      <tr key={`env-${r.user.id}`}>
                        <th scope="row" className={cn(td, 'text-left font-normal')}><span className="font-semibold">{r.user.username}</span> <span className="text-slate-400">#{r.user.id}</span><span className="block text-[11px] text-slate-500">{r.user.email_masked}</span></th>
                        <td className={td} colSpan={3}>From the LINKED_BETA_USER_IDS setting. Change it with a deploy.</td>
                        <td className={td}>{r.used}</td><td className={td}>{r.limit}</td><td className={td}>—</td>
                      </tr>
                    ))}
                  </tbody>
                </TableWrap>
              </div>
              <ul className="space-y-2 md:hidden" aria-label="Allowlist">
                {a.grants.map((g) => (
                  <li key={g.user.id} className="rounded-xl border border-slate-200 p-3 text-xs dark:border-slate-800">
                    <p className="font-semibold">{g.user.username} <span className="font-normal text-slate-400">#{g.user.id}</span></p>
                    <p className="truncate text-slate-500">{g.user.email_masked}</p>
                    <p className="mt-1 text-slate-500">Added {fmtDate(g.granted_at)}{g.granted_by ? ` by ${userLabel(g.granted_by)}` : ''}{g.note ? ` · ${g.note}` : ''}</p>
                    <p className="mt-1 tabular-nums text-slate-500">Lifetime used {g.used}, limit {g.limit}</p>
                    <div className="mt-2 flex items-center gap-2">
                      <select className={control} value={g.limit_override ?? ''} aria-label={`Lifetime limit for ${userLabel(g.user)}`} onChange={(e) => setLimitChange({ g, value: e.target.value })}>
                        <option value="">Default ({a.user_default_limit})</option>
                        {LIMITS.map((n) => <option key={n} value={n}>{n}</option>)}
                      </select>
                      <button className={cn(btn, 'text-rose-600 dark:text-rose-400')} onClick={() => setRevoking(g)} aria-label={`Remove ${userLabel(g.user)} from the allowlist`}>Remove</button>
                    </div>
                  </li>
                ))}
                {a.env_listed.map((r) => (
                  <li key={`env-${r.user.id}`} className="rounded-xl border border-slate-200 p-3 text-xs dark:border-slate-800">
                    <p className="font-semibold">{r.user.username} <span className="font-normal text-slate-400">#{r.user.id}</span></p>
                    <p className="text-slate-500">From the LINKED_BETA_USER_IDS setting. Lifetime used {r.used}, limit {r.limit}.</p>
                  </li>
                ))}
              </ul>
            </>
          )}

          <form onSubmit={add} className="mt-4 grid gap-2 md:grid-cols-[2fr_2fr_1fr_auto] md:items-end" aria-label="Add a user to the allowlist">
            <label className="text-xs"><span className="mb-1 block font-medium text-slate-600 dark:text-slate-300">Email or user id</span>
              <input value={who} onChange={(e) => setWho(e.target.value)} maxLength={255} className={cn(control, 'w-full')} /></label>
            <label className="text-xs"><span className="mb-1 block font-medium text-slate-600 dark:text-slate-300">Note (optional)</span>
              <input value={note} onChange={(e) => setNote(e.target.value)} maxLength={200} className={cn(control, 'w-full')} /></label>
            <label className="text-xs"><span className="mb-1 block font-medium text-slate-600 dark:text-slate-300">Lifetime limit</span>
              <select value={limit} onChange={(e) => setLimit(e.target.value)} className={cn(control, 'w-full')}>
                <option value="">Default ({a.user_default_limit})</option>{LIMITS.map((n) => <option key={n} value={n}>{n}</option>)}
              </select></label>
            <label className="text-xs md:col-span-4"><span className="mb-1 block font-medium text-slate-600 dark:text-slate-300">Reason (required, written to the audit log)</span>
              <input value={addReason} onChange={(e) => setAddReason(e.target.value)} maxLength={2000} className={cn(control, 'w-full')} /></label>
            <button type="submit" disabled={adding} className="rounded-xl bg-blue-600 px-3 py-2 text-xs font-semibold text-white hover:bg-blue-500 disabled:opacity-50">{adding ? 'Adding…' : 'Add to allowlist'}</button>
          </form>
          {formErr && <p role="alert" className="mt-2 text-xs text-rose-600 dark:text-rose-400">{formErr}</p>}
          <div className="mt-2"><Note>A limit raises or lowers how many connections that user can ever make. It never changes the count they have already used, and the shared Plaid slots still run out for everyone.</Note></div>
        </>
      )}

      <ConfirmDialog
        open={!!target} danger={everyone}
        title={target ? `Change access to ${MODE_LABEL[target].toLowerCase()}?` : 'Change access'}
        confirmLabel={everyone ? 'Open to everyone' : 'Change access'}
        extraValid={!everyone || understood}
        description={everyone ? (
          <p>Every signed-in user with a verified email will be able to connect a brokerage. <strong>{slotsRemainingText(remaining)} remain</strong> on the Plaid plan. Each connection uses one slot for good, and disconnecting never gives it back.</p>
        ) : target ? <p>{MODE_HELP[target]} Users who already have a connection keep it.</p> : null}
        onClose={() => setTarget(null)}
        onConfirm={async (reason) => {
          if (!target) return
          try {
            await putMode(target, reason, everyone ? remaining : undefined)
          } catch (e) {
            if (e instanceof AdminApiError && e.detail?.code === 'confirmation_required') {
              refresh()
              throw new Error(`The remaining slots changed to ${e.detail.slots_remaining}. Review the number and confirm again.`)
            }
            throw e
          }
          announce(`Access is now ${MODE_LABEL[target].toLowerCase()}.`)
          refresh()
        }}
      >
        {everyone && (
          <label className="flex items-start gap-2 text-xs text-slate-700 dark:text-slate-200">
            <input type="checkbox" className="mt-0.5" checked={understood} onChange={(e) => setUnderstood(e.target.checked)} />
            <span>I understand that anyone can use up the {slotsRemainingText(remaining)} that remain.</span>
          </label>
        )}
      </ConfirmDialog>
      <ConfirmDialog
        open={!!limitChange} confirmLabel="Change limit"
        title={limitChange ? `Change the lifetime limit for ${userLabel(limitChange.g.user)}?` : 'Change limit'}
        description={<p>The new limit is {limitChange?.value || `the default (${a?.user_default_limit})`}. Their count of connections already used stays as it is.</p>}
        onClose={() => setLimitChange(null)}
        onConfirm={async (reason) => { if (limitChange) await setUserLimit(limitChange.g, limitChange.value, reason) }}
      />
      <ConfirmDialog
        open={!!revoking} danger confirmLabel="Remove from allowlist"
        title={revoking ? `Remove ${userLabel(revoking.user)}?` : 'Remove'}
        description={<p>They can no longer create new connections under the Allowlist mode, and any lifetime limit set for them is cleared. Their existing connections keep working and their lifetime count stays.</p>}
        onClose={() => setRevoking(null)}
        onConfirm={async (reason) => {
          if (!revoking) return
          await adminSend('POST', `/linked/access/grants/${revoking.user.id}/revoke`, { reason })
          announce(`Removed ${userLabel(revoking.user)} from the allowlist.`)
          refresh()
        }}
      />
    </Card>
  )
}
