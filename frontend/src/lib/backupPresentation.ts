import type { IngestRadioStatus, IngestRun, IngestStatus } from './api'
import { recoveryVerified } from './operationalStatus'

// The puller sets this exact warning when an otherwise successful transfer needs recovery.
// A combined message can include a real transfer failure and must remain visible.
export function onlyRecoveryWarning(error: string | null | undefined): boolean {
  return !error || error === 'radio restoration remains pending and will be retried'
}

export function savedBeforeRecovery(run?: IngestRun): boolean {
  const accounting = run?.accounting
  return run?.state === 'partial' && !!run.finishedAt && onlyRecoveryWarning(run.error) &&
    accounting?.stopReason === 'radio_recovery' && accounting.radioRecoveryPending === true &&
    accounting.footageSavedFiles > 0 && accounting.footageRemainingFiles === 0 &&
    !accounting.footageRemainingBytes && !accounting.obdFailed
}

/** The radio endpoint returns a single transition without a run ID. Only match the latest run. */
export function verifiedAfterTransfer(run: IngestRun | undefined, transition: IngestRadioStatus['transition'] | undefined): boolean {
  if (!run?.accounting?.radioRecoveryPending || !run.startedAt || !run.finishedAt ||
      !transition?.completedAt || !transition.obdLogger || !recoveryVerified(transition)) return false
  const created = Date.parse(transition.createdAt)
  const finished = Date.parse(run.finishedAt)
  return Date.parse(run.startedAt) <= created && created <= finished && finished < Date.parse(transition.completedAt)
}

export function unverifiedRadioRestores(transition: IngestRadioStatus['transition'] | undefined): ('bluetooth' | 'hotspot')[] {
  if (!transition) return []
  const { bluetooth, hotspot } = transition
  const pending: ('bluetooth' | 'hotspot')[] = []
  if ((bluetooth.disableAttempted || bluetooth.restoreAttempted) && !bluetooth.restoreVerified) pending.push('bluetooth')
  // Restoring Bluetooth can re-enable an originally off hotspot on this unit.
  // The coordinator verifies that baseline even if it never disabled the hotspot.
  if ((bluetooth.disableAttempted || hotspot.disableAttempted || hotspot.restoreAttempted) && !hotspot.restoreVerified) pending.push('hotspot')
  return pending
}

export function backupRecoveryNotice(transition: IngestRadioStatus['transition'] | undefined): { label: string; detail: string } | null {
  if (!transition || !(transition.recoveryRequired ||
      (transition.active && ['restoring_radios', 'resuming_obd'].includes(transition.phase)))) return null
  const radios = [transition.bluetooth, transition.hotspot]
  if (unverifiedRadioRestores(transition).length) return null
  const radioEvidence = radios.some((radio) => radio.disableAttempted || radio.restoreAttempted)
    ? 'Radio restoration is confirmed.'
    : 'The radios did not need restoring.'
  const logger = transition.obdLogger
  const loggerPending = (logger?.quiesceAttempted || logger?.quiesceVerified) && !logger?.resumeVerified
  return {
    label: 'Finishing backup recovery',
    detail: `${radioEvidence} ${loggerPending
      ? 'The app is confirming recovery and that the logger has resumed.'
      : 'The app is completing the remaining recovery checks.'}`,
  }
}

export function radioQuietingNotice(status: IngestStatus | undefined, transition: IngestRadioStatus['transition'] | undefined): string | null {
  if (!status?.unitOnline || !['idle', 'running'].includes(status.state) || !status.radioQuietingHold ||
      transition?.recoveryRequired || transition?.active) return null
  return status.radioQuietingHoldReason || 'Waiting for fresh sleep timing and verified radio shutdown before copying footage.'
}

export function backupHold(status: IngestStatus | undefined): { label: string; reason: string } | null {
  if (!status?.unitOnline || status.state === 'disabled') return null
  if (status.state !== 'running' && status.ignitionHold) {
    return {
      label: status.ignitionState === 'on' ? 'Waiting for ignition off' : 'Waiting for ignition status',
      reason: status.ignitionHoldReason || 'Backup waits until the dashcam confirms the ignition is off.',
    }
  }
  if (status.state !== 'running' && status.wifiBandHold) {
    return { label: 'Waiting for 5 GHz WiFi', reason: status.wifiBandHoldReason || 'Backup is waiting for a 5 GHz connection.' }
  }
  if (status.state !== 'running' && status.spaceHold) {
    return { label: 'Server disk is nearly full', reason: status.spaceHoldReason || 'Recordings stay on the card until the footage disk has room above its reserve.' }
  }
  const radioReason = radioQuietingNotice(status, null)
  if (radioReason) return { label: 'Waiting for radio shutdown', reason: radioReason }
  if (status.state === 'running') return null
  if (status.arrivalHold) {
    return { label: 'Waiting after startup', reason: status.arrivalHoldReason || 'Automatic backup waits until the dashcam has been running long enough.' }
  }
  return null
}

export function backupIdleLabel(status: IngestStatus): string {
  if (status.activeSkipped > 0) return 'Waiting for clips to close'
  if (status.obdInventoryClear === false) return 'OBD backup pending'
  if (status.backlogKnown && status.backlogFiles > 0) return 'Footage remaining'
  if (status.backlogKnown && status.backlogFiles === 0) return 'Up to date'
  return status.state === 'ok' ? 'Backup completed' : 'Waiting for backup'
}

export function loggerRecoveryEvidence(transition: IngestRadioStatus['transition']): string {
  const logger = transition?.obdLogger
  if (!logger) return 'Logger recovery evidence is unavailable.'
  if (logger.resumeVerified) return 'The logger was verified resumed after this radio transition.'
  if (logger.quiesceAttempted || logger.quiesceVerified || logger.resumeAttempted) {
    return 'Logger resumption is not confirmed yet.'
  }
  return 'This radio transition did not report pausing the logger.'
}
