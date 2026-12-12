/**
 * Navigation groups shared by the desktop sidebar and the mobile More sheet.
 *
 * Miller's law: a flat list of ~19 destinations is hard to scan, so the menu is
 * chunked into small named groups (at most MAX_GROUP_SIZE each). Hick's law:
 * people pick a group first, then an item, which is two small choices instead
 * of one large one. Frequency of use: groups and items are ordered by how often
 * people open them (daily tools first, account and support last).
 *
 * Desktop and mobile read the same ids, so both shells always agree on
 * grouping and order.
 */

export type NavGroupId = 'daily' | 'money' | 'research' | 'build' | 'account'

export interface NavGroup {
  id: NavGroupId
  label: string
  /** Item ids in display order. */
  ids: readonly string[]
}

export const MAX_GROUP_SIZE = 5

export const NAV_GROUPS: readonly NavGroup[] = [
  { id: 'daily', label: 'Daily', ids: ['dashboard', 'copilot', 'markets'] },
  { id: 'money', label: 'Your money', ids: ['watchlist', 'portfolio', 'alerts', 'notifications'] },
  { id: 'research', label: 'Research', ids: ['research', 'screener', 'earnings', 'dividends', 'outlook'] },
  { id: 'build', label: 'Learn and build', ids: ['backtest', 'ideas', 'community', 'game', 'mlops'] },
  { id: 'account', label: 'Account', ids: ['pricing', 'settings', 'admin'] },
]

export interface GroupedItems<T> {
  id: NavGroupId
  label: string
  items: T[]
}

/**
 * Split `items` into NAV_GROUPS order. Items whose id is in no group are
 * appended to the last group, so a new route never disappears from the menu.
 * Empty groups are dropped (e.g. Account without admin still has items).
 */
export function groupNavItems<T extends { id: string }>(items: readonly T[]): GroupedItems<T>[] {
  const byId = new Map(items.map((it) => [it.id, it]))
  const used = new Set<string>()
  const groups: GroupedItems<T>[] = NAV_GROUPS.map((g) => {
    const picked: T[] = []
    for (const id of g.ids) {
      const it = byId.get(id)
      if (it) {
        picked.push(it)
        used.add(id)
      }
    }
    return { id: g.id, label: g.label, items: picked }
  })
  const leftovers = items.filter((it) => !used.has(it.id))
  if (leftovers.length) groups[groups.length - 1].items.push(...leftovers)
  return groups.filter((g) => g.items.length > 0)
}
