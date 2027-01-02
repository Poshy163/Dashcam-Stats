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

const stages = { early: 'Early check', plan: 'Retry plan', late: 'Waiting check', stalled: 'Stall check' }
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

function timing(mark: CarPlayMilestone | null) {
  return mark ? `+${mark.afterIgnitionS.toLocaleString(undefined, { maximumFractionDigits: 1 })} s` : 'Unobserved'
}

export function ObdCarPlayOutcome({ driveId }: { driveId: string }) {
  const query = useQuery({
    queryKey: ['obd-carplay-outcome', driveId],
    queryFn: () => api.obd.carplayOutcome(driveId),
  })
  if (query.isError) return <ErrorState title="Couldn’t load CarPlay outcome" error={query.error} retry={() => query.refetch()} />
  const data = query.data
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
          <dt>Saved phone received an address</dt><dd>{timing(data.savedPhoneLease)}</dd>
          <dt>Saved phone handshake</dt><dd>{timing(data.phoneHandshake)}</dd>
          <dt>CarPlay handoff</dt><dd>{timing(data.phoneHandoff)}</dd>
          <dt>ZLink video decoder start (estimated)</dt><dd>{timing(data.videoSession)}</dd>
          <dt>Phone recovery helper</dt><dd>{data.helper ? `${actions[data.helper.action]} at ${timing(data.helper)}` : 'No recorded request'}</dd>
          {data.retryDue && <>
            <dt>Scheduled retry</dt><dd>{timing(data.retryDue)}{data.retryDue.outsideWindow && ' (outside the observed drive)'}</dd>
          </>}
        </dl>
        {!!data.recoveryChecks?.length && <details className="mt-3 text-sm">
          <summary className="cursor-pointer">Recovery checks ({data.recoveryChecks.length})</summary>
          <ol className="mt-1 space-y-1">
            {data.recoveryChecks.map(check => <li key={`${check.stage}-${check.at}-${check.reason}`}>
              <span className="font-medium">{stages[check.stage]} at {timing(check)}</span> · {reasons[check.reason] ?? reasons.unknown}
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
