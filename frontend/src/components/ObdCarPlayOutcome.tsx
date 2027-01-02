import { useQuery } from '@tanstack/react-query'

import { ErrorState } from '@/components/ui'
import { api, type CarPlayMilestone, type OBDCarPlayOutcome } from '@/lib/api'
import { formatDateTime } from '@/lib/format'

const outcomes: Record<OBDCarPlayOutcome['status'], string> = {
  carplay_video: 'Saved phone handshake and ZLink video confirmed',
  carplay_session: 'Saved phone handoff and ZLink video session observed. Frame output unconfirmed.',
  zlink_video: 'ZLink decoded video. Saved phone handoff unconfirmed.',
  decoder_observed: 'ZLink opened a video decoder. Video output unconfirmed.',
  phone_handshake: 'Saved phone reached ZLink. Video unconfirmed.',
  saved_phone_joined: 'Saved phone joined the hotspot. Video unconfirmed.',
  unknown: 'CarPlay outcome unknown',
}

const actions = {
  early_retry: 'Reconnect requested',
  waiting_connect: 'Connect requested',
  waiting_cycle: 'Disconnect and reconnect requested',
}

const stages = { early: 'Early check', plan: 'Retry plan', late: 'Waiting check', stalled: 'Stall check', silent: 'Extended connection check' }
const reasons: Record<string, string> = {
  ready: 'Retry scheduled',
  requested: 'Phone request sent',
  handshake: 'No qualifying handshake',
  progress: 'Waiting state unconfirmed',
  lease: 'No eligible phone lease',
  stalled: 'No confirmed stall',
  recent: 'Recent attempt still within grace period',
  activity: 'Phone or connection state changed',
  peer_busy: 'Phone busy or unavailable',
  peer: 'Phone check inconclusive',
  projection: 'Could not verify that projection was idle',
  foreground: 'Foreground check blocked the retry',
  bluetooth: 'Bluetooth availability unconfirmed',
  backup: 'Backup in progress',
  ignition: 'Ignition on unconfirmed',
  decoder: 'Could not rule out a video session',
  identity: 'Saved phone identity unverified',
  gate: 'Helper unavailable or disabled',
  phone: 'Phone request unconfirmed',
  clock: 'Outside the timing window or clock changed',
  unknown: 'Check inconclusive',
}

const evidenceLabels: Record<string, string> = {
  enrolled: 'Enrollment file matched',
  saved_present: 'Saved Wi-Fi address present',
  iap: 'Apple service attempt seen',
  lease: 'Lease seen by watcher',
  progress: 'Connection activity',
  decoder: 'Decoder activity',
  recent: 'Recent attempt',
  expired: 'Attempt expired',
  watchdog: 'Watchdog active',
  clock: 'Timing uncertain',
  no_video: 'No video observed',
  no_progress: 'No connection progress observed',
  disabled: 'Helper disabled',
  foreground: 'Foreground check',
  unknown: 'Evidence incomplete',
  backup: 'Backup in progress',
  phone: 'Phone state checked',
  activity: 'Connection activity',
  off: 'Off',
  idle: 'Idle',
  busy: 'Busy',
  saved_missing: 'Saved Wi-Fi address missing',
  saved_invalid: 'Saved Wi-Fi address invalid',
  saved_conflict: 'Saved address conflicts with enrollment',
  no_identity: 'Phone enrollment unverified',
  no_lease: 'No new lease in the available history',
  no_anchor: 'Power-on record unavailable',
  no_iap: 'No Apple service attempt seen',
  iap_active: 'Apple service announced',
  ambiguous: 'Overlapping or ambiguous activity',
  renewed: 'Lease renewed',
  closed: 'Socket closed',
  minute_wait: 'Socket event about a minute after the Apple attempt',
  discovery: 'Bluetooth discovery active',
  discovery_unknown: 'Discovery state unknown',
  link_changing: 'Bluetooth link changing',
  defer_cycle: 'Reconnect deferred',
  rfcomm: 'RFCOMM connection error',
  handoff_wait: 'Waiting for the Apple handoff',
  long_wait: 'Extended wait after Wi-Fi joined',
  timeout: 'Evidence collection timed out',
  projection: 'Projection flag on',
}

function signalText(signal: string) {
  const offset = /^(iap|lease|closed|due)_s=(\d{1,3})$/.exec(signal)
  if (!offset?.[1]) return Object.hasOwn(evidenceLabels, signal) ? evidenceLabels[signal] : undefined
  const names: Record<string, string> = { iap: 'Apple attempt', lease: 'Lease', closed: 'Socket close', due: 'Retry due' }
  return `${names[offset[1]]} at ~+${offset[2]} s`
}

function projectionLabel(active: boolean | null) {
  if (active == null) return 'Unknown'
  return active ? 'On' : 'Off'
}

function timing(mark: CarPlayMilestone | null) {
  if (mark && mark.afterIgnitionS < 0) return 'At ignition'
  return mark ? `+${mark.afterIgnitionS.toLocaleString(undefined, { maximumFractionDigits: 1 })} s` : 'Unobserved'
}

export function ObdCarPlayOutcome({ driveId }: { driveId: string }) {
  const query = useQuery({
    queryKey: ['obd-carplay-outcome', driveId],
    queryFn: () => api.obd.carplayOutcome(driveId),
  })
  if (query.isError) return <ErrorState title="Couldn’t load CarPlay outcome" error={query.error} retry={() => query.refetch()} />
  const data = query.data
  const projection = data?.projectionSamples ?? []
  const firstActive = projection.find(sample => sample.active)
  const requestSeen = data?.recoveryChecks?.some(check => check.reason === 'requested')
  const requestStatus = requestSeen ? 'Request observed' : data?.recoveryChecks?.length ? 'No recorded request' : 'Unconfirmed'
  const identityProblem = data?.recoveryChecks?.some(check =>
    check.reason === 'identity' || check.signals?.some(signal =>
      ['saved_missing', 'saved_invalid', 'saved_conflict', 'no_identity'].includes(signal)))

  return <section className="card p-4 sm:p-5">
    <h2 className="section-title">Wireless CarPlay</h2>
    {!data ? <p className="mt-2 text-sm">Loading CarPlay evidence…</p> : <>
      <p className="mt-2 font-medium">{outcomes[data.status]}</p>
      {!data.ignitionAt ? <p className="mt-1 text-xs text-content-muted">
        The logger could not link this recording to one ignition start.
      </p> : <>
        <p className="mt-1 text-xs text-content-muted">Time since ignition at {formatDateTime(data.ignitionAt)}.</p>
        <dl className="mt-3 grid max-w-xl grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-x-5 gap-y-1 text-sm">
          <dt>Hotspot active</dt><dd>{timing(data.hotspot)}</dd>
          <dt>Saved phone received an address</dt><dd>{!data.savedPhoneLease && identityProblem ? 'Phone identity unverified' : timing(data.savedPhoneLease)}</dd>
          <dt>Apple service attempt</dt><dd>{timing(data.phoneHandshake)}</dd>
          {!!data.socketWaits?.length && <>
            <dt>Socket events near one minute</dt>
            <dd>{data.socketWaits.map(wait => <div key={wait.at}>
              {wait.event === 'eof' ? 'Socket closed' : 'Socket error'} {wait.durationS.toFixed(3)} s after the Apple attempt
            </div>)}</dd>
          </>}
          <dt>CarPlay handoff</dt><dd>{timing(data.phoneHandoff)}</dd>
          {(projection.length > 0 || data.watcherObserved) && <>
            <dt>Recovery watcher</dt><dd>{data.watcherObserved ? 'Observed' : 'Unconfirmed'}</dd>
          </>}
          {projection.length > 0 && <>
            <dt>Vendor projection flag</dt>
            <dd>{firstActive ? `First on at ${timing(firstActive)}` : projection.some(sample => sample.active === false) ? 'Off when observed' : 'Unknown'}</dd>
          </>}
          <dt>ZLink video decoder start (estimated)</dt><dd>{timing(data.videoSession)}</dd>
          <dt>Phone recovery helper</dt><dd>{data.helper ? `${actions[data.helper.action]} at ${timing(data.helper)}` : requestStatus}</dd>
          {data.retryDue && <>
            <dt>Scheduled retry</dt><dd>{timing(data.retryDue)}{data.retryDue.outsideWindow && ' (outside the observed drive)'}</dd>
          </>}
        </dl>
        {projection.length > 0 && <details className="mt-3 text-sm">
          <summary className="cursor-pointer">Projection flag samples ({projection.length})</summary>
          <p className="mt-1 text-xs text-content-muted">The Android flag alone cannot confirm video or a working phone connection.</p>
          <ol className="mt-1 space-y-1">
            {projection.map(sample => <li key={`${sample.at}-${sample.active}-${sample.checkpointS}`}>
              {timing(sample)} · {projectionLabel(sample.active)}
              {sample.checkpointS != null && <span className="text-content-muted"> · {sample.checkpointS} s check</span>}
            </li>)}
          </ol>
          {!!data.missedCheckpointsS?.length && <p className="mt-1 text-xs text-content-muted">Missed checks at {data.missedCheckpointsS.join(', ')} s.</p>}
        </details>}
        {!!data.recoveryChecks?.length && <details className="mt-3 text-sm">
          <summary className="cursor-pointer">Recovery checks ({data.recoveryChecks.length})</summary>
          <ol className="mt-1 space-y-1">
            {data.recoveryChecks.map(check => <li key={`${check.stage}-${check.at}-${check.reason}`}>
              <span className="font-medium">{stages[check.stage]} at {timing(check)}</span> · {reasons[check.reason] ?? reasons.unknown}
              {check.signals?.some(signalText) && <p className="text-xs text-content-muted">
                {check.signals.map(signalText).filter(Boolean).join(' · ')}
              </p>}
            </li>)}
          </ol>
        </details>}
        {data.videoSession?.releaseScope === 'shutdown' && <p className="mt-2 text-xs text-content-muted">
          Android released the decoder {data.videoSession.releaseAfterStopS.toFixed(1)} s after ignition off.
        </p>}
        {data.videoSession?.releaseScope === 'cross_ignition' && <p className="mt-2 text-xs text-content-muted">
          The decoder stayed open across another ignition. Its output cannot be assigned to one drive.
        </p>}
        {data.videoSession?.releaseScope === 'outside_window' && <p className="mt-2 text-xs text-content-muted">
          The decoder closed beyond the verified window. Its output cannot be assigned to this drive.
        </p>}
        {data.videoSession && <p className="mt-2 text-xs text-content-muted">
          The decoder start is calculated from its completed session. The first frame shown on screen was not measured.
        </p>}
      </>}
    </>}
  </section>
}
