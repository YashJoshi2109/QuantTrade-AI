import { moversCoverageNote, type MoversCoverage } from '@/lib/moversCoverage'

/** Small "Updating, N of M stocks" note for movers lists; renders nothing when complete. */
export function MoversCoverageNote({ movers, className = '' }: { movers: MoversCoverage | null | undefined; className?: string }) {
  const note = moversCoverageNote(movers)
  if (!note) return null
  return (
    <span role="status" className={`text-[10px] text-fg-muted font-normal whitespace-nowrap ${className}`}>
      {note}
    </span>
  )
}
