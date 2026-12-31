import type { OBDDriveSeries, OBDSeriesSample } from './api'
import { signalObservation } from './obdSignalTiming'
import type { TelemetryPoint } from './types'

/** The recording overlay normally advances once a second. A long gap cannot teach
 * us a slower cadence. Keep the timestamp of the last reading for the gap label. */
export function recordingTelemetry(points: TelemetryPoint[], atS: number) {
  let low = 0
  let high = points.length - 1
  while (low <= high) {
    const mid = (low + high) >> 1
    if (points[mid]!.tOffsetS <= atS) low = mid + 1
    else high = mid - 1
  }
  const last = points[high]
  if (!last) return { point: null, ageS: null }
  const ageS = atS - last.tOffsetS
  return { point: ageS >= 0 && ageS <= 1.5 ? last : null, ageS }
}

/** Resolve each PID independently. A speed reply can already be available when a
 * later RPM reply in the same saved row is still in the future. */
export function playbackSignals(series: OBDDriveSeries | undefined, atMs: number) {
  const plan = series?.drive?.gapAnalysis?.pollPlanVersion ?? 7
  function read(name: string, field: keyof OBDSeriesSample) {
    const metadata = series?.signalMetadata?.find(signal => signal.name === name)
    const cadence = metadata?.expectedCadenceS ?? (plan === 8 ? 3 : 5)
    const pid = metadata?.pid ? Number.parseInt(metadata.pid, 16) : undefined
    let latest: number | null = null
    let value: number | null = null
    for (const row of series?.samples ?? []) {
      const observed = signalObservation(row, name, plan).at
      if (observed == null) {
        // An unscheduled field can be absent on a healthy row. Explicit failure,
        // missing replies and unusable timestamps interrupt the previous reading.
        if (Date.parse(row.t) <= atMs && (row[field] != null || row.ecuDataStatus === 'last_known' ||
          (row.quality?.transport != null && row.quality.transport !== 'ok') ||
          (pid != null && row.quality?.missingPids?.includes(pid)))) value = null
        continue
      }
      if (observed > atMs || (latest != null && observed <= latest)) continue
      latest = observed
      value = row[field] as number
    }
    const ageS = latest == null ? null : (atMs - latest) / 1000
    if (ageS == null || !Number.isFinite(cadence) || cadence <= 0 || ageS > cadence * 1.5) value = null
    return { value, ageS }
  }
  return {
    speed: read('vehicle_speed', 'vehicleSpeedKmh'),
    rpm: read('engine_rpm', 'engineRpm'),
    load: read('engine_load', 'engineLoadPct'),
  }
}
