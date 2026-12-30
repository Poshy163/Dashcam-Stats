import { useEffect, useRef } from 'react'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'

import { ObdLoggerCard } from '@/components/ObdLoggerCard'
import { ObdAppEventTimeline } from '@/components/ObdAppEventTimeline'
import { ObdWebhookStatus } from '@/components/ObdWebhookStatus'
import { MovementManifestCard } from '@/components/MovementManifestCard'
import { MaintenanceWakeCard } from '@/components/MaintenanceWakeCard'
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
  OBDBundle,
} from '@/lib/api'
import { formatBytes, formatDateTime, formatDuration, formatRelative } from '@/lib/format'
import {
  backupHold, backupIdleLabel, backupRecoveryNotice, loggerRecoveryEvidence, onlyRecoveryWarning,
  radioQuietingNotice, savedBeforeRecovery, unverifiedRadioRestores, verifiedAfterTransfer,
} from '@/lib/backupPresentation'
import { loggerEvidenceFreshness } from '@/lib/obdLoggerPresentation'
import { lastAttemptProblem } from '@/lib/operationalStatus'
import { sleepStatusRefetchInterval, useSleepCountdown } from '@/lib/useSleepCountdown'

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

export default function Backup() {
  const client = useQueryClient()
  const [params, setParams] = useSearchParams()
  const transferPage = listPage(params.get('transfer_page'))
  const bundlePage = listPage(params.get('bundle_page'))
  const setBundlePage = (page: number) => {
    const next = new URLSearchParams(params)
    if (page > 1) next.set('bundle_page', String(page))
    else next.delete('bundle_page')
    setParams(next)
  }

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

  const obdStatus = useQuery({
    queryKey: ['obd-status'],
    queryFn: api.obd.status,
    refetchInterval: 10_000,
  })
  const systemInfo = useQuery({
    queryKey: ['system-info'], queryFn: api.system.info, staleTime: 60_000,
  })
  const obdBundles = useQuery({
    queryKey: ['obd-bundles', bundlePage],
    queryFn: () => api.obd.bundles({ page: bundlePage, pageSize: 10 }),
    refetchInterval: 15_000,
  })
  const obdEvents = useInfiniteQuery({
    queryKey: ['obd-app-events'],
    queryFn: ({ pageParam }) => api.obd.events({ page: pageParam, pageSize: 40 }),
    initialPageParam: 1,
    getNextPageParam: (lastPage) =>
      lastPage.page < lastPage.pages ? lastPage.page + 1 : undefined,
    refetchInterval: 10_000,
  })
  const obdEventItems = obdEvents.data?.pages.flatMap((page) => page.items) ?? []
  const obdEventTotal = obdEvents.data?.pages[0]?.total ?? 0
  const webhookEvents = useQuery({
    queryKey: ['obd-webhook-events'],
    queryFn: () => api.obd.events({ kind: 'ingest.webhook', pageSize: 1 }),
    refetchInterval: 10_000,
  })

  const invalidate = () => {
    client.invalidateQueries({ queryKey: ['ingest-status'] })
    client.invalidateQueries({ queryKey: ['ingest-history'] })
    client.invalidateQueries({ queryKey: ['ingest-radio-status'] })
    client.invalidateQueries({ queryKey: ['obd-status'] })
    client.invalidateQueries({ queryKey: ['obd-bundles'] })
    client.invalidateQueries({ queryKey: ['obd-app-events'] })
    client.invalidateQueries({ queryKey: ['obd-webhook-events'] })
    client.invalidateQueries({ queryKey: ['obd-drives'] })
    client.invalidateQueries({ queryKey: ['obd-drives-summary'] })
  }
  const pullNow = useMutation({ mutationFn: api.ingest.run, onSuccess: invalidate })
  const cancel = useMutation({
    mutationFn: api.ingest.cancel,
    onSuccess: () => {
      client.setQueryData<IngestStatus>(['ingest-status'], (current) => current?.state === 'running'
        ? { ...current, cancellationRequested: true } : current)
      invalidate()
    },
  })
  // Deliberately not invalidating anything: this changes what is on the car's screen, not
  // anything this page displays.
  const showTest = useMutation({ mutationFn: api.ingest.showTest })
  const validateObd = useMutation({
    mutationFn: (id: number) => api.obd.validate(id),
    onSuccess: invalidate,
  })
  const rebuildObdStorage = useMutation({ mutationFn: api.obd.rebuildStorage, onSuccess: invalidate })

  const data = status.data
  const countdown = useSleepCountdown(data, status.dataUpdatedAt, status.isError)

  const liveCountdown = countdown.remainingS
  const hold = backupHold(data)
  const eventStream = obdStatus.data?.eventStream
  const eventSequenceGap = eventStream?.sequenceGap ?? 0
  const running = data?.state === 'running'
  const stopping = running && (data?.cancellationRequested === true || cancel.isPending)
  const loggerFreshness = loggerEvidenceFreshness(obdStatus.data?.logger?.updatedAtUtc, status.isError ? undefined : data?.unitOnline)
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
  const prediction = countdown.state === 'estimated' && !stopping && !hold && !recoveryBlocked && !transitionBusy ? data?.sleepWindowPrediction : null
  const copyRemaining = prediction?.copyRemainingS != null && liveCountdown != null && data?.sleepCountdownRemainingS != null
    ? Math.max(0, prediction.copyRemainingS - (data.sleepCountdownRemainingS - liveCountdown)) : null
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
  // Clamped: the byte counter meters the socket, so it also carries the tar headers and
  // padding that the file sizes it is measured against do not. That is a few kilobytes on
  // a full card — invisible, until it renders as 100.01% and a bar overshooting its track.
  const fraction =
    data && data.bytesTotal > 0 ? Math.min(1, data.bytesDone / data.bytesTotal) : 0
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
    <div>
      <PageHeader
        title="Backup"
        subtitle="Copies new recordings off the dashcam while the car is on the driveway."
        actions={
          <>
            <Link className="btn" to="/settings?category=ingest">
              Settings
            </Link>
            <button
              className="btn"
              disabled={showTest.isPending}
              onClick={() => showTest.mutate()}
              title="Open this page on the dashcam's own screen right now"
            >
              {showTest.isPending ? 'Opening…' : 'Test car screen'}
            </button>
            {running ? (
              <button className="btn" disabled={stopping} onClick={() => cancel.mutate()}>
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

      {data?.state === 'disabled' && (
        <div className="card mb-6 px-5 py-4 text-sm text-content-muted">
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
        <div className="card mb-6 px-5 py-4 text-sm" role="status">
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

      {data?.recorderHealth && data.state !== 'disabled' && (
        <div
          className={`card mb-6 px-5 py-4 text-sm ${
            data.recorderHealthOk ? 'border-state-ok/40' : 'border-state-error/50'
          }`}
        >
          <div
            className={`font-medium ${
              data.recorderHealthOk ? 'text-state-ok' : 'text-state-error'
            }`}
          >
            {data.recorderHealthOk ? 'Recorder healthy' : 'Recorder check needs review'}
          </div>
          <div className="mt-1 break-words text-content-muted">{data.recorderHealth}</div>
          {data.recorderHealthAt && (
            <div className="mt-1 text-xs text-content-muted">
              Checked {formatRelative(data.recorderHealthAt)}
            </div>
          )}
        </div>
      )}

      {radio && (
        <div className={`card mb-6 px-5 py-4 text-sm ${radioToneClass}`}>
          <div className={`font-medium ${radioTitleClass}`}>{radio.title}</div>
          <div className="mt-1 text-content-muted">{radio.detail}</div>
          {radioStatus.data?.transition && !quietingNotice && (
            <div className="mt-2 space-y-0.5 text-xs text-content-faint">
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

      <div className="mb-6 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
        <StatTile
          label="Status"
          compact
          value={descriptor.label}
          hint={statusHint}
          tone={descriptor.tone}
        />
        <StatTile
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
        <StatTile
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
      </div>

      {!running && latest && (
        <div className="card mb-6 space-y-1 px-5 py-4 text-sm">
          <div className="font-medium">Last transfer · {backupRunLabel(latest)}</div>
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

      {running && data && !status.isError && (
        <div className="card mb-6 px-5 py-4">
          <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
              <span>{stopping || hold || recoveryBlocked || transitionBusy ? descriptor.label : PHASES[data.phase]}</span>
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
                  className={`badge ${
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

      {data?.lastError && !running && !data.wifiBandHold && !(data.spaceHold && hold) &&
        !(saved && (data.state === 'partial' || data.state === 'offline')) &&
        lastAttemptProblem(data, restored && data.lastStopReason === latest?.accounting?.stopReason &&
          (data.lastStopReason !== 'radio_recovery' || onlyRecoveryWarning(data.lastError))) && (
        <div className="card mb-6 px-5 py-4 text-sm">
          <div className="font-medium text-state-warn">Last attempt reported a problem</div>
          <div className="mt-1 break-words text-content-muted">{data.lastError}</div>
        </div>
      )}

      <DashcamTemperatureCard />
      <MaintenanceWakeCard />
      <MovementManifestCard />

      <div className="mb-3 mt-8 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">OBD telemetry</h2>
          <p className="mt-0.5 text-sm text-content-muted">
            Immutable drive bundles are copied separately and validated without holding up footage.
            Recovery scans retained archives for bundles missing after a restart or database restore.
          </p>
        </div>
        <button
          type="button"
          className="btn"
          disabled={rebuildObdStorage.isPending}
          onClick={() => {
            rebuildObdStorage.reset()
            rebuildObdStorage.mutate()
          }}
        >
          {rebuildObdStorage.isPending ? 'Recovering…' : 'Recover stored bundles'}
        </button>
      </div>

      {rebuildObdStorage.data && (
        <div className="card mb-4 border-state-ok/40 px-4 py-3 text-sm" role="status" aria-live="polite">
          <div className="font-medium text-state-ok">Stored bundle recovery complete</div>
          <div className="mt-1 text-content-muted">
            {rebuildObdStorage.data.registered.toLocaleString()} registered ·{' '}
            {rebuildObdStorage.data.duplicates.toLocaleString()} already known ·{' '}
            {rebuildObdStorage.data.quarantined.toLocaleString()} quarantined
          </div>
        </div>
      )}

      {rebuildObdStorage.isError && (
        <div className="card mb-4 border-state-error/50 px-4 py-3 text-sm" role="alert">
          <div className="font-medium text-state-error">Stored bundle recovery failed</div>
          <div className="mt-1 break-words text-content-muted">
            {rebuildObdStorage.error instanceof Error
              ? rebuildObdStorage.error.message
              : 'Something went wrong'}
          </div>
        </div>
      )}

      {obdStatus.isError ? (
        <ErrorState error={obdStatus.error} retry={() => obdStatus.refetch()} />
      ) : (
        <>
          <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-3 xl:grid-cols-5">
            <StatTile
              label="Logger state"
              compact
              value={loggerFreshness.current ? obdStatus.data?.logger?.state ?? 'Unknown' : loggerFreshness.label}
              hint={
                !loggerFreshness.current ? loggerFreshness.hint : obdStatus.data?.logger?.lastDriveFinishedAtUtc
                  ? `last drive ${formatRelative(obdStatus.data.logger.lastDriveFinishedAtUtc)}`
                  : 'best-effort status from the unit'
              }
              tone={
                loggerFreshness.current && (obdStatus.data?.logger?.ecuConnected === true ||
                (obdStatus.data?.logger?.ecuConnected === undefined &&
                  obdStatus.data?.logger?.state === 'ecu_online'))
                  ? 'busy'
                  : 'default'
              }
            />
            <StatTile
              label="Waiting on camera"
              value={String(obdStatus.data?.waitingOnUnit ?? 0)}
              hint="completed drive bundles"
              tone={(obdStatus.data?.waitingOnUnit ?? 0) > 0 ? 'warn' : 'ok'}
            />
            <StatTile
              label="Stored drives"
              value={String(obdStatus.data?.storedDriveCount ?? 0)}
              hint="validated and available locally"
              tone="ok"
            />
            <StatTile
              label="Duplicate acks"
              value={String(obdStatus.data?.duplicateCount ?? 0)}
              hint={
                (obdStatus.data?.copyThroughputMbs ?? 0) > 0
                  ? `last copy ${obdStatus.data?.copyThroughputMbs.toFixed(1)} MB/s`
                  : 'duplicate bundles are ignored safely'
              }
              tone="default"
            />
            <StatTile
              label="Failed bundles"
              value={String(obdStatus.data?.failedCount ?? 0)}
              hint="bundles requiring attention"
              tone={(obdStatus.data?.failedCount ?? 0) > 0 ? 'error' : 'ok'}
            />
            <StatTile
              label="Last completed drive"
              value={
                obdStatus.data?.lastCompletedDrive?.driveId ??
                obdStatus.data?.logger?.lastDriveId ??
                'None'
              }
              hint={
                obdStatus.data?.lastCompletedDrive?.driveFinishedAt
                  ? `finished ${formatRelative(obdStatus.data.lastCompletedDrive.driveFinishedAt)}`
                  : obdStatus.data?.logger?.lastDriveFinishedAtUtc
                    ? `unit ${formatRelative(obdStatus.data.logger.lastDriveFinishedAtUtc)}`
                    : 'no completed drive observed'
              }
              tone={obdStatus.data?.lastCompletedDrive ? 'ok' : 'default'}
            />
          </div>

          <ObdLoggerCard
            logger={obdStatus.data?.logger}
            checkedAt={obdStatus.data?.loggerCheckedAt}
            unitOnline={status.isError ? undefined : data?.unitOnline}
            backendInfo={systemInfo.data}
            backendInfoLoading={systemInfo.isPending}
            backendInfoError={systemInfo.isError}
            backendCheckedAt={systemInfo.dataUpdatedAt ? new Date(systemInfo.dataUpdatedAt).toISOString() : null}
          />

          <ObdWebhookStatus
            event={webhookEvents.data?.items[0]}
            loading={webhookEvents.isPending}
            error={webhookEvents.isError}
            checkedAt={webhookEvents.dataUpdatedAt ? new Date(webhookEvents.dataUpdatedAt).toISOString() : null}
          />

          <section className="card mb-6 overflow-hidden" aria-label="Head-unit OBD app activity">
            <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-5 py-4">
              <div>
                <h3 className="font-semibold">Head-unit activity</h3>
                <p className="mt-0.5 text-sm text-content-muted">
                  App-owned boot, connection, drive, handoff, and receipt evidence mirrored when
                  the car reaches home Wi-Fi.
                </p>
              </div>
              <span className="text-xs text-content-faint">
                {eventStream?.syncActive
                  ? eventStream.syncPhase === 'cleanup_pending' ? 'cleanup pending' : 'sync in progress'
                  : obdStatus.data?.eventStream?.lastReceivedAt
                  ? `synced ${formatRelative(obdStatus.data.eventStream.lastReceivedAt)}`
                  : obdEventItems.length > 0
                    ? 'waiting for the next device sync'
                  : obdStatus.data?.eventStream?.available
                    ? 'stream is empty'
                    : 'waiting for a compatible app'}
              </span>
            </div>
            <div className="p-5">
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
              {obdEvents.isPending ? (
                <Spinner label="Loading head-unit activity" className="py-8" />
              ) : obdEvents.isError ? (
                <ErrorState error={obdEvents.error} retry={() => obdEvents.refetch()} />
              ) : (
                <>
                  <ObdAppEventTimeline events={obdEventItems} />
                  {obdEventTotal > 0 && (
                    <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4 text-xs text-content-faint">
                      <span>
                        Showing {obdEventItems.length.toLocaleString()} of{' '}
                        {obdEventTotal.toLocaleString()} retained events
                      </span>
                      {obdEvents.hasNextPage && (
                        <button
                          type="button"
                          className="btn"
                          disabled={obdEvents.isFetchingNextPage}
                          onClick={() => obdEvents.fetchNextPage()}
                        >
                          {obdEvents.isFetchingNextPage ? 'Loading…' : 'Load earlier activity'}
                        </button>
                      )}
                    </div>
                  )}
                </>
              )}
            </div>
          </section>

          {obdStatus.data?.lastCopyError && (
            <div className="card mb-6 px-5 py-4 text-sm">
              <div className="font-medium text-state-warn">Last OBD problem</div>
              <div className="mt-1 break-words text-content-muted">
                {obdStatus.data.lastCopyError}
              </div>
            </div>
          )}
        </>
      )}

      {validateObd.data && (
        <div
          role="status"
          aria-live="polite"
          className={`card mb-4 px-4 py-3 text-sm ${
            validateObd.data.valid ? 'border-state-ok/40' : 'border-state-error/50'
          }`}
        >
          <div
            className={`font-medium ${
              validateObd.data.valid ? 'text-state-ok' : 'text-state-error'
            }`}
          >
            {validateObd.data.valid ? 'OBD bundle validated' : 'OBD bundle is still invalid'}
          </div>
          <div className="mt-1 break-words text-content-muted">
            {validateObd.data.valid
              ? `The retained archive passed validation. Current state: ${validateObd.data.bundle.state.replaceAll('_', ' ')}.`
              : (validateObd.data.bundle.lastError ??
                'The retained archive failed validation again. No data was deleted.')}
          </div>
        </div>
      )}

      {validateObd.isError && (
        <div
          role="alert"
          className="card mb-4 border-state-error/50 px-4 py-3 text-sm"
        >
          <div className="font-medium text-state-error">OBD validation request failed</div>
          <div className="mt-1 break-words text-content-muted">
            {validateObd.error instanceof Error ? validateObd.error.message : 'Something went wrong'}
          </div>
        </div>
      )}
      {obdBundles.isLoading && <Spinner label="Loading stored OBD bundles…" />}
      {obdBundles.isError && <ErrorState title="Could not load stored OBD bundles" error={obdBundles.error} retry={() => void obdBundles.refetch()} />}

      {obdBundles.data?.items.length ? (
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs uppercase tracking-wide text-content-faint">
                <th className="px-4 py-3 font-medium">Drive</th>
                <th className="px-4 py-3 font-medium">Samples</th>
                <th className="px-4 py-3 font-medium">State</th>
                <th className="px-4 py-3 font-medium"><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {obdBundles.data.items.map((bundle: OBDBundle) => (
                <tr key={bundle.id} className="border-t border-border">
                  <td className="whitespace-nowrap px-4 py-3">
                    {formatDateTime(bundle.driveStartedAt)}
                    <div className="max-w-56 truncate text-xs text-content-faint">
                      {bundle.driveId}
                    </div>
                  </td>
                  <td className="tabular px-4 py-3">{bundle.sampleCount}</td>
                  <td className="px-4 py-3">
                    <span
                      className={
                        bundle.state === 'stored'
                          ? 'text-state-ok'
                          : bundle.state === 'failed' || bundle.state === 'quarantined'
                            ? 'text-state-error'
                            : 'text-state-warn'
                      }
                    >
                      {bundle.state.replaceAll('_', ' ')}
                    </span>
                    {bundle.lastError && (
                      <div className="mt-0.5 max-w-md truncate text-xs text-content-faint">
                        {bundle.lastError}
                      </div>
                    )}
                    {!bundle.metadataTrusted && (
                      <div className="mt-0.5 text-xs text-content-faint">
                        Manifest untrusted — repair and validate before storage
                      </div>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-4 py-3 text-right">
                    <button
                      className="btn mr-2"
                      disabled={
                        validateObd.isPending ||
                        ['waiting_for_backup', 'copying', 'validating'].includes(
                          bundle.state,
                        )
                      }
                      onClick={() => {
                        validateObd.reset()
                        validateObd.mutate(bundle.id)
                      }}
                    >
                      {validateObd.isPending && validateObd.variables === bundle.id
                        ? 'Validating…'
                        : 'Validate'}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : obdBundles.data ? (
        <EmptyState title="No stored OBD bundles on this page" description="Completed drive bundles appear here after they are copied from the dashcam." />
      ) : null}
      {obdBundles.data && (
        <div className="mb-8">
          <Pagination
            page={obdBundles.data.page}
            pages={obdBundles.data.pages}
            total={obdBundles.data.total}
            onChange={setBundlePage}
          />
        </div>
      )}

      <h2 className="mb-3 text-lg font-semibold">Recent transfers</h2>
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
        <div className="card overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs uppercase tracking-wide text-content-faint">
                <th className="px-4 py-3 font-medium">When</th>
                <th className="px-4 py-3 font-medium">Result</th>
                <th className="px-4 py-3 font-medium" title="Found counts eligible clips seen across this run. Remaining uses the latest inventory, less confirmed saves.">Footage</th>
                <th className="px-4 py-3 font-medium">OBD bundles</th>
                <th className="px-4 py-3 font-medium">Transfer speed</th>
                <th className="px-4 py-3 font-medium">Camera and Wi-Fi</th>
              </tr>
            </thead>
            <tbody>
              {history.data.items.map((run) => (
                <tr key={run.id} className="border-t border-border">
                  <td className="whitespace-nowrap px-4 py-3">
                    <div>Started {formatDateTime(run.startedAt)}</div>
                    <div className="text-xs text-content-muted">Finished {formatDateTime(run.finishedAt)}</div>
                  </td>
                  <td className="px-4 py-3">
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
                  <td className="tabular whitespace-nowrap px-4 py-3">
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
                  <td className="tabular px-4 py-3">
                    {run.accounting?.obdCopied != null ? (
                      <>
                        <div>{run.accounting.obdCopied} saved · {formatBytes(run.accounting.obdCopiedBytes)}</div>
                        {!!run.accounting.obdDuplicates && <div>{run.accounting.obdDuplicates} already saved</div>}
                        {!!run.accounting.obdFailed && <div className="text-state-warn">{run.accounting.obdFailed} failed</div>}
                      </>
                    ) : 'Unknown'}
                  </td>
                  <td className="tabular whitespace-nowrap px-4 py-3">
                    <div title="Saved bytes divided by elapsed time including setup and checks.">
                      Overall {run.endToEndMbs != null ? `${run.endToEndMbs.toFixed(1)} MB/s` : '—'}
                    </div>
                    <div title="Footage archive bytes divided by time receiving them, including retries and staging writes.">
                      Receiving {run.footageReceiveMbs != null ? `${run.footageReceiveMbs.toFixed(1)} MB/s` : '—'}
                      {run.accounting?.receiveSeconds != null && <> over {formatDuration(run.accounting.receiveSeconds)}</>}
                    </div>
                  </td>
                  <td className="tabular whitespace-nowrap px-4 py-3">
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
  )
}
