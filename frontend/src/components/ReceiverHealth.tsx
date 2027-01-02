import type { IngestStatus, ReceiverInventory } from '@/lib/api'
import { formatDateTime, formatRelative } from '@/lib/format'

type Field = [keyof ReceiverInventory['values'], string]

const groups: [string, Field[]][] = [
  ['Android', [
    ['android', 'Release'], ['sdk', 'API level'], ['build', 'Q30 build'],
    ['kernel', 'Kernel'], ['patch', 'Security patch'], ['vendorPatch', 'Vendor patch'],
  ]],
  ['Bluetooth controller', [
    ['bluetooth', 'Adapter'], ['hci', 'HCI version'], ['revision', 'HCI revision'],
    ['lmp', 'LMP version'], ['subversion', 'LMP subversion'], ['manufacturer', 'Manufacturer ID'],
  ]],
  ['Wi-Fi', [
    ['chip', 'Connectivity platform'], ['driver', 'Driver'], ['firmware', 'Firmware'],
    ['country', 'Driver country'], ['apCountry', 'Reported hotspot country'],
  ]],
  ['Reported crashes', [
    ['btCrashes', 'Bluetooth'], ['halCrashes', 'Wi-Fi HAL'], ['apCrashes', 'Hotspot'],
    ['supplicantCrashes', 'Supplicant'], ['wificondCrashes', 'wificond'],
  ]],
]

export function ReceiverHealth({ status, requestFailed }: { status?: IngestStatus, requestFailed: boolean }) {
  const inventory = status?.radioInventory
  const watcher = status?.startupWatcher
  if (!status || status.state === 'disabled' || (!inventory && !watcher)) return null
  const offline = requestFailed || !status.unitOnline || status.unitObservationFresh === false
  const historical = offline || inventory?.stale
  const hasSample = !!inventory?.observedAt
  const watcherHistorical = offline || status.ignitionState !== 'off' || status.state === 'running'
  const watcherWarning = watcher && !watcherHistorical && ['mismatch', 'degraded', 'stale'].includes(watcher.state)
  const values = inventory?.values ?? {}

  return (
    <details className="card mb-3 px-4 py-3 text-sm">
      <summary className="cursor-pointer">
        <span className="font-semibold">Receiver health</span>
        <span className="ml-2 text-xs text-content-muted">
          {hasSample ? (
            <>{historical ? 'Last parked sample' : 'Parked sample'} {formatRelative(inventory.observedAt)}
              {inventory.state === 'partial' && ' · partial'}
            </>
          ) : inventory?.state === 'unavailable' ? 'Inventory unavailable' : 'Awaiting a parked check'}
          {watcher && watcher.checkedAt && (
            <span className={watcherWarning ? 'text-state-warn' : undefined}>
              {' · '}{watcherHistorical ? 'Last startup guard check' : 'Startup guard'} {watcher.state}
            </span>
          )}
        </span>
      </summary>
      {watcher && (
        <div className="mt-3 text-xs text-content-muted">
          <span className="font-semibold">Wi-Fi startup guard</span>
          {watcher.checkedAt ? (
            <> · {watcher.state} at {formatDateTime(watcher.checkedAt)}
              {watcher.versionCode != null && <> · installed build {watcher.versionCode}</>}
              {watcher.watcherVersionCode != null && <> · watcher build {watcher.watcherVersionCode}</>}
              {watcher.ageSeconds != null && <> · heartbeat age at check {watcher.ageSeconds}s</>}
            </>
          ) : ' · no check recorded'}
        </div>
      )}
      {hasSample && (
        <>
          <div className="mt-2 text-xs text-content-muted">
            Sampled {formatDateTime(inventory.observedAt)} while parked.
            {historical && ' Historical readings only.'}
            {inventory.state === 'unavailable' && ' The latest refresh failed.'}
          </div>
          <div className="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            {groups.map(([title, fields]) => (
              <section key={title}>
                <h3 className="mb-2 text-xs font-semibold">{title}</h3>
                <dl className="space-y-1 text-xs">
                  {fields.map(([key, label]) => (
                    <div key={key} className="flex justify-between gap-2">
                      <dt className="text-content-muted">{label}</dt>
                      <dd className="break-all font-mono">{values[key] ?? '—'}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            ))}
          </div>
          <p className="mt-3 text-xs text-content-muted">
            Dashes mean unavailable. Crash counters cover each service’s reporting period and can reset.
            Controller versions describe the local radio. They cannot confirm a phone connection.
          </p>
        </>
      )}
    </details>
  )
}
