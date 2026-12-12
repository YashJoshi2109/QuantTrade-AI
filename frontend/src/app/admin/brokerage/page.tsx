'use client'

import { useState } from 'react'
import { PageHeader } from '@/components/admin/AdminUI'
import AccessCard from '@/components/admin/brokerage/AccessCard'
import ActivityCard from '@/components/admin/brokerage/ActivityCard'
import BrokerageOverview from '@/components/admin/brokerage/BrokerageOverview'
import ConnectionsCard from '@/components/admin/brokerage/ConnectionsCard'
import RemovalsCard from '@/components/admin/brokerage/RemovalsCard'

export default function BrokeragePage() {
  // One polite live region for the result of every action on the page.
  const [message, setMessage] = useState('')
  return (
    <div className="mx-auto max-w-[1500px] space-y-4">
      <PageHeader title="Brokerage" page="brokerage" noRange noExport
        subtitle="Linked brokerage accounts: who can connect, what is connected and what needs cleaning up. Metadata only. Holdings, balances, account names and credentials are never shown." />
      <p role="status" aria-live="polite" className={message ? 'rounded-xl bg-blue-50 px-4 py-2 text-xs text-blue-900 dark:bg-blue-500/10 dark:text-blue-100' : 'sr-only'}>{message}</p>
      <BrokerageOverview />
      <AccessCard announce={setMessage} />
      <ConnectionsCard announce={setMessage} />
      <RemovalsCard announce={setMessage} />
      <ActivityCard />
    </div>
  )
}
