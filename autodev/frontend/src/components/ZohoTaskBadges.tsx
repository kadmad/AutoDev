import { fmtDateTime } from '../utils/time'

/** Priority colours for Zoho's levels (None / Low / Medium / High, plus common custom names). */
function priorityCls(priority: string): string {
  const p = priority.toLowerCase()
  if (p.includes('highest') || p.includes('urgent') || p.includes('critical')) return 'border-red-300 bg-red-100 text-red-800'
  if (p.includes('high')) return 'border-red-200 bg-red-50 text-red-700'
  if (p.includes('medium') || p.includes('normal')) return 'border-amber-200 bg-amber-50 text-amber-700'
  return 'border-gray-200 bg-gray-50 text-gray-600' // low / lowest
}

/** The task's priority and status as they are in Zoho (kept in sync by the webhook). */
export default function ZohoTaskBadges({
  priority,
  status,
  syncedAt,
  size = 'sm',
}: {
  priority?: string | null
  status?: string | null
  syncedAt?: string | null
  size?: 'xs' | 'sm'
}) {
  const showPriority = !!priority && priority.toLowerCase() !== 'none'
  if (!showPriority && !status) return null
  const pad = size === 'xs' ? 'px-1.5 py-0 text-[11px]' : 'px-2 py-0.5 text-xs'
  const synced = syncedAt ? `Synced from Zoho ${fmtDateTime(syncedAt)}` : 'From Zoho'
  return (
    <>
      {showPriority && (
        <span
          className={`inline-flex items-center rounded-full border font-medium ${pad} ${priorityCls(priority!)}`}
          title={`Zoho priority · ${synced}`}
        >
          ⚑ {priority}
        </span>
      )}
      {status && (
        <span
          className={`inline-flex items-center gap-1 rounded-full border border-sky-200 bg-sky-50 font-medium text-sky-800 ${pad}`}
          title={`Status in Zoho · ${synced}`}
        >
          <span className="font-semibold text-sky-500">Z</span> {status}
        </span>
      )}
    </>
  )
}
