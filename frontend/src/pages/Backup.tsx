import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'

import { ReceiverHealth } from '@/components/ReceiverHealth'
import { BackupObd } from '@/components/BackupObd'
import { MovementManifestCard } from '@/components/MovementManifestCard'
import { MaintenanceWakeCard } from '@/components/MaintenanceWakeCard'
import { BackupTemperatureNotice } from '@/components/BackupTemperatureNotice'
import { DashcamTemperatureCard } from '@/components/DashcamTemperatureCard'
import Spinner from '@/components/Spinner'
import { EmptyState, ErrorState, PageHeader, Pagination, ProgressBar, StatTile } from '@/components/ui'
import { api } from '@/lib/api'
import { listPage } from '@/lib/listFilters'
import type {
  IngestRadioDeviceState,
  IngestRadioStatus,
  IngestRadioTransitionStatus,
  IngestRun,
  IngestStatus,
} from '@/lib/api'
import { formatBytes, formatDateTime, formatDuration, formatRelative } from '@/lib/format'
import {
  backupHold, backupIdleLabel, backupRecoveryNotice, loggerRecoveryEvidence, onlyRecoveryWarning,
  radioQuietingNotice, savedBeforeRecovery, unverifiedRadioRestores, verifiedAfterTransfer,
} from '@/lib/backupPresentation'
import { lastAttemptProblem } from '@/lib/operationalStatus'
import { sleepStatusRefetchInterval, useSleepCountdown } from '@/lib/useSleepCountdown'

const transferCell = 'tabular block min-w-0 before:text-xs before:font-semibold before:text-content-muted before:block before:content-[attr(data-label)] xl:before:hidden xl:table-cell xl:px-4 xl:py-3'

/** How the state reads to a person, and how alarming it should look. */
const STATES: Record<IngestStatus['state'], { label: string; tone: 'default' | 'ok' | 'warn' | 'error' | 'busy' }> = {
  disabled: { label: 'Off', tone: 'default' },
  idle: { label: 'Waiting for backup', tone: 'default' },
  running: { label: 'Copying', tone: 'busy' },
  ok: { label: 'Up to date', tone: 'ok' },
  partial: { label: 'Partly copied', tone: 'warn' },
  error: { label: 'Failed', tone: 'error' },
  offline: { label: 'Car not here', tone: 'default' },
  unauthorized: { label: 'Not authorised', tone: 'error' },
  cancelled: { label: 'Cancelled', tone: 'warn' },
}

function backupRunLabel(run: IngestRun) {
  switch (run.accounting?.stopReason) {
    case 'sleep_deadline': return 'Stopped for scheduled sleep'
    case 'ignition_on': return 'Stopped for ignition'
    case 'unit_reboot': return 'Head unit restart detected'
    case 'radio_safety': return 'Radio safety stop'
    case 'radio_recovery': return savedBeforeRecovery(run) ? 'Footage saved' : 'Recovery pending at finish'
    case 'failure': return run.state === 'partial' ? 'Partly saved before failure' : 'Failed'
  }
  if (run.state === 'ok' && (run.accounting?.footageRemainingFiles || run.accounting?.activeSkipped || run.accounting?.obdInventoryClear === false)) return 'Batch saved'
  if (run.state === 'ok') return 'Run completed'
  return STATES[run.state as IngestStatus['state']]?.label ?? run.state
}

function fileTotal(files: number | null, bytes: number | null) {
  return files == null ? 'Unknown' : `${files} ${files === 1 ? 'file' : 'files'} · ${formatBytes(bytes)}`
}

/**
 * What a running transfer is doing right now.
 *
 * Worth showing separately from the state because the first few seconds of a window are
 * not idle time and used to look like it: "Copying" appeared the moment the car did, while
 * the app was still listing the card, and a progress bar sitting at zero with no
 * explanation reads as a transfer that is not working.
 */
const PHASES: Record<IngestStatus['phase'], string> = {
  idle: 'Waiting',
  connecting: 'Connecting to the dashcam',
  scanning: 'Reading the memory card',
  analysing: 'Analysing parked clips before copying',
  preparing: 'Working out what to copy',
  transferring: 'Copying',
  verifying: 'Checking what arrived',
}

type RadioTone = 'default' | 'ok' | 'warn' | 'error' | 'busy'

function radioSummary(status: IngestRadioStatus): {
  title: string
  detail: string
  tone: RadioTone
} {
  const transition = status.transition
  const recovery = backupRecoveryNotice(transition)
  if (recovery) return { title: recovery.label, detail: recovery.detail, tone: 'busy' }
  const unverified = unverifiedRadioRestores(transition)
  // Durable recovery wins over the current setting. A user may switch quieting off after
  // an interrupted run, but that does not cancel the obligation to restore what it changed.
  if (transition?.recoveryRequired) {
    // Name the radios that are actually still off, rather than saying "Bluetooth or the
    // hotspot" and leaving the reader to work out which from two lines of evidence below.
    const stillOff = unverified.map((name) => name === 'bluetooth' ? 'Bluetooth' : 'the hotspot')
    const names = stillOff.length ? stillOff.join(' and ') : 'a radio'
    const subject = stillOff.length === 1 ? `${names} is` : `${names} are`
    if (unverified.some((name) => !transition[name].disableAttempted || transition[name].baseline !== 'on')) {
      return {
        title: 'Radio restoration is not confirmed',
        detail: `The app has not yet confirmed that ${names} returned to ${stillOff.length === 1 ? 'its' : 'their'} original state. New backups wait until recovery is confirmed.`,
        tone: 'error',
      }
    }

    // Three different things used to render as one screen. The dashcam saying "I tried and
    // it did not come back" is a real fault; the dashcam saying nothing because it fell
    // asleep mid-restore is the ordinary ending; and never having got that far is neither.
    if (transition.restoreEvidenceSource === 'unit') {
      return {
        title: `The dashcam could not switch ${names} back on`,
        detail: `The dashcam restored what it could before sleeping and reported that ${subject} still off. It will be switched back on the next time the car is on the network — no backup will run until it is.`,
        tone: 'error',
      }
    }
    return {
      title: `${names.charAt(0).toUpperCase()}${names.slice(1)} may still be off`,
      detail: `The backup switched ${names} off and asked for ${stillOff.length === 1 ? 'it' : 'them'} back, but the dashcam went off the network before confirming. This is fixed automatically the next time the car is seen, before any footage is copied.`,
      tone: 'error',
    }
  }
  const changed =
    transition?.bluetooth.disableAttempted || transition?.hotspot.disableAttempted || false
  const restored = !!transition && unverified.length === 0
  const quietVerified =
    !!transition && transition.bluetooth.disableVerified && transition.hotspot.disableVerified
  if (transition?.active) {
    if (['restoring_radios', 'resuming_obd'].includes(transition.phase)) {
      return {
        title: 'Restoring the original radio state',
        detail: 'The app is verifying radio restoration before another footage transfer.',
        tone: 'busy',
      }
    }
    if (transition.phase === 'ingesting') {
      if ((changed && restored) || transition.bluetooth.restoreAttempted || transition.hotspot.restoreAttempted) {
        return {
          title: 'Radio window has ended',
          detail: `${restored ? 'The original radio state has been restored.' : 'Radio restoration has been requested.'} Footage copying requires a new verified radio shutdown.`,
          tone: 'warn',
        }
      }
      if (quietVerified) {
        return {
          title: 'Backup radio window active',
          detail: 'Bluetooth and the hotspot were verified off before footage copying.',
          tone: 'busy',
        }
      }
      return {
        title: 'Radio shutdown not confirmed',
        detail: 'Footage copying requires verified radio shutdown. Waiting for the latest transition evidence.',
        tone: 'busy',
      }
    }
    return {
      title: 'Preparing a safe radio transition',
      detail: transition.phase === 'capturing_radio_state'
        ? 'Reading the starting state before changing Bluetooth or the hotspot.'
        : transition.phase === 'disabling_radios'
          ? 'Applying the radio changes using the captured starting state.'
          : 'The app will read each radio’s starting state before making any changes.',
      tone: 'busy',
    }
  }
  if (!status.quietingEnabled) {
    return {
      title: 'Radio quieting is off',
      detail: 'Backups leave Bluetooth and the hotspot in their current state.',
      tone: 'default',
    }
  }
  if (!transition) {
    return {
      title: 'Radio quieting is ready',
      detail: 'No backup has needed to change either radio yet.',
      tone: 'ok',
    }
  }

  if (transition.phase === 'failed') {
    if (changed && restored) {
      return {
        title: 'Radios restored after an interrupted transition',
        detail: 'Every attempted radio change was restored, but the transition ended early.',
        tone: 'warn',
      }
    }
    if (!changed && quietVerified) {
      return {
        title: 'No radio change was needed',
        detail: 'The captured radio state was already safe, but the transition ended early.',
        tone: 'warn',
      }
    }
    if (!changed) {
      return {
        title: 'Radio quieting could not start',
        detail: 'The safety checks stopped the latest transition before either radio was changed.',
        tone: 'warn',
      }
    }
    return {
      title: 'Radio restore was not verified',
      detail: 'The latest transition failed and its recorded restore evidence is incomplete.',
      tone: 'error',
    }
  }
  if (changed && restored) {
    if (transition.restoreEvidenceSource === 'unit') {
      return {
        title: 'Bluetooth and the hotspot are back on',
        detail: transition.unitSleepReportedAt
          ? 'The dashcam confirmed radio restoration just before sleeping.'
          : 'The dashcam confirmed radio restoration.',
        tone: 'ok',
      }
    }
    return {
      title: 'Bluetooth and the hotspot are back on',
      detail: 'The latest radio check confirmed restoration.',
      tone: 'ok',
    }
  }
  if (!changed) {
    return {
      title: 'Radios left unchanged',
      detail: 'The latest transition made no radio change that needed restoring.',
      tone: 'ok',
    }
  }
  return {
    title: 'Radio restore was not verified',
    detail: 'The latest transition is closed, but its recorded restore evidence is incomplete.',
    tone: 'error',
  }
}

/**
 * One radio's history through the backup, as a sentence.
 *
 * This used to read `Bluetooth was on; off verified; restore not verified.` -- three
 * internal flags joined by semicolons. Every word of it is accurate and none of it answers
 * the only question being asked, which is whether the driver's hands-free works right now.
 * So each state gets a sentence that says what happened and, where anything is outstanding,
 * what the app is going to do about it.
 */
function radioEvidence(
  label: string,
  radio: IngestRadioDeviceState,
  transition: IngestRadioTransitionStatus,
): string {
  const { active, phase, recoveryRequired, restoreEvidenceSource: evidenceSource } = transition
  const capturePending = ['preparing', 'finalising_obd', 'transferring_obd', 'capturing_radio_state'].includes(phase)
  if (!radio.disableAttempted) {
    if (active && !recoveryRequired && !radio.restoreAttempted &&
        (capturePending || (phase === 'disabling_radios' && radio.baseline !== 'unknown'))) {
      if (radio.baseline === 'unknown') {
        return phase === 'capturing_radio_state'
          ? `Reading ${label}’s starting state before any radio changes.`
          : `Awaiting ${label}’s starting state before any radio changes.`
      }
      return radio.baseline === 'transport'
        ? `${label} is carrying the transfer connection.`
        : `${label} was ${radio.baseline} when checked.`
    }
    if (radio.baseline === 'off') return `${label} was already off, so the backup left it alone.`
    if (radio.baseline === 'transport') {
      return `${label} was carrying the transfer itself, so the backup left it alone.`
    }
    if (radio.baseline === 'unknown') {
      return `${label} could not be read before the backup, so it was left untouched.`
    }
    return `${label} was ${radio.baseline} and the backup did not need to change it.`
  }

  const wasOff = radio.disableVerified
    ? `${label} was switched off for the transfer`
    : `${label} was asked to switch off for the transfer, though that was never confirmed`

  if (radio.restoreVerified) {
    // Where the proof came from matters here and only here: it is the difference between
    // "we checked" and "the car checked, and told us before it slept".
    const who =
      evidenceSource === 'unit' ? ' — confirmed by the dashcam itself' : ' — confirmed'
    return `${wasOff}, and is back on${who}.`
  }
  if (radio.restoreAttempted) {
    return `${wasOff}, and switching it back on was requested but never confirmed.`
  }
  return active
    ? `${wasOff}. It will be switched back on when the copy finishes.`
    : `${wasOff}, and switching it back on was never attempted.`
}

/** Keep one-second sleep ticks local to the live readout, away from the
 * transfer history, charts, event timeline and device diagnostics. */
function TransferOverview({
  data, receivedAt, requestFailed, copying, blocked, label, children,
}: {
  data?: IngestStatus
  receivedAt: number
  requestFailed: boolean
  copying: boolean
  blocked: boolean
  label: string
  children: ReactNode
}) {
  const countdown = useSleepCountdown(data, receivedAt, requestFailed)
  const liveCountdown = countdown.remainingS
  const running = data?.state === 'running'
  const connected = !!data?.unitOnline || running
  const prediction = countdown.state === 'estimated' && !blocked ? data?.sleepWindowPrediction : null
  const copyRemaining = prediction?.copyRemainingS != null && liveCountdown != null && data?.sleepCountdownRemainingS != null
    ? Math.max(0, prediction.copyRemainingS - (data.sleepCountdownRemainingS - liveCountdown)) : null
  // Clamped: the byte counter meters the socket, so it also carries the tar headers and
  // padding that the file sizes it is measured against do not. That is a few kilobytes on
  // a full card — invisible, until it renders as 100.01% and a bar overshooting its track.
  const fraction =
    data && data.bytesTotal > 0 ? Math.min(1, data.bytesDone / data.bytesTotal) : 0
  return (
    <>
      <div className={`mb-3 grid grid-cols-2 gap-2 sm:grid-cols-3 sm:gap-3 [&>*:first-child]:col-span-2 sm:[&>*:first-child]:col-span-1 ${
        connected ? 'xl:grid-cols-6 [&>*:last-child]:col-span-2 sm:[&>*:last-child]:col-span-1' : ''
      }`}>
        {children}
        {connected && (
          <>
            <StatTile
              compact
              label="Speed"
              value={copying ? `${(data?.speedMbsRecent ?? 0).toFixed(1)} MB/s` : '—'}
              hint={
                copying
                  ? data?.etaSeconds
                    ? `${formatDuration(data.etaSeconds)} left`
                    : 'off the head unit'
                  : undefined
              }
              tone={copying ? 'busy' : 'default'}
            />
            <StatTile
              compact
              label="Wi-Fi"
              value={
                !data?.unitOnline
                  ? '—'
                  : data.wifiFrequencyMhz
                    ? data.wifiFrequencyMhz >= 4900
                      ? '5 GHz'
                      : '2.4 GHz'
                    : 'Connected'
              }
              hint={
                !data
                  ? 'Not checked yet'
                  : !data.unitOnline
                  ? 'Car is not here'
                  : data.wifiFrequencyMhz
                    ? `${data.wifiFrequencyMhz} MHz • Observed frequency`
                    : 'Reading frequency…'
              }
              tone={
                !data?.unitOnline
                  ? 'default'
                  : data.wifiFrequencyMhz && data.wifiFrequencyMhz >= 4900
                    ? 'ok'
                    : data.wifiFrequencyMhz
                      ? 'warn'
                      : 'default'
              }
            />
            <StatTile
              compact
              label="Estimated sleep"
              value={
                !data?.unitOnline
                  ? '—'
                  : countdown.state === 'not_running'
                    ? 'Ignition on'
                    : countdown.state === 'elapsed'
                      ? 'Awaiting sleep'
                      : liveCountdown !== null
                        ? formatDuration(Math.ceil(liveCountdown))
                        : 'Unknown'
              }
              hint={countdown.hint}
              tone={
                !data?.unitOnline
                  ? 'default'
                  : countdown.state !== 'estimated'
                    ? 'default'
                    : prediction
                      ? prediction.willPass
                        ? 'ok'
                        : 'warn'
                      : running
                        ? 'busy'
                        : 'default'
              }
            />
          </>
        )}
      </div>
      {running && data && !requestFailed && (
        <div className="card mb-3 px-4 py-3">
          <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2 text-sm font-medium">
              <span>{blocked ? label : PHASES[data.phase]}</span>
              {data.filesTotal > 0 && (
                <span className="font-normal text-content-muted">
                  {data.filesDone} of {data.filesTotal} files
                </span>
              )}
              {data.wifiFrequencyMhz && (
                <span
                  className={`badge ${
                    data.wifiFrequencyMhz >= 4900
                      ? 'bg-state-ok/15 text-state-ok'
                      : 'bg-state-warn/15 text-state-warn'
                  }`}
                >
                  {data.wifiFrequencyMhz >= 4900 ? '5 GHz' : '2.4 GHz'} ({data.wifiFrequencyMhz} MHz)
                </span>
              )}
              {liveCountdown !== null && liveCountdown !== undefined && (
                <span
                  className={`badge max-w-full ${
                    prediction?.willPass
                      ? 'bg-state-ok/15 text-state-ok'
                      : prediction?.willPass === false
                        ? 'bg-state-warn/15 text-state-warn'
                        : 'bg-surface-sunken text-content-muted'
                  }`}
                  title={`${countdown.hint} ${prediction?.summary ?? ''}`.trim()}
                >
                  ⏱️ {countdown.state === 'elapsed' ? 'Awaiting sleep' : `Estimated sleep in ${formatDuration(Math.ceil(liveCountdown))}`}
                  {prediction &&
                    (prediction.willPass
                      ? ` • Likely fits (+${formatDuration(prediction.headroomS)})`
                      : ` • Short by ${formatDuration(Math.abs(prediction.headroomS))}`)}
                </span>
              )}
            </div>
            <div className="tabular text-sm text-content-muted">
              {formatBytes(data.bytesDone)} of {formatBytes(data.bytesTotal)}
            </div>
          </div>
          <ProgressBar value={fraction} label="Backup progress" />
          {prediction && (
            <div
              className={`mt-2 flex items-center gap-1.5 text-xs font-medium ${
                prediction.willPass ? 'text-state-ok' : 'text-state-warn'
              }`}
            >
              <span>{prediction.willPass ? '✓' : '⚠'}</span>
              <span>
                {prediction.summary}
                {copyRemaining != null && !!prediction.reserveS && (
                  <span className="block">Copy time left {formatDuration(Math.ceil(copyRemaining))} · {formatDuration(prediction.reserveS)} reserved for shutdown and radio recovery</span>
                )}
              </span>
            </div>
          )}
          <div className="mt-2 flex flex-wrap items-baseline justify-between gap-2 text-xs text-content-faint">
            <span className="truncate">{data.currentFile ?? ' '}</span>
            {data.activeSkipped > 0 && (
              <span>
                {data.activeSkipped} still recording, left alone
              </span>
            )}
          </div>
        </div>
      )}
    </>
  )
}

export default function Backup() {
  const client = useQueryClient()
  const [params, setParams] = useSearchParams()
  const transferPage = listPage(params.get('transfer_page'))
  const [historyOpen, setHistoryOpen] = useState(transferPage > 1)
  const [deviceOpen, setDeviceOpen] = useState(false)
  useEffect(() => {
    if (transferPage > 1) setHistoryOpen(true)
  }, [transferPage])
  const status = useQuery({
    queryKey: ['ingest-status'],
    queryFn: api.ingest.status,
    refetchInterval: (query) => sleepStatusRefetchInterval(query.state.data, 1_500, 15_000),
  })

  // Keep the summary on the latest transfers even while browsing older pages.
  const recent = useQuery({
    queryKey: ['ingest-history'],
    queryFn: () => api.ingest.history({ pageSize: 20 }),
    refetchInterval: status.data?.state === 'running' ? 10_000 : 60_000,
  })
  const older = useQuery({
    queryKey: ['ingest-history', transferPage],
    queryFn: () => api.ingest.history({ page: transferPage, pageSize: 20 }),
    enabled: transferPage > 1,
  })
  const history = transferPage > 1 ? older : recent
  const temperature = useQuery({
    queryKey: ['temperature-advisory'],
    queryFn: api.unitLogs.temperatureAdvisory,
    refetchInterval: 30_000, retry: 1,
  })
  const wasRunning = useRef(false)
  useEffect(() => {
    if (!status.data) return
    if (wasRunning.current && status.data.state !== 'running') {
      void client.invalidateQueries({ queryKey: ['ingest-history'] })
      void client.invalidateQueries({ queryKey: ['ingest-radio-status'] })
    }
    wasRunning.current = status.data.state === 'running'
  }, [client, status.data])

  const radioStatus = useQuery({
    queryKey: ['ingest-radio-status'],
    queryFn: api.ingest.radioStatus,
    refetchInterval: status.data?.state === 'running' ? 1_500 : 15_000,
  })

  const invalidate = useCallback(() => {
    client.invalidateQueries({ queryKey: ['ingest-status'] })
    client.invalidateQueries({ queryKey: ['ingest-history'] })
    client.invalidateQueries({ queryKey: ['ingest-radio-status'] })
    client.invalidateQueries({ queryKey: ['obd-status'] })
    client.invalidateQueries({ queryKey: ['obd-bundles'] })
    client.invalidateQueries({ queryKey: ['obd-app-events', 'backup'] })
    client.invalidateQueries({ queryKey: ['obd-webhook-events'] })
    client.invalidateQueries({ queryKey: ['obd-drives'] })
    client.invalidateQueries({ queryKey: ['obd-drives-summary'] })
  }, [client])
  const pullNow = useMutation({ mutationFn: api.ingest.run, onSuccess: invalidate })
  // Acknowledging a command is not a camera observation. Never write to the
  // ingest cache here: that would renew its timestamps and clear refresh errors.
  const cancel = useMutation({
    mutationFn: (_startedAt: string | null) => api.ingest.cancel(),
    onSuccess: invalidate,
  })
  // Deliberately not invalidating anything: this changes what is on the car's screen, not
  // anything this page displays.
  const showTest = useMutation({ mutationFn: api.ingest.showTest })
  const data = status.data
  const hold = backupHold(data)
  const running = data?.state === 'running'
  const sameRun = cancel.variables === (data?.startedAt ?? null)
  const stopping = running && (data?.cancellationRequested === true ||
    (sameRun && (cancel.isPending || (cancel.isSuccess && cancel.data.cancelled))))
  const resetCancel = cancel.reset
  useEffect(() => {
    // Discard local acknowledgements after the transfer, including older servers
    // that did not send a start time.
    if (!cancel.isIdle && (!running || !sameRun)) resetCancel()
  }, [cancel.isIdle, running, sameRun, resetCancel])
  const transition = radioStatus.data?.transition
  const latest = recent.data?.items[0]
  const saved = recent.isSuccess && savedBeforeRecovery(latest) && data?.lastStopReason === 'radio_recovery' &&
    data.lastRadioRecoveryPending && onlyRecoveryWarning(data.lastError) && !(data.backlogKnown && data.backlogFiles > 0)
  const restored = !running && recent.isSuccess && radioStatus.isSuccess && verifiedAfterTransfer(latest, transition)
  const recoveryNote = restored
    ? `${transition?.obdLogger.resumeVerified ? 'Radios and OBD logger' : 'Radios'} verified after the transfer at ${formatDateTime(transition?.completedAt)}.`
    : 'No later confirmation for this transfer.'
  const recoveryAtFinish = 'Radio recovery was pending at finish.'
  const lastInventory = recent.data?.items.find(run => run.accounting?.lastInventoryAt && run.accounting.footageRemainingFiles != null)?.accounting
  const offlineInventory = data && !data.unitOnline && !data.backlogKnown && lastInventory?.lastInventoryAt ? lastInventory : null
  const lastSaved = recent.data?.items.find(run => run.finishedAt && (run.accounting?.footageSavedFiles ?? 0) > 0)
  const lastComplete = recent.data?.items.find(run => run.finishedAt &&
    run.accounting?.footageRemainingFiles === 0 && run.accounting.footageSavedFiles > 0 &&
    !run.accounting.activeSkipped && run.accounting.obdInventoryClear !== false &&
    (savedBeforeRecovery(run) || (run.state === 'ok' && !run.accounting.stopReason &&
      !run.accounting.radioRecoveryPending && !run.accounting.obdFailed)))
  const recovery = backupRecoveryNotice(transition)
  const restoreOriginalState = transition && unverifiedRadioRestores(transition).some((name) =>
    !transition[name].disableAttempted || transition[name].baseline !== 'on')
  const recoveryBlocked = transition?.recoveryRequired === true
  const radioWindowEnded = transition?.active === true && transition.phase === 'ingesting' &&
    (transition.bluetooth.restoreAttempted || transition.hotspot.restoreAttempted)
  const radioShutdownPending = transition?.active === true && transition.phase === 'ingesting' &&
    (!transition.bluetooth.disableVerified || !transition.hotspot.disableVerified)
  const transitionBusy = transition?.active === true && (!running || transition.phase !== 'ingesting' || radioWindowEnded || radioShutdownPending)
  const copying = !status.isError && running && !stopping && data?.phase === 'transferring' && !hold && !recoveryBlocked && !transitionBusy
  const idleLabel = data && backupIdleLabel(data)
  const descriptor = status.isError
    ? { label: 'Status unavailable', tone: 'warn' as const }
    : stopping
    ? { label: 'Stopping backup', tone: 'busy' as const }
    : recoveryBlocked
    ? recovery
      ? { label: recovery.label, tone: 'busy' as const }
      : { label: restoreOriginalState ? 'Radio restoration not confirmed' : 'Radios need switching back on', tone: 'error' as const }
    : transitionBusy
      ? recovery
        ? { label: recovery.label, tone: 'busy' as const }
        : radioWindowEnded
          ? { label: 'Ending backup', tone: 'busy' as const }
          : radioShutdownPending
            ? { label: 'Waiting for radio shutdown', tone: 'busy' as const }
            : ['restoring_radios', 'resuming_obd'].includes(transition?.phase ?? '')
              ? { label: 'Restoring radios', tone: 'busy' as const }
              : { label: 'Preparing backup', tone: 'busy' as const }
      : hold
        ? { label: hold.label, tone: 'warn' as const }
        : data
          ? ['idle', 'ok'].includes(data.state)
            ? { label: idleLabel, tone: idleLabel === 'Up to date' ? 'ok' as const : 'default' as const }
            : running
              ? { label: data.phase === 'idle' ? 'Preparing backup' : PHASES[data.phase], tone: 'busy' as const }
              : data.state === 'partial' && saved
                ? { label: 'Footage saved', tone: restored ? 'ok' as const : 'warn' as const }
                : STATES[data.state] ?? STATES.idle
          : { label: 'Checking', tone: 'busy' as const }
  const analysisDeadline = data?.analysisWaitUntilUtc && Number.isFinite(Date.parse(data.analysisWaitUntilUtc))
    ? formatDateTime(data.analysisWaitUntilUtc) : null
  const analysisHint = data?.analysisWaitReason === 'awaiting_parked_clip'
    ? 'Waiting for paired parked clips. Copying resumes when checks finish or this analysis window ends.'
    : 'Checking parked clips on the camera. Copying resumes when checks finish or this analysis window ends.'
  const statusHint = status.isError
    ? data ? 'Last known values; waiting for a successful refresh' : 'Waiting for a successful status check'
    : stopping
    ? 'Stop requested; waiting for transfer shutdown and cleanup'
    : recoveryBlocked
    ? recovery
      ? 'New backups wait until recovery is confirmed'
      : 'No backup will start until radio restoration is confirmed'
    : transitionBusy
      ? recovery
        ? 'Confirming recovery and logger operation'
        : radioWindowEnded
          ? 'The radio window has ended; finishing backup cleanup'
          : radioShutdownPending
            ? 'Waiting for the latest radio shutdown evidence'
            : ['restoring_radios', 'resuming_obd'].includes(transition?.phase ?? '')
              ? 'Verifying the original radio state'
              : 'Making the radio transition safe'
      : hold?.reason ?? (running && data
        ? data.phase === 'analysing'
          ? `${analysisHint}${analysisDeadline ? ` Analysis cutoff: ${analysisDeadline}.` : ''}`
          : PHASES[data.phase]
        : data?.state === 'partial' && saved ? recoveryNote : undefined)
  const backlogKnown = data?.backlogKnown === true
  const freeHint = data?.destinationFreeBytes != null ? ` · ${formatBytes(data.destinationFreeBytes)} free on the server` : ''
  const backlogHint = backlogKnown && data
    ? `${data.backlogFiles} file${data.backlogFiles === 1 ? '' : 's'}${data.spaceHold ? ' · held for disk space' : ''}${freeHint}`
    : recoveryBlocked
      ? recovery ? 'Not checked; waiting for backup recovery' : 'Not checked; waiting for radio recovery'
      : 'Not checked yet'
  const quietingNotice = radioQuietingNotice(data, transition)
  const radio = quietingNotice
    ? {
      title: 'Waiting for radio shutdown',
      detail: `${quietingNotice} Footage copying waits until radio shutdown is verified. The app will retry while the dashcam remains connected.`,
      tone: 'warn' as const,
    }
    : radioStatus.data ? radioSummary(radioStatus.data) : null
  const radioToneClass =
    radio?.tone === 'error'
      ? 'border-state-error/50'
      : radio?.tone === 'warn'
        ? 'border-state-warn/40'
        : radio?.tone === 'ok'
          ? 'border-state-ok/40'
          : radio?.tone === 'busy'
            ? 'border-accent/40'
            : ''
  const radioTitleClass =
    radio?.tone === 'error'
      ? 'text-state-error'
      : radio?.tone === 'warn'
        ? 'text-state-warn'
        : radio?.tone === 'ok'
          ? 'text-state-ok'
          : radio?.tone === 'busy'
            ? 'text-accent'
            : ''

  return (
    <div className="min-w-0 [overflow-wrap:anywhere]">
      <PageHeader
        title="Backup"
        actions={
          <>
            <Link className="btn" to="/settings?category=ingest">
              Settings
            </Link>
            {running ? (
              <button className="btn" disabled={stopping} onClick={() => cancel.mutate(data?.startedAt ?? null)}>
                {stopping ? 'Stopping…' : 'Cancel'}
              </button>
            ) : (
              <button
                className="btn btn-primary"
                disabled={pullNow.isPending || !data || status.isError || data.state === 'disabled' ||
                  radioStatus.isPending || radioStatus.isError || transition?.active || recoveryBlocked}
                onClick={() => pullNow.mutate()}
                title={transition?.active || recoveryBlocked
                  ? 'Wait until radio and logger recovery is confirmed before starting another backup.'
                  : radioStatus.isPending || radioStatus.isError ? 'Waiting for radio and logger safety status.' : undefined}
              >
                Pull now
              </button>
            )}
          </>
        }
      />
      {status.isLoading && <Spinner label="Loading backup status…" />}
      <BackupTemperatureNotice data={temperature.data} error={temperature.isError} />
      {status.isError && (
        <div className="mb-6 space-y-2">
          <ErrorState title="Could not refresh backup status" error={status.error} retry={() => void status.refetch()} />
          {data && (
            <p className="text-sm text-content-muted" role="status">
              Showing last known backup values from {formatDateTime(new Date(status.dataUpdatedAt).toISOString())}.
              Current transfer progress is unavailable until the status refresh succeeds.
            </p>
          )}
        </div>
      )}

      {(pullNow.isError || cancel.isError) && (
        <div className="mb-6 space-y-3">
          {pullNow.isError && <ErrorState title="Could not start the backup" error={pullNow.error} />}
          {cancel.isError && <ErrorState title="Could not cancel the backup" error={cancel.error} />}
        </div>
      )}

      {!status.isError && (stopping || data?.state === 'cancelled') && (
        <div className="card mb-6 border-accent/40 px-5 py-4 text-sm" role="status">
          <div className="font-medium">{stopping ? 'Stopping backup' : 'Backup stopped'}</div>
          <p className="mt-1 text-content-muted">
            {stopping
              ? cancel.isPending && !data?.cancellationRequested
                ? 'Sending the stop request. Waiting for the server to acknowledge it.'
                : 'The stop request is acknowledged. The transfer is shutting down and completing cleanup. Radio and logger recovery is checked below.'
              : 'Footage copying has stopped. Check the radio and logger recovery evidence below before starting another backup.'}
          </p>
        </div>
      )}

      {showTest.isSuccess && (
        <div className="card mb-6 border-state-ok/40 px-5 py-4 text-sm">
          <span className="font-medium text-state-ok">Opened on the dashcam.</span>{' '}
          <span className="text-content-muted">
            The car&rsquo;s screen should now be showing{' '}
            <code className="text-xs">{showTest.data.url}</code>. Nothing puts the previous
            screen back afterwards.
          </span>
        </div>
      )}
      {showTest.isError && (
        <div className="card mb-6 border-state-error/40 px-5 py-4 text-sm">
          <span className="font-medium text-state-error">Could not open it on the dashcam.</span>{' '}
          <span className="text-content-muted">
            {showTest.error instanceof Error ? showTest.error.message : 'Something went wrong'}
          </span>
        </div>
      )}

      <TransferOverview
        data={data}
        receivedAt={status.dataUpdatedAt}
        requestFailed={status.isError}
        copying={copying}
        blocked={!!(stopping || hold || recoveryBlocked || transitionBusy)}
        label={descriptor.label ?? ''}
      >
        <StatTile
          label="Status"
          compact
          value={descriptor.label}
          hint={statusHint}
          tone={descriptor.tone}
        />
        <StatTile
          compact
          label={offlineInventory ? 'Last known remaining' : 'Still on the camera'}
          value={backlogKnown && data ? formatBytes(data.backlogBytes) : formatBytes(offlineInventory?.footageRemainingBytes)}
          hint={offlineInventory
            ? `${offlineInventory.footageRemainingFiles} ${offlineInventory.footageRemainingFiles === 1 ? 'file' : 'files'} · inventory ${formatDateTime(offlineInventory.lastInventoryAt)}`
            : backlogHint}
          tone={
            backlogKnown
              ? (data?.backlogFiles ?? 0) > 0
                ? 'warn'
                : 'ok'
              : recoveryBlocked
                ? 'error'
                : 'default'
          }
        />
        <StatTile
          label="Last copied"
          value={lastSaved ? formatRelative(lastSaved.finishedAt) : '—'}
          hint={lastSaved
            ? `Footage · ${formatDateTime(lastSaved.finishedAt)} · ${backupRunLabel(lastSaved)}`
            : recent.isError ? 'Transfer history unavailable'
            : recent.isSuccess ? 'No confirmed footage saves in recent transfers' : 'Checking transfer history'}
          compact
        />
      </TransferOverview>

      {data?.state === 'disabled' && (
        <div className="card mb-3 px-4 py-3 text-sm text-content-muted">
          Backup is switched off. Turn it on in{' '}
          <Link className="link" to="/settings?category=ingest">
            Settings → Backup / Ingest
          </Link>{' '}
          and give it the head unit&rsquo;s address.
        </div>
      )}

      {data?.wifiBandHold && data.state !== 'disabled' && (
        <div className="card mb-6 border-state-warn/40 px-5 py-4 text-sm">
          <div className="font-medium text-state-warn">
            Waiting for 5&nbsp;GHz WiFi
            {data.wifiFrequencyMhz ? ` — the dashcam joined on ${data.wifiFrequencyMhz} MHz` : ''}
          </div>
          <div className="mt-1 text-content-muted">
            {data.wifiBandHoldReason ??
              '2.4 GHz moves about 5 MB/s against 32 on 5 GHz, so the transfer is held rather than spent on the slow band. It is re-checked every half minute while the car is here.'}
          </div>
        </div>
      )}

      {data?.arrivalHold && data.state !== 'disabled' && (
        <div className="card mb-6 border-state-warn/40 px-5 py-4 text-sm">
          <div className="font-medium text-state-warn">Waiting after startup</div>
          <div className="mt-1 text-content-muted">
            {data.arrivalHoldReason ??
              'Automatic backup waits until the dashcam has been running long enough, then re-checks while it is connected. Pull now can request a backup sooner; the ignition must still be off.'}
          </div>
        </div>
      )}

      {(data?.policyDeferredFiles ?? 0) > 0 && data?.unitOnline && data.state !== 'disabled' && (
        <div className="card mb-3 px-4 py-3 text-sm" role="status">
          <div className="font-medium">Checking quiet parked footage on the camera</div>
          <div className="mt-1 text-content-muted">
            {data.policyDeferredFiles} clips ({formatBytes(data.policyDeferredBytes ?? 0)}) are still pending on the card while both views are checked.
            {' '}They remain in the backlog. Activity uploads normally; an unfinished check falls back to upload within six minutes of the clip ending, or sooner if the sleep window is short.
          </div>
        </div>
      )}

      {data?.ignitionHold && data.state !== 'disabled' && (
        <div className="card mb-6 border-state-warn/40 px-5 py-4 text-sm">
          <div className="font-medium text-state-warn">{data.ignitionState === 'on' ? 'Waiting for the ignition to go off' : 'Waiting for ignition status'}</div>
          <div className="mt-1 text-content-muted">
            {data.ignitionHoldReason ??
              'A backup turns the dashcam’s Bluetooth off and drops its hotspot, and wireless CarPlay runs over both. So while the car is switched on nothing is touched; the copy runs in the window after the ignition goes off, and is re-checked every half minute while the car is here.'}
          </div>
        </div>
      )}

      {radio && (
        <details
          className={`card mb-3 text-sm ${radioToneClass}`}
          open={recoveryBlocked || transition?.active || radio.tone === 'error' || radio.tone === 'warn'}
        >
          <summary className={`cursor-pointer px-4 py-3 font-medium ${radioTitleClass}`}>{radio.title}</summary>
          <div className="px-4 pb-3 text-content-muted">{radio.detail}</div>
          {radioStatus.data?.transition && !quietingNotice && (
            <div className="space-y-0.5 px-4 pb-3 text-xs text-content-faint">
              <div>
                {radioEvidence(
                  'Bluetooth',
                  radioStatus.data.transition.bluetooth,
                  radioStatus.data.transition,
                )}
              </div>
              <div>
                {radioEvidence(
                  'Hotspot',
                  radioStatus.data.transition.hotspot,
                  radioStatus.data.transition,
                )}
              </div>
              {radioStatus.data.transition.unitReportedAt && (
                <div>
                  Dashcam reported in{' '}
                  {formatRelative(radioStatus.data.transition.unitReportedAt)}
                  {radioStatus.data.transition.unitSleepReportedAt ? ', just before sleeping' : ''}
                </div>
              )}
              <div>Updated {formatRelative(radioStatus.data.transition.updatedAt)}</div>
              <div>{loggerRecoveryEvidence(radioStatus.data.transition)}</div>
            </div>
          )}
        </details>
      )}

      <ReceiverHealth status={data} requestFailed={status.isError} />

      {data?.recorderHealth && !data.recorderHealthOk && data.state !== 'disabled' && (
        <div className="card mb-3 border-state-warn/40 px-4 py-3 text-sm">
          <div className="font-medium text-state-warn">Recorder check needs review</div>
          <div className="mt-1 break-words text-content-muted">{data.recorderHealth}</div>
          {data.recorderHealthAt && (
            <div className="mt-1 text-xs text-content-muted">
              Checked {formatRelative(data.recorderHealthAt)}
            </div>
          )}
        </div>
      )}

      {radioStatus.isError && (
        <div className="card mb-6 border-state-warn/40 px-5 py-4 text-sm">
          <div className="font-medium text-state-warn">Radio safety status unavailable</div>
          <div className="mt-1 text-content-muted">
            Backup progress is still available, but its durable radio-transition evidence could
            not be loaded.
          </div>
        </div>
      )}

      {data?.state === 'unauthorized' && (
        <div className="card mb-6 border-state-error/40 px-5 py-4 text-sm">
          <div className="font-medium text-state-error">The head unit has not authorised this app.</div>
          <div className="mt-1 text-content-muted">
            Start the car, then accept the &ldquo;Allow USB debugging?&rdquo; prompt on the
            dashcam&rsquo;s own screen and tick &ldquo;Always allow&rdquo;. The key is kept on the
            data volume, so this only has to be done once.
          </div>
        </div>
      )}

      {latest && (!running || latest.finishedAt) && (
        <div className="card mb-3 space-y-1 px-4 py-3 text-sm">
          <div className="flex flex-wrap justify-between gap-1">
            <span className="font-medium">Last transfer · {backupRunLabel(latest)}</span>
            <span className="text-xs text-content-muted">{formatDateTime(latest.finishedAt ?? latest.startedAt)}</span>
          </div>
          {latest.accounting && (
            <div>Footage saved {fileTotal(latest.accounting.footageSavedFiles, latest.accounting.footageSavedBytes)}
              {' · '}Remaining {fileTotal(latest.accounting.footageRemainingFiles, latest.accounting.footageRemainingBytes)}
              {!!latest.accounting.activeSkipped && <> · Still closing at last check {latest.accounting.activeSkipped}</>}
              {latest.accounting.obdInventoryClear === false && <> · OBD clearance unconfirmed at finish</>}
            </div>
          )}
          {latest.accounting?.radioRecoveryPending && (
            <div>{recoveryAtFinish} {recoveryNote}</div>
          )}
          <div className="text-xs text-content-muted">
            Last successful footage transfer with no eligible files remaining · {lastComplete
              ? formatDateTime(lastComplete.finishedAt)
              : 'None confirmed in recent transfers'}
          </div>
        </div>
      )}

      {data?.lastError && !running && !data.wifiBandHold && !(data.spaceHold && hold) &&
        !(saved && (data.state === 'partial' || data.state === 'offline')) &&
        lastAttemptProblem(data, restored && data.lastStopReason === latest?.accounting?.stopReason &&
          (data.lastStopReason !== 'radio_recovery' || onlyRecoveryWarning(data.lastError))) && (
        <div className="card mb-3 px-4 py-3 text-sm">
          <div className="font-medium text-state-warn">Last attempt reported a problem</div>
          <div className="mt-1 break-words text-content-muted">{data.lastError}</div>
        </div>
      )}

      <details
        className="card relative mb-5 min-w-0"
        open={historyOpen}
        onToggle={e => setHistoryOpen(e.currentTarget.open)}
      >
        <summary className="cursor-pointer px-4 py-3 font-semibold">
          Recent transfers
          <span className="ml-2 text-xs font-normal text-content-muted">
            {history.isError ? 'History unavailable' : history.data ? `${history.data.total.toLocaleString()} runs` : 'Loading…'}
          </span>
        </summary>
        <div className="min-w-0 border-t border-border px-3 py-2">
          {history.isError ? (
            <ErrorState error={history.error} retry={() => history.refetch()} />
          ) : history.isLoading ? (
            <Spinner label="Loading transfers…" />
          ) : !history.data?.items.length ? (
            <EmptyState
              title={transferPage > 1 ? 'No transfers on this page' : 'No transfers recorded yet'}
              description="Automatic backup waits for the car to connect and the ignition to switch off."
            />
          ) : (
            <div className="relative min-w-0 overflow-x-auto">
              <table className="block w-full text-sm xl:table">
                <thead className="sr-only xl:not-sr-only xl:table-header-group">
                  <tr className="text-left text-xs uppercase tracking-wide text-content-faint">
                    <th className="px-4 py-3 font-medium">When</th>
                    <th className="px-4 py-3 font-medium">Result</th>
                    <th className="px-4 py-3 font-medium" title="Found counts eligible clips seen across this run. Remaining uses the latest inventory, less confirmed saves.">Footage</th>
                    <th className="px-4 py-3 font-medium">OBD bundles</th>
                    <th className="px-4 py-3 font-medium">Transfer speed</th>
                    <th className="px-4 py-3 font-medium">Camera and Wi-Fi</th>
                  </tr>
                </thead>
                <tbody className="block xl:table-row-group">
                  {history.data.items.map((run) => (
                    <tr key={run.id} className="grid gap-2 border-t border-border py-3 first:border-t-0 sm:grid-cols-2 xl:table-row xl:py-0">
                      <td data-label="When" className={`${transferCell} xl:whitespace-nowrap`}>
                        <div>Started {formatDateTime(run.startedAt)}</div>
                        <div className="text-xs text-content-muted">Finished {formatDateTime(run.finishedAt)}</div>
                      </td>
                      <td data-label="Result" className={transferCell}>
                        <span className={run.state === 'ok' || savedBeforeRecovery(run) ? 'text-state-ok' : 'text-state-warn'}>
                          {backupRunLabel(run)}
                        </span>
                        {run.accounting?.radioRecoveryPending && (
                          <div className="text-xs text-content-muted">
                            {recoveryAtFinish} {run.id === latest?.id && recoveryNote}
                          </div>
                        )}
                        {run.error && !savedBeforeRecovery(run) && (
                          <div className="mt-0.5 max-w-md text-xs text-content-faint">At finish · {run.error}</div>
                        )}
                      </td>
                      <td data-label="Footage" className={`${transferCell} xl:whitespace-nowrap`}>
                        {run.accounting ? (
                          <>
                            <div>Found {fileTotal(run.accounting.footageFoundFiles, run.accounting.footageFoundBytes)}</div>
                            <div>Saved {fileTotal(run.accounting.footageSavedFiles, run.accounting.footageSavedBytes)}</div>
                            <div>Remaining {fileTotal(run.accounting.footageRemainingFiles, run.accounting.footageRemainingBytes)}</div>
                            {!!run.accounting.activeSkipped && <div>Still closing at last check {run.accounting.activeSkipped}</div>}
                            <div className="text-xs text-content-faint">
                              {run.accounting.lastInventoryAt
                                ? <>Last inventory {formatDateTime(run.accounting.lastInventoryAt)}</>
                                : 'No inventory recorded'}
                            </div>
                          </>
                        ) : (
                          <>
                            <div>{fileTotal(run.filesTransferred, run.bytesTransferred)} combined</div>
                            <div className="text-xs text-content-faint">Older run · no inventory breakdown</div>
                          </>
                        )}
                      </td>
                      <td data-label="OBD bundles" className={transferCell}>
                        {run.accounting?.obdCopied != null ? (
                          <>
                            <div>{run.accounting.obdCopied} saved · {formatBytes(run.accounting.obdCopiedBytes)}</div>
                            {!!run.accounting.obdDuplicates && <div>{run.accounting.obdDuplicates} already saved</div>}
                            {!!run.accounting.obdFailed && <div className="text-state-warn">{run.accounting.obdFailed} failed</div>}
                          </>
                        ) : 'Unknown'}
                      </td>
                      <td data-label="Transfer speed" className={`${transferCell} xl:whitespace-nowrap`}>
                        <div title="Saved bytes divided by elapsed time including setup and checks.">
                          Overall {run.endToEndMbs != null ? `${run.endToEndMbs.toFixed(1)} MB/s` : '—'}
                        </div>
                        <div title="Footage archive bytes divided by time receiving them, including retries and staging writes.">
                          Receiving {run.footageReceiveMbs != null ? `${run.footageReceiveMbs.toFixed(1)} MB/s` : '—'}
                          {run.accounting?.receiveSeconds != null && <> over {formatDuration(run.accounting.receiveSeconds)}</>}
                        </div>
                      </td>
                      <td data-label="Camera and Wi-Fi" className={`${transferCell} xl:whitespace-nowrap`}>
                        <div title={run.accounting?.temperatureObservedAt ? formatDateTime(run.accounting.temperatureObservedAt) : undefined}>
                          Peak chip temperature {run.accounting?.socTemperatureC != null ? `${run.accounting.socTemperatureC.toFixed(1)} °C` : '—'}
                        </div>
                        <div title={run.accounting?.wifiObservedAt ? formatDateTime(run.accounting.wifiObservedAt) : undefined}>
                          Wi-Fi {run.accounting?.wifiFrequencyMhz != null ? `${run.accounting.wifiFrequencyMhz} MHz` : '—'}
                          {run.accounting?.wifiSignalDbm != null && <> · {run.accounting.wifiSignalDbm} dBm</>}
                          {run.accounting?.wifiLinkMbps != null && <div>Link rate {run.accounting.wifiLinkMbps} Mbps</div>}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {history.data && (history.data.pages > 1 || transferPage > 1) && (
            <Pagination page={transferPage} pages={history.data.pages} total={history.data.total} onChange={page => {
              const next = new URLSearchParams(params)
              if (page > 1) next.set('transfer_page', String(page))
              else next.delete('transfer_page')
              setParams(next)
            }} />
          )}
        </div>
      </details>

      <h2 className="mb-3 text-lg font-semibold">Device and diagnostics</h2>
      <MaintenanceWakeCard temperatureNotice={
        <BackupTemperatureNotice data={temperature.data} error={temperature.isError} maintenance />
      } />
      <details className="card mb-3" onToggle={e => setDeviceOpen(e.currentTarget.open)}>
        <summary className="cursor-pointer px-4 py-3 font-semibold">
          Camera diagnostics
          <span className="ml-2 text-xs font-normal text-content-muted">
            Temperature, movement and screen test
          </span>
        </summary>
        {deviceOpen && (
          <div className="border-t border-border p-3">
            <button
              className="btn mb-3"
              disabled={showTest.isPending}
              onClick={() => showTest.mutate()}
              title="Open this page on the dashcam's own screen right now"
            >
              {showTest.isPending ? 'Opening…' : 'Test car screen'}
            </button>
            {data?.recorderHealth && data.recorderHealthOk && data.state !== 'disabled' && (
              <div className="mb-3 text-sm">
                <div className="font-medium text-state-ok">Recorder healthy</div>
                <div className="mt-1 text-content-muted">{data.recorderHealth}</div>
                {data.recorderHealthAt && <div className="text-xs text-content-muted">Checked {formatRelative(data.recorderHealthAt)}</div>}
              </div>
            )}
            <DashcamTemperatureCard />
            <MovementManifestCard />
          </div>
        )}
      </details>

      <BackupObd unitOnline={status.isError ? undefined : data?.unitOnline} invalidate={invalidate} />
    </div>
  )
}
