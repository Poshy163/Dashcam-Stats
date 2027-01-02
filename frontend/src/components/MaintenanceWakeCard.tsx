import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type ReactNode } from 'react'

import { api } from '@/lib/api'
import type { MaintenanceWakeStatus } from '@/lib/api'
import { formatDuration } from '@/lib/format'

export function MaintenanceWakeEvidence({ data, error = false, checkedAtMs = Date.now(), nowMs = Date.now() }: {
  data?: MaintenanceWakeStatus
  error?: boolean
  checkedAtMs?: number
  nowMs?: number
}) {
  const age = (nowMs - checkedAtMs) / 1_000
  const remaining = Math.max(0, (data?.remainingS ?? 0) - Math.max(0, age))
  const active = !error && age >= 0 && data?.state === 'active' && data.active && data.verified && remaining > 0 && (data.evidenceValidForS ?? 0) > age
  return (
    <div role="status" className="mt-2 text-sm">
      <p className={active ? 'font-medium text-state-ok' : 'text-content-muted'}>
        {error ? 'Wake-hold status is unavailable.'
          : active ? `Verified wake hold · ${formatDuration(remaining)} remaining`
            : data?.state === 'restoring' ? 'Ending wake hold and restoring radios…'
              : data?.active ? 'Wake hold is not currently verified. Backup safety checks still apply.'
                : 'Normal backup sleep-window checks apply.'}
      </p>
      {data?.reason && <p className="mt-1 text-content-muted">{data.reason}</p>}
      {(data?.countdownCancelled || data?.requiresIgnitionCycle) && (
        <p className="mt-1 text-state-warn">
          {data.countdownCancelled ? 'The native sleep countdown was cancelled.' : 'Sleep countdown status is uncertain.'}
          {' '}Parked recording can keep heating the chip after the hold ends. Once backup and radio recovery finish, confirm sleep.
          {' '}A fresh accessory-power ON → OFF cycle is needed to start a new normal sleep countdown.
        </p>
      )}
    </div>
  )
}

export function MaintenanceWakeCard({ temperatureNotice }: { temperatureNotice?: ReactNode } = {}) {
  const [minutes, setMinutes] = useState(15)
  const client = useQueryClient()
  const state = useQuery({
    queryKey: ['maintenance-wake'], queryFn: api.ingest.maintenanceStatus,
    refetchInterval: 5_000, retry: 1,
  })
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (!state.data?.active) return
    const timer = window.setInterval(() => setNow(Date.now()), 1_000)
    return () => window.clearInterval(timer)
  }, [state.data?.active])
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ['maintenance-wake'] })
    void client.invalidateQueries({ queryKey: ['ingest-status'] })
    void client.invalidateQueries({ queryKey: ['ingest-radio-status'] })
  }
  const start = useMutation({ mutationFn: () => api.ingest.startMaintenance(minutes * 60), onSuccess: refresh })
  const stop = useMutation({ mutationFn: api.ingest.stopMaintenance, onSuccess: refresh })
  const busy = start.isPending || stop.isPending
  const restoring = state.data?.state === 'restoring'
  const retrying = state.data?.countdownCancelled === true && !state.data.active && !restoring
  return (
    <section className="card mb-3" aria-label="Maintenance wake hold">
      <details open={restoring || state.data?.active || retrying || start.isError || stop.isError}>
        <summary className="cursor-pointer px-4 py-3 font-semibold">Keep the dashcam awake</summary>
        <div className="border-t border-border px-4 pb-3 pt-2">
          {temperatureNotice}
          <p className="mt-1 text-sm text-content-muted">For maintenance while parked. The server checks that the dashcam is parked and awake, then cancels a visible native countdown or starts a fresh bounded hold after a previously verified cancellation.</p>
          <p className="mt-1 text-sm text-content-muted">A retry requires fresh device checks, and the dashcam must not have restarted since the verified cancellation. An unverified cancellation cannot be retried.</p>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <label className="text-sm" htmlFor="maintenance-duration">Duration</label>
            <select id="maintenance-duration" className="input w-auto" value={minutes} onChange={(event) => setMinutes(Number(event.target.value))} disabled={busy || state.data?.active || restoring}>
              <option value={5}>5 minutes</option><option value={15}>15 minutes</option><option value={30}>30 minutes</option>
            </select>
            <button type="button" className="btn" onClick={() => start.mutate()} disabled={busy || state.isPending || state.isError || state.data?.active || restoring}>
              {start.isPending ? 'Verifying parked state…' : retrying ? 'Retry verified wake hold' : 'Start verified wake hold'}
            </button>
            {(state.data?.active || restoring) && <button type="button" className="btn" onClick={() => stop.mutate()} disabled={busy}>{stop.isPending ? 'Restoring radios…' : restoring ? 'Retry radio restoration' : 'End wake hold'}</button>}
          </div>
          {(start.isError || stop.isError) && <p className="mt-2 text-sm text-state-error" role="alert">{(start.error ?? stop.error)?.message ?? 'The wake hold could not be changed.'}</p>}
          <p className="mt-2 text-xs text-content-muted">Ending a hold restores radio safety first. It cannot restart a cancelled countdown. The parked camera can keep recording and heating up until it sleeps.</p>
        </div>
      </details>
      {(state.isError || state.data?.active || restoring || state.data?.countdownCancelled || state.data?.requiresIgnitionCycle || state.data?.reason) && (
        <div className="px-4 pb-3">
          <MaintenanceWakeEvidence data={state.data} error={state.isError} checkedAtMs={state.dataUpdatedAt} nowMs={Math.max(now, Date.now())} />
        </div>
      )}
    </section>
  )
}
