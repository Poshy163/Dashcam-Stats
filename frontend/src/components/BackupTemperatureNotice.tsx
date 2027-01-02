import { useEffect, useState } from 'react'

import type { TemperatureAdvisory } from '@/lib/api'
import { QUIET_ANALYSIS_HARD_STOP_C, QUIET_ANALYSIS_START_C } from '@/lib/dashcamTemperature'
import { formatDateTime } from '@/lib/format'

export function BackupTemperatureNotice({ data, error = false, maintenance = false }: {
  data?: TemperatureAdvisory
  error?: boolean
  maintenance?: boolean
}) {
  // Expire the reading even when a background refresh stalls or returns the same row.
  const expires = Date.parse(data?.expiresAt ?? '')
  const [, refresh] = useState(0)
  useEffect(() => {
    const remaining = expires - Date.now()
    if (!(remaining > 0 && remaining <= 90_000)) return
    const timer = setTimeout(() => refresh(n => n + 1), remaining + 1)
    return () => clearTimeout(timer)
  }, [expires])
  const now = Date.now()
  const at = Date.parse(data?.observedAt ?? '')
  const fresh = !error && data?.state === 'fresh' && at <= now && now < expires && expires - at <= 90_000
  const value = fresh && data.socC != null && Number.isFinite(data.socC) ? data.socC : null
  const elevated = value != null && value >= QUIET_ANALYSIS_START_C
  const hot = value != null && value >= QUIET_ANALYSIS_HARD_STOP_C
  const sustained = hot && data?.sustainedHot === true
  const stale = data?.state === 'stale' || (data?.state === 'fresh' && expires <= now)
  const unavailable = error ? 'refresh failed'
    : !data ? 'checking…'
    : stale ? 'last reading is stale'
    : data.state === 'missing' ? 'no companion reading'
    : 'no valid sensor reading'
  return (
    <div role="status" className={`mb-3 rounded px-3 py-2 text-sm ${elevated
      ? 'bg-state-warn/10 text-state-warn' : 'bg-surface-sunken text-content-muted'}`}>
      <span className="font-medium">Camera chip temperature · {value == null ? unavailable
        : `${value.toFixed(1)} °C${sustained ? ' · Sustained heat' : hot ? ' · Hot' : elevated ? ' · Elevated' : ''}`}</span>
      {data?.observedAt && Number.isFinite(at) && !error &&
        <span className="text-xs"> · Sampled {formatDateTime(data.observedAt)}</span>}
      {elevated && <p className="mt-1">
        {sustained && 'Consecutive readings were at least 100 °C for a minute or more. '}
        {hot && 'Performance may be throttled. '}
        {maintenance
          ? 'Avoid extending parked recording. Keep any necessary maintenance brief.'
          : 'Let the current backup and radio recovery finish. Defer extra work and confirm the parked camera goes to sleep.'}
      </p>}
    </div>
  )
}
