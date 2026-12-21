import type { IngestRadioTransitionStatus, IngestStatus } from './api'

type LastAttempt = Pick<IngestStatus, 'state' | 'lastError' | 'lastStopReason' | 'lastRadioRecoveryPending' | 'radioQuietingHold'>

/** The run ledger records recovery at finish. Only a closed, verified transition clears that warning. */
export function recoveryVerified(transition?: IngestRadioTransitionStatus | null): boolean {
  if (!transition || transition.active || transition.recoveryRequired) return false
  const logger = transition.obdLogger
  return transition.bluetooth.restoreVerified && transition.hotspot.restoreVerified &&
    (!(logger?.quiesceAttempted || logger?.quiesceVerified) || logger.resumeVerified)
}

export function lastAttemptProblem(status: LastAttempt, restored = false): boolean {
  if (status.state === 'unauthorized') return true
  if (status.lastRadioRecoveryPending && !restored) return true
  // A safety failure or a failed write has its own reason even if the deadline also fired.
  if (status.lastStopReason === 'sleep_deadline' || status.lastStopReason === 'ignition_on') return false
  if (status.lastStopReason === 'radio_recovery' && restored) return false
  if (status.state === 'idle' && status.radioQuietingHold) return false
  return !!status.lastError || status.state === 'error'
}

/** An absent car is normal. Alert on recorded failures and an outstanding, stale backlog. */
export function backupAttention(status: LastAttempt & Pick<IngestStatus, 'backlogKnown' | 'backlogFiles' | 'lastSuccessTs' | 'spaceHold'> | undefined, now = Date.now(), restored = false): string[] {
  if (!status || status.state === 'disabled' || status.state === 'running') return []
  const warnings: string[] = []
  if (status.lastRadioRecoveryPending && !restored) warnings.push('Radio recovery needs confirmation. View Backup for details.')
  else if (status.lastStopReason === 'unit_reboot') warnings.push('Backup stopped after a head unit restart was detected. Check the remaining footage.')
  else if (lastAttemptProblem(status, restored)) warnings.push('The last backup attempt reported an error. View Backup for details.')
  if (status.spaceHold) warnings.push('The footage disk is below its free-space reserve; recordings are being held on the camera.')
  if (status.backlogKnown && status.backlogFiles > 0) {
    const last = status.lastSuccessTs ? Date.parse(status.lastSuccessTs) : NaN
    if (!Number.isFinite(last)) warnings.push(`${status.backlogFiles} files are waiting; no successful backup time is recorded.`)
    else if (now - last > 86_400_000) warnings.push(`${status.backlogFiles} files are waiting and the last successful backup was over 24 hours ago.`)
  }
  return warnings
}

export function capacityExceeded(used: number, limit: number): boolean {
  return Number.isFinite(used) && Number.isFinite(limit) && limit > 0 && used > limit
}
