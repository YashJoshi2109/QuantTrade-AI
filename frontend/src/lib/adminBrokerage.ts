/**
 * Types, copy and helpers for the admin "Brokerage" page.
 *
 * The API returns metadata only: no holdings, balances, account names or
 * market values, and never a credential. Nothing here asks for them.
 */
import { adminSend } from '@/lib/admin'

export type AccessMode = 'admins_only' | 'allowlist' | 'everyone'

export const MODE_LABEL: Record<AccessMode, string> = {
  admins_only: 'Admins only',
  allowlist: 'Allowlist',
  everyone: 'Everyone',
}

export const MODE_HELP: Record<AccessMode, string> = {
  admins_only: 'Only admins can create new connections.',
  allowlist: 'Admins, users on the allowlist below and users in the LINKED_BETA_USER_IDS setting can create new connections. This is the explicit mode: it admits every admin.',
  everyone: 'Any signed-in user with a verified email can create new connections, until the slots run out.',
}

/** Emails are masked by the API. Real addresses only through the console's reveal flow. */
export interface UserRef { id: number; email_masked: string | null; username: string | null }

export type DefaultRule = 'env_list' | 'admins_only'

export interface SlotRow { provider: 'plaid' | 'snaptrade'; used: number; limit: number | null; remaining: number | null; enabled: boolean }

export interface Overview {
  ready: boolean
  missing: { flag: boolean; plaid_keys: boolean; encryption_key: boolean }
  plaid_env: 'sandbox' | 'production'
  snaptrade_enabled: boolean
  transactions_enabled: boolean
  slots: SlotRow[]
  user_default_limit: number
  users_with_connection: number
  connections_total: number
  connections_by_status: Record<string, number>
  in_progress: number
  pending_removals: number
  last_sync_at: string | null
  access: { mode: AccessMode | null; source: 'default' | 'setting'; default_rule: DefaultRule | null; env_listed_count: number; grants_count: number }
}

export interface ConnectionRow {
  id: string
  user: UserRef
  institution_name: string | null
  broker_slug: string | null
  provider: 'plaid' | 'snaptrade'
  status: string
  created_at: string | null
  last_synced_at: string | null
  last_error_code: string | null
  accounts: number
  holdings: number
  /** null for SnapTrade rows: the lifetime budget is Plaid's. */
  user_budget_used: number | null
  user_limit: number | null
}

export interface ConnectionsPage { items: ConnectionRow[]; total: number; page: number; page_size: number }

export interface ConnectionDetail extends Omit<ConnectionRow, 'user_budget_used' | 'user_limit'> {
  provider_item_id: string
  institution_id: string
  history_ready: boolean
}

export interface GrantRow {
  user: UserRef
  granted_by: UserRef | null
  granted_at: string | null
  note: string | null
  limit_override: number | null
  used: number
  limit: number
}

export interface EnvListedRow { user: UserRef; used: number; limit: number; also_granted: boolean }

export interface AccessState {
  mode: AccessMode | null
  source: 'default' | 'setting'
  default_rule: DefaultRule | null
  env_listed_count?: number
  plaid_env: string
  slots_remaining: number
  user_default_limit: number
  grants: GrantRow[]
  env_listed: EnvListedRow[]
}

export interface RemovalRow {
  id: string; provider: string; provider_item_id: string; attempts: number
  last_error_code: string | null; gave_up: boolean; created_at: string | null
}

export interface ActivityRow {
  id: number; created_at: string | null; event_type: string; user: UserRef | null; actor: UserRef | null
  connection_id: string | null; provider: string | null; institution_name: string | null; detail: string | null
}

export const STATUS_LABEL: Record<string, string> = {
  active: 'Connected',
  login_required: 'Sign-in needed',
  pending_disconnect: 'Expiring soon',
  error: 'Sync problem',
  revoked: 'Revoked',
}

export const EVENT_LABEL: Record<string, string> = {
  connected: 'Connected',
  disconnected: 'Disconnected',
  status_changed: 'Status changed',
  admin_sync: 'Admin sync',
  admin_mode_changed: 'Access mode changed',
  admin_grant_added: 'Allowlist user added',
  admin_grant_updated: 'Allowlist user updated',
  admin_grant_revoked: 'Allowlist user removed',
  admin_removal_retry: 'Removal retried',
}

export const DISCONNECT_COPY =
  'Disconnecting deletes the holdings and activity stored for this account and asks the provider to remove the connection. ' +
  'It does not close the user’s brokerage account.'
export const SLOT_COPY = 'This never frees a connection slot or lowers the user’s lifetime count: both are permanent.'

export function userLabel(u: UserRef | null | undefined): string {
  if (!u) return '—'
  return u.username || u.email_masked || `User ${u.id}`
}

/** Names the first missing requirement, in the order an operator fixes them. */
export function missingRequirements(m: Overview['missing']): string[] {
  const out: string[] = []
  if (m.flag) out.push('The LINKED_ENABLED switch is off')
  if (m.plaid_keys) out.push('The Plaid client id or secret is not set')
  if (m.encryption_key) out.push('The encryption key (LINKED_TOKEN_KEYS) is missing or invalid')
  return out
}

export function slotsRemainingText(n: number): string {
  return `${n} ${n === 1 ? 'slot' : 'slots'}`
}

export async function putMode(mode: AccessMode, reason: string, confirmSlotsRemaining?: number) {
  return adminSend('PUT', '/linked/access/mode', {
    mode, reason, ...(confirmSlotsRemaining !== undefined ? { confirm_slots_remaining: confirmSlotsRemaining } : {}),
  })
}

/** What applies while no mode has been set. Not one of the three explicit modes. */
export function defaultRuleText(rule: DefaultRule | null | undefined, listed: number): string {
  return rule === 'env_list'
    ? `Not set. Using the deployment list: only the ${listed} listed ${listed === 1 ? 'user' : 'users'} can connect, and admins who are not listed cannot.`
    : 'Not set. Admins only.'
}

export function lifetimeText(used: number | null, limit: number | null): string {
  return used === null || limit === null ? 'n/a' : `${used} of ${limit}`
}
