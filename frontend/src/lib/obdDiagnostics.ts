import type { OBDDriveSeries } from './api'

type FaultEvidence = Pick<OBDDriveSeries, 'drive' | 'samples' | 'diagnostics' | 'diagnosticTotal' | 'diagnosticPage' | 'sampling'>

function validCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 127
}

export function sampleFaultEvidence(samples: FaultEvidence['samples']) {
  let lampOn: boolean | null = null
  let storedCount: number | null = null
  for (const sample of samples) {
    if (typeof sample.milOn === 'boolean') lampOn = lampOn === true || sample.milOn
    if (validCount(sample.dtcCount)) storedCount = Math.max(storedCount ?? 0, sample.dtcCount)
  }
  return { lampOn, storedCount }
}

/** Positive observations survive a later lamp-off reply. Missing evidence stays unknown. */
export function obdDiagnosticState(data: FaultEvidence, filtered = false, samples = sampleFaultEvidence(data.samples)) {
  let { lampOn, storedCount } = samples
  let scanComplete = false
  for (const event of data.diagnostics) {
    if (event.kind === 'mil_state' && typeof event.payload.on === 'boolean') lampOn = lampOn === true || event.payload.on
    if (event.kind === 'readiness' && validCount(event.payload.confirmedDtcCount)) {
      storedCount = Math.max(storedCount ?? 0, event.payload.confirmedDtcCount)
    }
    if (event.kind === 'dtc_scan_complete') {
      const modes = event.payload.modes
      scanComplete ||= Array.isArray(modes) && [3, 7, 10].every(mode => modes.includes(mode))
    }
  }
  const warning = lampOn === true || (storedCount !== null && storedCount > 0)
  const codes = [...new Set(data.drive.dtcsObserved)]
  const partialEvidence = filtered || data.sampling?.downsampled === true ||
    (data.diagnosticPage ?? 1) > 1 || (data.diagnosticTotal ?? data.diagnostics.length) > data.diagnostics.length
  const codeStatus = codes.length ? 'Codes recorded' : scanComplete ? 'No codes returned' :
    partialEvidence ? 'No codes recorded in summary' : 'Codes not retrieved'
  return { lampOn, storedCount, warning, codes, scanComplete, partialEvidence, codeStatus }
}
