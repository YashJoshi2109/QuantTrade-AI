import { describe, expect, it } from 'vitest'
import { MAX_GROUP_SIZE, NAV_GROUPS, groupNavItems } from './navGroups'

describe('navGroups', () => {
  it('keeps every group within the Miller chunk size', () => {
    for (const g of NAV_GROUPS) expect(g.ids.length).toBeLessThanOrEqual(MAX_GROUP_SIZE)
  })

  it('never lists an id twice', () => {
    const all = NAV_GROUPS.flatMap((g) => g.ids)
    expect(new Set(all).size).toBe(all.length)
  })

  it('groups items in group order and drops empty groups', () => {
    const items = [{ id: 'settings' }, { id: 'markets' }, { id: 'dashboard' }]
    const out = groupNavItems(items)
    expect(out.map((g) => g.id)).toEqual(['daily', 'account'])
    expect(out[0].items.map((i) => i.id)).toEqual(['dashboard', 'markets'])
  })

  it('appends unknown ids to the last group so nothing disappears', () => {
    const out = groupNavItems([{ id: 'dashboard' }, { id: 'brand-new' }])
    expect(out.at(-1)?.items.map((i) => i.id)).toEqual(['brand-new'])
  })
})
