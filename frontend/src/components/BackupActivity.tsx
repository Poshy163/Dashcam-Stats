import { memo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ObdAppEventTimeline } from '@/components/ObdAppEventTimeline'
import Spinner from '@/components/Spinner'
import { ErrorState } from '@/components/ui'
import { api } from '@/lib/api'
import type { OBDStatus } from '@/lib/api'
import { formatDuration, formatRelative } from '@/lib/format'
import { mergeActivity, nextActivityPage, type ActivityPage } from '@/lib/backupActivity'

const key = ['obd-app-events', 'backup'] as const
const EventTimeline = memo(ObdAppEventTimeline)

/** Only the first page follows the live stream. Older rows are user-requested snapshots. */
export const BackupActivity = memo(function BackupActivity({ eventStream }: {
  eventStream?: OBDStatus['eventStream']
}) {
  const [open, setOpen] = useState(false)
  const client = useQueryClient()
  const events = useQuery({
    queryKey: key,
    enabled: open,
    refetchInterval: open ? 10_000 : false,
    queryFn: async () => {
      const latest = await api.obd.events({ page: 1, pageSize: 40 })
      return mergeActivity(client.getQueryData<ActivityPage>(key), latest)
    },
  })
  const earlier = useMutation({
    mutationFn: (page: number) => api.obd.events({ page, pageSize: 40 }),
    onSuccess: async (page) => {
      const previous = client.getQueryData<ActivityPage>(key)
      if (!previous) return
      const merged = mergeActivity(previous, page)
      client.setQueryData(key, merged)
      // A sync between clicks can shift the offset into rows already on screen.
      // Reconcile with page one now, without walking any of the loaded pages.
      if (previous.total !== page.total || merged.items.length <= previous.items.length) {
        await client.invalidateQueries({ queryKey: key })
      }
    },
  })
  const next = events.data && nextActivityPage(events.data)
  const eventSequenceGap = eventStream?.sequenceGap ?? 0
  const eventStatus = eventStream?.syncActive
    ? eventStream.syncPhase === 'cleanup_pending' ? 'cleanup pending' : 'sync in progress'
    : eventStream?.lastReceivedAt
      ? `synced ${formatRelative(eventStream.lastReceivedAt)}`
      : events.data?.items.length ? 'waiting for the next device sync'
        : eventStream?.available ? 'stream is empty' : 'waiting for a compatible app'
  return (
    <details className="card mb-3" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary className="cursor-pointer px-4 py-3 font-semibold">
        Head-unit activity
        <span className="ml-2 text-xs font-normal text-content-muted">{eventStatus}</span>
        {(eventStream?.lastError || eventSequenceGap > 0) && (
          <span className="ml-2 text-xs text-state-warn">Check activity sync</span>
        )}
      </summary>
      <div className="border-t border-border p-4">
        <p className="mb-3 text-sm text-content-muted">
          Boot, connection, drive and backup events copied from the dashcam on home Wi-Fi.
        </p>
        {eventStream?.syncActive && (
          <div className="mb-3 rounded-lg bg-state-warn/10 px-3 py-2 text-sm text-state-warn" role="status">
            {eventStream.syncPhase === 'cleanup_pending'
              ? 'Activity sync is waiting for cleanup. Later syncs wait for this attempt to finish.'
              : eventStream.syncPhase === 'storing'
                ? 'Saving the activity snapshot.'
                : 'Reading the activity snapshot.'}
            {eventStream.syncAgeS != null && Number.isFinite(eventStream.syncAgeS) && ` Running for ${formatDuration(eventStream.syncAgeS)}.`}
            {' '}Footage and stored OBD bundles remain independent.
          </div>
        )}
        {eventStream?.lastError && (
          <div className="mb-3 rounded-lg bg-state-warn/10 px-3 py-2 text-sm text-state-warn">
            The last completed activity sync was unsuccessful. Another sync can start
            {eventStream.syncActive ? ' after the current attempt finishes.' : ' when the head unit is reachable.'}
          </div>
        )}
        {eventSequenceGap > 0 && (
          <div className="mb-3 rounded-lg bg-state-warn/10 px-3 py-2 text-sm text-state-warn">
            {eventSequenceGap.toLocaleString()} older app event(s) were no longer in the
            device ring before the server could mirror them.
          </div>
        )}
        {open && (
          <>
            {events.isPending && <Spinner label="Loading head-unit activity" className="py-8" />}
            {events.isError && (
              <ErrorState title="Could not refresh activity" error={events.error} retry={() => void events.refetch()} />
            )}
            {events.data && (
              <>
                {events.data.restarted && (
                  <p className="mb-3 text-sm text-content-muted" role="status">
                    The latest events no longer overlap this view. Showing the newest page again.
                  </p>
                )}
                <EventTimeline events={events.data.items} />
                {earlier.isError && (
                  <p role="alert" className="mt-3 text-sm text-state-warn">Could not load earlier activity. Try again below.</p>
                )}
                {events.data.total > 0 && (
                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4 text-xs text-content-muted">
                    <span>Showing {events.data.items.length.toLocaleString()} of {events.data.total.toLocaleString()} retained events</span>
                    {next != null && (
                      <button
                        type="button"
                        className="btn"
                        disabled={earlier.isPending || events.isError}
                        onClick={() => earlier.mutate(next)}
                      >
                        {earlier.isPending ? 'Loading…' : 'Load earlier activity'}
                      </button>
                    )}
                  </div>
                )}
              </>
            )}
          </>
        )}
      </div>
    </details>
  )
})
