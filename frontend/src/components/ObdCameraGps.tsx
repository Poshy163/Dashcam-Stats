import { useQuery } from '@tanstack/react-query'

import { ErrorState } from '@/components/ui'
import { api, type OBDCameraGps as Check } from '@/lib/api'
import { cn } from '@/lib/cn'

const verdicts: Record<Check['status'], string> = {
  ok: 'The camera’s GPS stamp moved with the car.',
  frozen:
    'The camera’s GPS stamp looks frozen: the engine logged the car moving, but the stamp almost never showed a speed. This drive’s map, distance and speeds are unreliable, and it may be listed as a parked session.',
  pending: 'Some of this drive’s clips are still being read, so the stamp has not been checked yet.',
  no_footage: 'No camera GPS readings cover this drive.',
  not_moving: 'Too little driving was logged to check the camera’s GPS stamp.',
  unknown: 'This drive has no time window to check the camera’s GPS stamp against.',
}

const percent = (share: number) => `${(100 * share).toFixed(0)}%`

export function ObdCameraGps({ driveId }: { driveId: string }) {
  const query = useQuery({
    queryKey: ['obd-camera-gps', driveId],
    queryFn: () => api.obd.cameraGps(driveId),
  })
  if (query.isError) return <ErrorState title="Couldn’t check the camera’s GPS" error={query.error} retry={() => query.refetch()} />
  const check = query.data
  const frozen = check?.status === 'frozen'
  return (
    <section className={cn('card p-4', frozen && 'border-state-warn/40 bg-state-warn/10')} aria-label="Camera GPS check">
      <h2 className="section-title">Camera GPS check</h2>
      {check ? (
        <>
          <p className={cn('mt-1 text-sm', frozen ? 'text-state-warn' : 'text-content-muted')}>{verdicts[check.status]}</p>
          {check.overlayReadings > 0 && check.status !== 'not_moving' && (
            <dl className="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-xs tabular text-content-muted">
              <div><dt>Engine: moving</dt><dd>{percent(check.obdMovingShare)} of the drive</dd></div>
              <div><dt>Stamp: showing a speed</dt><dd>{percent(check.overlayMovingShare)} of {check.overlayReadings.toLocaleString()} readings</dd></div>
              <div><dt>Stamp top speed (95th percentile)</dt><dd>{check.overlayTopSpeedKmh != null ? `${check.overlayTopSpeedKmh.toFixed(0)} km/h` : '—'}</dd></div>
              <div><dt>Distinct positions</dt><dd>{check.overlayPositions.toLocaleString()}</dd></div>
            </dl>
          )}
        </>
      ) : <p className="mt-1 text-sm text-content-muted">Checking…</p>}
    </section>
  )
}
