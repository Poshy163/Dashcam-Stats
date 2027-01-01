import { memo, useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'

import { ObdLoggerCard } from '@/components/ObdLoggerCard'
import { BackupActivity } from '@/components/BackupActivity'
import { ObdWebhookStatus } from '@/components/ObdWebhookStatus'
import Spinner from '@/components/Spinner'
import { EmptyState, ErrorState, Pagination, StatTile } from '@/components/ui'
import { api } from '@/lib/api'
import type { OBDBundle } from '@/lib/api'
import { formatDateTime, formatRelative } from '@/lib/format'
import { listPage } from '@/lib/listFilters'
import { loggerEvidenceFreshness } from '@/lib/obdLoggerPresentation'

const bundleCell = 'tabular block min-w-0 before:text-xs before:font-semibold before:text-content-muted before:block before:content-[attr(data-label)] md:before:hidden md:table-cell md:px-4 md:py-3'

/** OBD history follows its own queries, independent of transfer progress polling. */
export const BackupObd = memo(function BackupObd({ unitOnline, invalidate }: {
  unitOnline?: boolean
  invalidate: () => void
}) {
  const [params, setParams] = useSearchParams()
  const bundlePage = listPage(params.get('bundle_page'))
  const [bundlesOpen, setBundlesOpen] = useState(bundlePage > 1)
  const [loggerOpen, setLoggerOpen] = useState(false)
  useEffect(() => {
    if (bundlePage > 1) setBundlesOpen(true)
  }, [bundlePage])
  const setBundlePage = (page: number) => {
    const next = new URLSearchParams(params)
    if (page > 1) next.set('bundle_page', String(page))
    else next.delete('bundle_page')
    setParams(next)
  }

  const obdStatus = useQuery({
    queryKey: ['obd-status'],
    queryFn: api.obd.status,
    refetchInterval: 10_000,
  })
  const systemInfo = useQuery({
    queryKey: ['system-info'], queryFn: api.system.info, staleTime: 60_000, enabled: loggerOpen,
  })
  const obdBundles = useQuery({
    queryKey: ['obd-bundles', bundlePage],
    queryFn: () => api.obd.bundles({ page: bundlePage, pageSize: 10 }),
    refetchInterval: bundlesOpen && bundlePage === 1 ? 15_000 : false,
  })
  const webhookEvents = useQuery({
    queryKey: ['obd-webhook-events'],
    queryFn: () => api.obd.events({ kind: 'ingest.webhook', pageSize: 1 }),
    enabled: loggerOpen,
    refetchInterval: loggerOpen ? 10_000 : false,
  })

  const validateObd = useMutation({
    mutationFn: (id: number) => api.obd.validate(id),
    onSuccess: invalidate,
  })
  const rebuildObdStorage = useMutation({ mutationFn: api.obd.rebuildStorage, onSuccess: invalidate })

  // Re-evaluate age on successful polls even when the producer report is unchanged.
  const loggerFreshness = loggerEvidenceFreshness(
    obdStatus.data?.logger?.updatedAtUtc, unitOnline, Math.max(Date.now(), obdStatus.dataUpdatedAt),
  )

  return (
    <>
      <details
        className="card mb-3"
        onToggle={e => setLoggerOpen(e.currentTarget.open)}
      >
        <summary className="cursor-pointer px-4 py-3 font-semibold">
          OBD telemetry
          <span className="ml-2 text-xs font-normal text-content-muted">
            {obdStatus.isError ? 'Status unavailable' : obdStatus.data?.lastCopyError ? 'Check last copy'
              : obdStatus.isPending ? 'Checking…' : `${(obdStatus.data?.storedDriveCount ?? 0).toLocaleString()} stored drives`}
          </span>
        </summary>
        {loggerOpen && (
          <div className="border-t border-border p-3">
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
                  unitOnline={unitOnline}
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

                {obdStatus.data?.lastCopyError && (
                  <div className="card mb-3 px-4 py-3 text-sm">
                    <div className="font-medium text-state-warn">Last OBD problem</div>
                    <div className="mt-1 break-words text-content-muted">
                      {obdStatus.data.lastCopyError}
                    </div>
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </details>

      <BackupActivity eventStream={obdStatus.data?.eventStream} />

      <details
        className="card mb-3 min-w-0"
        open={bundlesOpen}
        onToggle={e => {
          setBundlesOpen(e.currentTarget.open)
          if (e.currentTarget.open && bundlePage === 1) void obdBundles.refetch()
        }}
      >
        <summary className="cursor-pointer px-4 py-3 font-semibold">
          Stored OBD bundles
          <span className="ml-2 text-xs font-normal text-content-muted">
            {obdBundles.isError ? 'History unavailable' : 'Validation and recovery'}
          </span>
          {!!obdStatus.data?.failedCount && (
            <span className="ml-2 text-xs text-state-warn">{obdStatus.data.failedCount} failed</span>
          )}
        </summary>
        <div className="min-w-0 border-t border-border p-3">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
            <div>
              <h3 className="font-semibold">Bundle recovery</h3>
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
            <div className="relative min-w-0 overflow-x-auto">
              <table className="block w-full text-sm md:table">
                <thead className="sr-only md:not-sr-only md:table-header-group">
                  <tr className="text-left text-xs uppercase tracking-wide text-content-faint">
                    <th className="px-4 py-3 font-medium">Drive</th>
                    <th className="px-4 py-3 font-medium">Samples</th>
                    <th className="px-4 py-3 font-medium">State</th>
                    <th className="relative px-4 py-3 font-medium"><span className="sr-only">Actions</span></th>
                  </tr>
                </thead>
                <tbody className="block md:table-row-group">
                  {obdBundles.data.items.map((bundle: OBDBundle) => (
                    <tr key={bundle.id} className="grid gap-2 border-t border-border py-3 first:border-t-0 sm:grid-cols-2 md:table-row md:py-0">
                      <td data-label="Drive" className={`${bundleCell} md:whitespace-nowrap`}>
                        {formatDateTime(bundle.driveStartedAt)}
                        <div className="max-w-56 truncate text-xs text-content-faint">
                          {bundle.driveId}
                        </div>
                      </td>
                      <td data-label="Samples" className={bundleCell}>{bundle.sampleCount}</td>
                      <td data-label="State" className={bundleCell}>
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
                      <td data-label="Actions" className={`${bundleCell} md:whitespace-nowrap md:text-right`}>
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
        </div>
      </details>
    </>
  )
})
