import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'

import Spinner from '@/components/Spinner'
import { ErrorState, PageHeader } from '@/components/ui'
import { DISPLAY_SETTINGS_KEY, useDisplaySettings } from '@/lib/useDisplaySettings'
import { api, ApiError, type ArchiveHistory, type HevcArchiveStatus } from '@/lib/api'
import { cn } from '@/lib/cn'
import { formatBytes, formatDate, formatDateTime, formatDuration, formatRelative } from '@/lib/format'
import { invalidateAnalysisQueries } from '@/lib/queryInvalidation'
import type { RetentionPlan, SettingDef } from '@/lib/types'
import { removeSavedDraft } from '@/lib/settingsDraft'
import { clearSettingError, settingControlId, settingsErrorSummary, settingsSaveErrors } from '@/lib/settingsErrors'

const changesRetention = (key: string) => key.startsWith('storage.') ||
  key.startsWith('journeys.') || key === 'general.footage_dir'

const retentionLabels = { size: 'Storage limit', idle: 'Static clips', parked: 'Parked sessions' }

export default function Settings() {
  const client = useQueryClient()
  // The category lives in the URL so other pages can link straight to their own settings
  // — the Backup page does — and so a reload keeps you where you were.
  const [params, setParams] = useSearchParams()
  const active = params.get('category') ?? 'general'
  const setActive = (key: string) => setParams({ category: key }, { replace: true })
  const [dirty, setDirty] = useState<Record<string, unknown>>({})
  const latestDraft = useRef(dirty)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [saved, setSaved] = useState(false)
  const [focusError, setFocusError] = useState<string | null>(null)
  const errorSummaryRef = useRef<HTMLElement>(null)

  const query = useQuery({ queryKey: ['settings'], queryFn: api.settings.get })
  const plan = useMutation({ mutationFn: api.retention.plan })
  const retentionDirty = Object.keys(dirty).some(changesRetention)

  useEffect(() => { latestDraft.current = dirty }, [dirty])
  useEffect(() => {
    if (!focusError || typeof document === 'undefined') return
    const id = settingControlId(focusError)
    const control = document.getElementById(id)
    const target = control && !control.matches(':disabled')
      ? control
      : document.getElementById(`${id}-field`)
    if (!target) return
    target.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
    target.focus({ preventScroll: true })
    setFocusError(null)
  }, [active, focusError, query.data])

  const save = useMutation({
    mutationFn: (submitted: Record<string, unknown>) => api.settings.update(submitted),
    onMutate: (submitted) => {
      if (Object.keys(submitted).some(changesRetention)) plan.reset()
      setSaved(false)
      setErrors((current) => clearSettingError(current, '_'))
    },
    onSuccess: (categories, submitted) => {
      setDirty((current) => removeSavedDraft(current, submitted))
      setErrors({})
      setSaved(true)
      setTimeout(() => setSaved(false), 3000)
      client.setQueryData(['settings'], categories)
      if (Object.keys(submitted).some(key => key.startsWith('storage.hevc_'))) {
        void client.invalidateQueries({ queryKey: ['retention', 'hevc'] })
      }
      void client.invalidateQueries({ queryKey: DISPLAY_SETTINGS_KEY })
      client.invalidateQueries({ queryKey: ['status'] })
      client.invalidateQueries({ queryKey: ['system-hardware'] })
    },
    onError: (error: Error & { detail?: unknown }, submitted) => {
      // The API names the offending key, so surface it against that field.
      const message = error.message ?? 'Could not save settings'
      setErrors((current) => ({ ...current, ...settingsSaveErrors(message, submitted, latestDraft.current) }))
    },
  })

  const reset = useMutation({
    mutationFn: (key: string) => api.settings.reset([key]),
    onMutate: (key) => { if (changesRetention(key)) plan.reset() },
    onSuccess: (categories, key) => {
      client.setQueryData(['settings'], categories)
      if (key.startsWith('storage.hevc_')) void client.invalidateQueries({ queryKey: ['retention', 'hevc'] })
      void client.invalidateQueries({ queryKey: DISPLAY_SETTINGS_KEY })
      // A saved default must also replace this field's unsaved draft. Otherwise the
      // draft hides the reset and the next Save silently writes the old value back.
      setDirty((current) => {
        const next = { ...current }
        delete next[key]
        return next
      })
      setErrors((current) => clearSettingError(current, key))
      void client.invalidateQueries({ queryKey: ['status'] })
      void client.invalidateQueries({ queryKey: ['system-hardware'] })
    },
    onError: (error, key) => {
      setErrors((current) => ({ ...current, [key]: error.message }))
    },
  })

  useEffect(() => {
    if (!save.isError && !reset.isError) return
    errorSummaryRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
    errorSummaryRef.current?.focus({ preventScroll: true })
  }, [save.isError, save.submittedAt, reset.isError, reset.submittedAt])

  const refreshQueueAndAnalysis = () => {
    void client.invalidateQueries({ queryKey: ['jobs'] })
    // One key, which the Queue page and the shell's nav badge both observe. It used to be
    // two, and a reset that forgot the second left that page showing the previous run's
    // figures until its next poll.
    void client.invalidateQueries({ queryKey: ['queue-stats'] })
    void invalidateAnalysisQueries(client)
  }

  const scanNow = useMutation({ mutationFn: api.scan.now, onSuccess: refreshQueueAndAnalysis })
  const processNew = useMutation({
    mutationFn: api.scan.processNew,
    onSuccess: refreshQueueAndAnalysis,
  })
  const [reprocessStage, setReprocessStage] = useState('everything')
  const previewReprocess = useMutation({
    mutationFn: (target: 'failed' | 'outdated') =>
      api.scan.previewReprocess([reprocessStage], target === 'failed', target === 'outdated'),
  })
  const reprocessAll = useMutation({
    mutationFn: ({ onlyFailed = false, onlyOutdated = false }: { onlyFailed?: boolean; onlyOutdated?: boolean }) =>
      api.scan.reprocessAll([reprocessStage], onlyFailed, onlyOutdated),
    onSuccess: refreshQueueAndAnalysis,
  })
  const restore = useMutation({ mutationFn: api.system.restore })
  const createBackup = useMutation({
    mutationFn: api.system.createBackup,
    retry: false,
    onSuccess: () => { void client.invalidateQueries({ queryKey: ['system-database'] }) },
  })
  // Two mutations, because they are two different actions and the panel used to offer only
  // the first under a label that read as the second. "Run Now" called /retention/plan,
  // which evaluates and deletes nothing — so with deletion switched on, a user who pressed
  // it and saw a candidate list reasonably concluded the cleanup had run. It had not, and
  // there was no way to trigger one from the UI at all.
  const runRetention = useMutation({
    mutationFn: api.retention.run,
    // Consume each preview once, even if the request times out after starting.
    onMutate: () => plan.reset(),
    // A run really unlinks footage and marks those recordings deleted, so every derived
    // view is describing files that are gone — thumbnails included. `invalidateAnalysisQueries`
    // already covers 'status'.
    onSuccess: () => {
      void invalidateAnalysisQueries(client)
    },
  })
  const retentionPending = plan.isPending || runRetention.isPending

  const hardware = useQuery({
    queryKey: ['system-hardware'],
    queryFn: api.system.hardware,
    enabled: active === 'advanced',
  })
  const database = useQuery({
    queryKey: ['system-database'],
    queryFn: api.system.database,
    enabled: active === 'advanced',
  })
  const snapshots = database.isError ? undefined : database.data?.localBackups
  const downloads = database.data?.downloads ?? []
  const availableDownloads = createBackup.data && !downloads.some(d => d.id === createBackup.data?.id)
    ? [createBackup.data, ...downloads] : downloads
  const systemInfo = useQuery({ queryKey: ['system-info'], queryFn: api.system.info, enabled: active === 'advanced' })

  if (query.isLoading) return <Spinner label="Loading settings…" className="py-24" />
  if (query.isError) return <ErrorState error={query.error} retry={() => query.refetch()} />
  if (!query.data) return null

  const categories = query.data
  const category = categories.find((c) => c.key === active) ?? categories[0]!
  const dirtyCount = Object.keys(dirty).length
  const errorSummary = settingsErrorSummary(errors, categories)

  // A setting gated by an unticked boolean is shown but disabled, so the dependency is
  // visible rather than the control just silently doing nothing.
  const settings = new Map(categories.flatMap(c => c.settings.map(s => [s.key, s] as const)))
  const valueOf = (key: string): unknown => key in dirty ? dirty[key] : settings.get(key)?.value
  // A selected Intel encoder still depends on the archive itself being enabled.
  const unmetRequirement = (setting: SettingDef): string | undefined => {
    const seen = new Set<string>()
    let key = setting.requires
    while (key) {
      if (!valueOf(key) || seen.has(key)) return settings.get(key)?.label ?? key
      seen.add(key)
      key = settings.get(key)?.requires ?? null
    }
  }

  return (
    <div className="space-y-4 pb-24">
      <PageHeader
        title="Settings"
        subtitle="Saved changes take effect without restarting the container."
      />

      {errorSummary.length > 0 && (
        <section ref={errorSummaryRef} tabIndex={-1} className="card border-state-error/50 p-4" role="alert" aria-labelledby="settings-error-title">
          <h2 id="settings-error-title" className="font-semibold text-state-error">Settings need attention</h2>
          <p className="mt-1 text-sm text-content-muted">
            {dirtyCount > 0 ? 'Your unsaved changes have been kept.' : 'Review the problem below and try again.'}
          </p>
          <ul className="mt-3 space-y-2 text-sm">
            {errorSummary.map(({ key, message, category: errorCategory, setting }) => (
              <li key={key}>
                {errorCategory && setting ? (
                  <button
                    type="button"
                    className="text-left font-medium text-accent underline"
                    onClick={() => {
                      setActive(errorCategory.key)
                      setFocusError(key)
                    }}
                  >
                    {errorCategory.label} · {setting.label}
                  </button>
                ) : key !== '_' ? <span className="font-medium">{key} (not available in this view)</span> : null}
                <p className="mt-0.5 text-state-error">{message}</p>
              </li>
            ))}
          </ul>
        </section>
      )}

      {[
        { title: 'Could not scan footage', mutation: scanNow },
        { title: 'Could not queue new footage', mutation: processNew },
        { title: 'Could not reprocess footage', mutation: reprocessAll },
        { title: 'Could not preview reprocessing', mutation: previewReprocess },
        { title: 'Could not preview retention', mutation: plan },
        { title: runRetention.error instanceof ApiError && runRetention.error.status === 409
          ? 'Cleanup preview changed. Preview again before running.' : 'Could not run retention', mutation: runRetention },
      ].map(({ title, mutation }) => mutation.isError && <ErrorState key={title} title={title} error={mutation.error} />)}

      <div className="grid gap-5 md:grid-cols-[13rem_minmax(0,1fr)]">
        <nav aria-label="Settings categories" className="card flex h-fit gap-1 overflow-x-auto p-2 md:sticky md:top-24 md:flex-col">
          {categories.map((c) => {
            const errorCount = c.settings.filter((setting) => errors[setting.key]).length
            return (
            <button
              key={c.key}
              onClick={() => setActive(c.key)}
              aria-pressed={c.key === category.key}
              aria-label={errorCount > 0 ? `${c.label}, ${errorCount} error${errorCount === 1 ? '' : 's'}` : undefined}
              className={cn(
                'min-h-10 whitespace-nowrap rounded-lg px-3 py-2 text-left text-sm transition-colors',
                c.key === category.key
                  ? 'bg-accent-muted font-medium text-accent'
                  : 'text-content-muted hover:bg-surface-sunken hover:text-content',
              )}
            >
              {c.label}
              {errorCount > 0 && (
                <span aria-hidden="true" className="ml-2 rounded bg-state-error/15 px-1.5 py-0.5 text-xs text-state-error">
                  {errorCount} error{errorCount === 1 ? '' : 's'}
                </span>
              )}
            </button>
            )
          })}
        </nav>

        <div className="space-y-4">
          <section className="card p-5 sm:p-6">
            <h2 className="text-lg font-semibold tracking-tight">{category.label}</h2>
            {category.description && <p className="hint mt-0.5">{category.description}</p>}
            {category.key === 'storage' && category.settings.some(s => s.key === 'storage.hevc_enabled') && (
              <HevcArchivePanel />
            )}

            <div className="mt-4 space-y-4">
              {category.settings.map((setting) => (
                <Field
                  key={setting.key}
                  setting={setting}
                  value={valueOf(setting.key)}
                  // Read-only settings are ones the app derives and writes for itself, so
                  // the box is shown but not typed into — the API refuses the write anyway,
                  // and an editable field that always fails to save is worse than none.
                  disabled={reset.isPending || setting.read_only || (changesRetention(setting.key) && runRetention.isPending)}
                  requirement={unmetRequirement(setting)}
                  error={errors[setting.key]}
                  resetDisabled={save.isPending}
                  onChange={(v) => {
                    if (changesRetention(setting.key)) plan.reset()
                    setDirty((d) => ({ ...d, [setting.key]: v }))
                    setErrors((current) => clearSettingError(current, setting.key))
                    setSaved(false)
                  }}
                  onReset={() => {
                    if (setting.dangerous && (setting.default === true || setting.default === 'delete') &&
                      !window.confirm(`Reset “${setting.label}” to its enabled default now? This takes effect immediately and can permanently delete footage.`)) return
                    reset.mutate(setting.key)
                  }}
                />
              ))}
            </div>
          </section>

          {category.key === 'scanner' && (
            <section className="card flex flex-wrap gap-2 p-4">
              <button className="btn" onClick={() => scanNow.mutate()} disabled={scanNow.isPending}>
                {scanNow.isPending ? 'Scanning…' : 'Scan Now'}
              </button>
              <button className="btn" onClick={() => processNew.mutate()} disabled={processNew.isPending}>
                Process New Footage
              </button>
              {scanNow.data && (
                <p className="hint w-full">
                  Saw {scanNow.data.seen} files, {scanNow.data.new} new,{' '}
                  {scanNow.data.queued} queued for processing
                  {scanNow.data.unsettled > 0 && (
                    <>
                      {' '}&mdash; {scanNow.data.unsettled} skipped as still being written
                    </>
                  )}
                  {scanNow.data.damagedHidden > 0 && (
                    <> &mdash; {scanNow.data.damagedHidden} damaged hidden</>
                  )}
                  {scanNow.data.damagedDeleted > 0 && (
                    <> &mdash; {scanNow.data.damagedDeleted} damaged deleted</>
                  )}
                  {scanNow.data.damagedDeleteBlocked > 0 && (
                    <>
                      {' '}&mdash; {scanNow.data.damagedDeleteBlocked} deletion blocked and
                      hidden instead
                    </>
                  )}
                  {scanNow.data.damagedRestored > 0 && (
                    <>
                      {' '}&mdash; {scanNow.data.damagedRestored} playable recordings restored
                    </>
                  )}
                  .
                </p>
              )}

              <div className="w-full border-t border-border pt-3">
                <div className="label mb-1 text-xs">Reprocess existing footage</div>
                <p className="hint mb-2">
                  Preview a targeted rerun to see how many clips and later stages it will affect.
                  Repeating telemetry can also repeat detection, plates and summaries.
                </p>
                <p className="hint mb-2">
                  <strong>Reprocess all footage</strong> starts again: the queue is emptied,
                  anything in flight is stopped, the counts reset, and it is rebuilt from
                  the footage — every missing thumbnail first, then the full analysis oldest
                  first. The other two add to the existing queue and leave the rest of it
                  alone.
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <select
                    aria-label="Analysis stages to reprocess"
                    className="input w-auto"
                    value={reprocessStage}
                    disabled={reprocessAll.isPending}
                    onChange={(e) => {
                      previewReprocess.reset()
                      reprocessAll.reset()
                      setReprocessStage(e.target.value)
                    }}
                  >
                    <option value="everything">Everything</option>
                    <option value="metadata">From metadata</option>
                    <option value="telemetry">From telemetry</option>
                    <option value="detection">Object detection</option>
                    <option value="plates">Licence plate detection</option>
                  </select>
                  <button
                    className="btn"
                    onClick={() => {
                      // It discards the queue, including work in progress, so it asks.
                      if (
                        window.confirm(
                          'Clear the processing queue and rebuild it from the footage?\n\n' +
                            'Anything currently processing is stopped, waiting and failed ' +
                            'jobs are discarded, and every recording is queued again — ' +
                            'missing thumbnails first, then full analysis oldest first. ' +
                            'No footage or history is deleted.',
                        )
                      ) {
                        previewReprocess.reset()
                        reprocessAll.mutate({})
                      }
                    }}
                    disabled={reprocessAll.isPending}
                  >
                    Reprocess all footage
                  </button>
                  <button
                    className="btn"
                    onClick={() => { reprocessAll.reset(); previewReprocess.mutate('failed') }}
                    disabled={reprocessAll.isPending || previewReprocess.isPending}
                  >
                    Preview failed clips
                  </button>
                  <button
                    className="btn btn-primary"
                    onClick={() => { reprocessAll.reset(); previewReprocess.mutate('outdated') }}
                    disabled={reprocessAll.isPending || previewReprocess.isPending}
                  >
                    Preview outdated clips
                  </button>
                </div>
                {previewReprocess.isPending && <Spinner label="Checking affected clips…" />}
                {previewReprocess.data && (
                  <div className="mt-3 space-y-2 rounded border border-border p-3 text-sm">
                    <p role="status">
                      Preview of {previewReprocess.variables} clips · {previewReprocess.data.matched?.toLocaleString() ?? 'Unknown'} matched
                      {' · '}{previewReprocess.data.skipped?.toLocaleString() ?? 'Unknown'} skipped
                    </p>
                    <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs tabular">
                      {Object.entries(previewReprocess.data.stageCounts ?? {}).map(([name, count]) => (
                        <li key={name} className="capitalize">{name.replaceAll('_', ' ')} · {count.toLocaleString()}</li>
                      ))}
                    </ul>
                    <p className="hint">Counts can change if processing continues. {previewReprocess.data.paused && 'The queue will stay paused.'}</p>
                    <button className="btn btn-primary" disabled={!previewReprocess.data.matched || reprocessAll.isPending}
                      onClick={() => {
                        const target = previewReprocess.variables
                        previewReprocess.reset()
                        reprocessAll.mutate({ onlyFailed: target === 'failed', onlyOutdated: target === 'outdated' })
                      }}>
                      Queue {previewReprocess.variables} clips
                    </button>
                  </div>
                )}
                {reprocessAll.isPending && <Spinner label="Updating the queue…" />}
                {reprocessAll.data && (
                  <p className="hint mt-2">
                    {reprocessAll.data.reset ? (
                      <>
                        Queue rebuilt: {reprocessAll.data.queued} recordings,{' '}
                        {reprocessAll.data.thumbnailsQueued ?? 0} of them queued for a
                        thumbnail first. Cleared{' '}
                        {Object.values(reprocessAll.data.cleared ?? {}).reduce(
                          (total, n) => total + n,
                          0,
                        )}{' '}
                        old jobs
                        {(reprocessAll.data.aborted ?? 0) > 0 &&
                          ` and stopped ${reprocessAll.data.aborted} in flight`}
                        .{' '}
                        {reprocessAll.data.paused
                          ? 'The queue is paused — resume it to start.'
                          : 'Watch progress on the Queue page.'}
                      </>
                    ) : (
                      <>
                        Queued {reprocessAll.data.queued.toLocaleString()} recordings.
                        {reprocessAll.data.skipped != null && ` Skipped ${reprocessAll.data.skipped.toLocaleString()}.`}
                        {reprocessAll.data.paused ? ' The queue remains paused.' : ' Watch progress on the Queue page.'}
                      </>
                    )}
                  </p>
                )}
              </div>
            </section>
          )}

          {category.key === 'storage' && (
            <RetentionPanel
              result={runRetention.data ?? plan.data}
              completed={runRetention.isSuccess}
              pending={retentionPending}
              editing={retentionDirty || save.isPending || reset.isPending}
              onPreview={() => {
                runRetention.reset()
                plan.mutate()
              }}
              onRun={(id) => runRetention.mutate(id)}
            />
          )}

          {category.key === 'security' && <SecurityPanel />}

          {category.key === 'advanced' && (
            <section className="card space-y-4 p-4">
              <h3 className="text-sm font-semibold">Diagnostics</h3>
              {systemInfo.isLoading && <Spinner label="Loading version information…" />}
              {systemInfo.isError && <ErrorState title="Could not load version information" error={systemInfo.error} retry={() => void systemInfo.refetch()} />}
              {systemInfo.data && <dl className="grid gap-2 text-sm sm:grid-cols-2"><div><dt className="label">Version</dt><dd>{String(systemInfo.data.version ?? 'Not reported')}</dd></div><div><dt className="label">Source revision</dt><dd className="break-all font-mono">{String(systemInfo.data.sourceRevision ?? 'Not reported')}</dd></div></dl>}
              {hardware.isLoading && <Spinner label="Loading hardware diagnostics…" />}
              {hardware.isError && <ErrorState title="Could not load hardware diagnostics" error={hardware.error} retry={() => void hardware.refetch()} />}
              {database.isLoading && <Spinner label="Loading database diagnostics…" />}
              {database.isError && <ErrorState title="Could not load database diagnostics" error={database.error} retry={() => void database.refetch()} />}
              {hardware.data && (
                <pre className="overflow-x-auto rounded bg-surface-sunken p-2 text-2xs text-content-muted">
                  {JSON.stringify(hardware.data, null, 2)}
                </pre>
              )}
              {database.data && (
                <pre className="overflow-x-auto rounded bg-surface-sunken p-2 text-2xs text-content-muted">
                  {JSON.stringify(database.data, null, 2)}
                </pre>
              )}
              <section aria-label="Backup and recovery" className="space-y-2 border-t border-border pt-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-sm font-semibold">Backup and recovery</h3>
                  {snapshots?.status !== 'external' && (
                    <button type="button" className="btn" disabled={database.isFetching} onClick={() => void database.refetch()}>
                      {database.isFetching ? 'Checking…' : 'Refresh inventory'}
                    </button>
                  )}
                </div>
                {snapshots?.status === 'external' ? (
                  <p className="hint">This deployment uses an external database. Check backups and restores with its database administrator.</p>
                ) : (
                  <>
                    <div role="status" className="rounded-md bg-surface-sunken p-3 text-sm">
                      {database.isLoading ? 'Checking local SQLite snapshots…'
                        : snapshots?.status !== 'available' ? 'Local snapshot inventory unavailable.'
                        : snapshots.count === 0 ? 'No local SQLite snapshots found in the current backup format.'
                        : (
                          <dl className="grid gap-3 sm:grid-cols-2">
                            <div><dt className="label">Latest local snapshot · modified</dt>
                              <dd>{formatDateTime(snapshots.latestModifiedAt)} · {formatBytes(snapshots.latestBytes, 2, 'iec')}</dd>
                            </div>
                            <div><dt className="label">Local SQLite snapshots</dt>
                              <dd>{snapshots.count.toLocaleString()} · {formatBytes(snapshots.totalBytes, 2, 'iec')} total</dd>
                            </div>
                          </dl>
                        )}
                    </div>
                    <p className="hint">Only snapshots published in the current backup format are counted. These database snapshots exclude footage and media. This inventory cannot confirm a successful restore, an off-host copy or how long backups are kept.</p>
                    <p className="hint">Uploading a valid database schedules it to replace the current database on the next container restart. The current database is saved first.</p>
                    {typeof database.data?.restoreMaxBytes === 'number' && <p className="hint">Maximum restore upload: {formatBytes(database.data.restoreMaxBytes, 2, 'iec')}.</p>}
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <button type="button" className="btn" disabled={createBackup.isPending || restore.isPending}
                        onClick={() => createBackup.mutate()}>
                        {createBackup.isPending ? 'Preparing and verifying…' : 'Create database backup'}
                      </button>
                      <label className="btn cursor-pointer focus-within:ring-2 focus-within:ring-accent">
                        Stage restore for next restart…
                        <input
                          className="sr-only"
                          type="file"
                          accept=".db,.sqlite,.sqlite3,application/vnd.sqlite3"
                          disabled={restore.isPending}
                          onChange={(event) => {
                            const file = event.target.files?.[0]
                            if (file && window.confirm('Validate and stage this upload? If valid, it replaces any staged restore and will replace the live database on the next container restart.')) {
                              restore.reset()
                              restore.mutate(file)
                            }
                            event.target.value = ''
                          }}
                        />
                      </label>
                    </div>
                    <p className="hint">Each new backup uses local disk space. Repeat or resume a download from the same link. Refresh the inventory after a connection interruption.</p>
                    {createBackup.isError && <p role="alert" className="text-sm text-state-error">{createBackup.error.message}</p>}
                    {availableDownloads.length > 0 && (
                      <section aria-label="Recent downloads" className="space-y-2">
                        <h4 className="text-sm font-semibold">Recent backups ready to download</h4>
                        {availableDownloads.map(d => (
                          <div key={d.id} className="rounded-md bg-surface-sunken p-3">
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="text-sm">{formatDateTime(d.createdAt)} · {formatBytes(d.sizeBytes, 2, 'iec')}</span>
                              <a className="btn" href={api.system.backupUrl(d.id)}>Download database backup</a>
                            </div>
                            <p className="hint mt-2">SHA-256 <code className="break-all select-all">{d.sha256}</code></p>
                          </div>
                        ))}
                      </section>
                    )}
                    {restore.isPending && <p className="hint mt-2">Validating and staging the restore…</p>}
                    {restore.data && <p className="mt-2 text-sm text-state-ok">{restore.data.message}</p>}
                    {restore.isError && <p className="mt-2 text-sm text-state-error">{restore.error.message}</p>}
                  </>
                )}
              </section>
            </section>
          )}
        </div>
      </div>

      {(dirtyCount > 0 || saved) && (
        <div className="fixed inset-x-0 bottom-0 z-20 border-t border-border bg-surface-raised/95 backdrop-blur md:left-64">
          <div className="mx-auto flex max-w-[1600px] items-center gap-3 px-4 py-2.5">
            {saved && dirtyCount === 0 ? (
              <span className="text-sm text-state-ok">Settings saved.</span>
            ) : (
              <>
                <span className="text-sm">
                  {dirtyCount} unsaved change{dirtyCount === 1 ? '' : 's'}
                </span>
                {errors._ && <span className="text-sm text-state-error">{errors._}</span>}
                <div className="ml-auto flex gap-2">
                  <button className="btn" disabled={save.isPending || reset.isPending} onClick={() => { setDirty({}); setErrors({}) }}>
                    Discard
                  </button>
                  <button className="btn btn-primary" onClick={() => save.mutate({ ...dirty })} disabled={save.isPending || reset.isPending || runRetention.isPending}>
                    {save.isPending ? 'Saving…' : 'Save changes'}
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

function Field({
  setting,
  value,
  disabled: unavailable,
  requirement,
  resetDisabled,
  error,
  onChange,
  onReset,
}: {
  setting: SettingDef
  value: unknown
  disabled: boolean
  requirement?: string
  resetDisabled: boolean
  error?: string
  onChange: (value: unknown) => void
  onReset: () => void
}) {
  const disabled = unavailable || requirement !== undefined
  const [pendingDangerous, setPendingDangerous] = useState<unknown>(undefined)
  const controlId = settingControlId(setting.key)
  const labelId = `${controlId}-label`
  const descriptionId = setting.description ? `${controlId}-description` : undefined
  const errorId = error ? `${controlId}-error` : undefined
  const describedBy = [descriptionId, errorId].filter(Boolean).join(' ') || undefined

  const change = (next: unknown) => {
    if (setting.dangerous && (next === true || next === 'delete')) {
      setPendingDangerous(next)
      return
    }
    setPendingDangerous(undefined)
    onChange(next)
  }

  const label = (
    <div className="flex flex-wrap items-baseline gap-2">
      <span className="label" id={labelId}>{setting.label}</span>
      {setting.unit && <span className="text-2xs text-content-faint">({setting.unit})</span>}
      {setting.is_default === false && (
        <button type="button" className="text-2xs text-content-faint hover:text-accent" onClick={onReset} disabled={disabled || resetDisabled}>
          reset to default
        </button>
      )}
    </div>
  )

  const control = () => {
    switch (setting.type) {
      case 'bool': {
        const checked = Boolean(value)
        return (
          <label className="flex items-center gap-2 text-sm">
            <input
              id={controlId}
              aria-labelledby={labelId}
              aria-describedby={describedBy}
              aria-invalid={!!error}
              type="checkbox"
              checked={checked}
              disabled={disabled}
              onChange={(e) => change(e.target.checked)}
            />
            {checked ? 'Enabled' : 'Disabled'}
          </label>
        )
      }
      case 'select':
        return (
          <select
            id={controlId}
            aria-labelledby={labelId}
            aria-describedby={describedBy}
            aria-invalid={!!error}
            className="input"
            value={String(value ?? '')}
            disabled={disabled}
            onChange={(e) => change(e.target.value)}
          >
            {setting.choices.map((choice) => (
              <option key={choice.value} value={choice.value}>{choice.label}</option>
            ))}
          </select>
        )
      case 'int':
      case 'float':
      case 'bytes':
        return (
          <input
            id={controlId}
            aria-labelledby={labelId}
            aria-describedby={describedBy}
            aria-invalid={!!error}
            type="number"
            className="input"
            value={Number(value ?? 0)}
            min={setting.minimum ?? undefined}
            max={setting.maximum ?? undefined}
            step={setting.type === 'float' ? 0.05 : 1}
            disabled={disabled}
            onChange={(e) => onChange(setting.type === 'float' ? Number(e.target.value) : parseInt(e.target.value, 10))}
          />
        )
      default:
        return (
          <div className="flex gap-2">
            <input
              id={controlId}
              aria-labelledby={labelId}
              aria-describedby={describedBy}
              aria-invalid={!!error}
              type="text"
              className="input"
              value={String(value ?? '')}
              disabled={disabled}
              onChange={(e) => onChange(e.target.value)}
            />
            {setting.key === API_KEY_SETTING && !disabled && (
              // A key nobody types is a key nobody makes weak. Left to invent one, the
              // realistic outcome is a short memorable string standing in for the password
              // on a deployment with a public hostname.
              <button
                type="button"
                className="btn shrink-0"
                onClick={() => onChange(generateApiKey())}
              >
                Generate
              </button>
            )}
          </div>
        )
    }
  }

  return (
    <div id={`${controlId}-field`} tabIndex={-1} className={cn('space-y-1', disabled && 'opacity-50')}>
      {label}
      {setting.description && <p className="hint" id={descriptionId}>{setting.description}</p>}
      <div className="max-w-md">{control()}</div>
      {pendingDangerous !== undefined && (
        <div className="max-w-md rounded border border-state-error/40 p-2 text-xs">
          <p className="text-state-error">
            {setting.key === 'storage.hevc_enabled'
              ? 'Saving this setting starts automatic H.265 conversion for existing and future footage. Some detail can be lost. Turning it off cannot restore the H.264 originals.'
              : 'This option can permanently delete source footage. Deletion cannot be undone. Path, mount and writability safety checks will still be enforced.'}
          </p>
          <div className="mt-2 flex gap-2">
            <button
              className="btn btn-danger px-2 py-1 text-xs"
              onClick={() => {
                onChange(pendingDangerous)
                setPendingDangerous(undefined)
              }}
            >
              I understand, apply it
            </button>
            <button
              className="btn px-2 py-1 text-xs"
              onClick={() => setPendingDangerous(undefined)}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
      {requirement && (
        <p className="text-2xs text-content-faint">Requires “{requirement}” to be enabled.</p>
      )}
      {error && <p className="text-xs text-state-error" id={errorId}>{error}</p>}
    </div>
  )
}

/** The one setting that gets a generator beside it. */
const API_KEY_SETTING = 'security.api_key'

/**
 * A key of the same shape the backend's `generate_api_key` produces.
 *
 * 32 bytes of `crypto.getRandomValues`, base64url so it survives being written into the
 * URL the dashcam's head unit is opened on — which is the entire reason the key exists.
 */
function generateApiKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(32))
  return btoa(String.fromCharCode(...bytes))
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

/** Shortest password the backend will accept. Kept in step with `MIN_PASSWORD_LENGTH`. */
const MIN_PASSWORD_LENGTH = 12

/**
 * The account behind the “Require sign-in” switch, and the browsers currently holding a
 * session against it.
 *
 * The password cannot go through the generic settings grid above: every value there is
 * echoed back by `GET /api/settings` to render this page, so a password field would hand
 * itself to anyone who asked. It has its own endpoint and its own panel for that reason.
 */
function SecurityPanel() {
  const client = useQueryClient()
  const auth = useQuery({ queryKey: ['auth-state'], queryFn: api.auth.state })
  const sessions = useQuery({
    queryKey: ['auth-sessions'],
    queryFn: api.auth.sessions,
    enabled: auth.data?.configured === true,
  })

  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [current, setCurrent] = useState('')
  const [done, setDone] = useState<string | null>(null)

  const configured = auth.data?.configured === true
  const refresh = () => {
    void client.invalidateQueries({ queryKey: ['auth-state'] })
    void client.invalidateQueries({ queryKey: ['auth-sessions'] })
    void client.invalidateQueries({ queryKey: ['settings'] })
  }

  const save = useMutation({
    mutationFn: () => api.auth.setCredential(username.trim(), password, current || undefined),
    onSuccess: () => {
      setPassword('')
      setConfirm('')
      setCurrent('')
      setDone(configured ? 'Password changed. Every other browser was signed out.' : 'Account created.')
      refresh()
    },
  })

  const clear = useMutation({
    mutationFn: () => api.auth.clearCredential(current || undefined),
    onSuccess: () => {
      setCurrent('')
      setDone('Account deleted and sign-in switched off.')
      refresh()
    },
  })

  const revokeOthers = useMutation({
    mutationFn: api.auth.revokeOtherSessions,
    onSuccess: (result) => {
      setDone(`Signed out ${result.revoked} other browser${result.revoked === 1 ? '' : 's'}.`)
      refresh()
    },
  })

  const revokeOne = useMutation({
    mutationFn: api.auth.revokeSession,
    onSuccess: refresh,
  })

  useEffect(() => {
    if (auth.data?.username && !username) setUsername(auth.data.username)
  }, [auth.data?.username, username])

  const mismatch = confirm.length > 0 && password !== confirm
  const tooShort = password.length > 0 && password.length < MIN_PASSWORD_LENGTH
  const canSave =
    username.trim().length > 0 &&
    password.length >= MIN_PASSWORD_LENGTH &&
    password === confirm &&
    (!configured || current.length > 0)

  const error = save.error ?? clear.error ?? revokeOthers.error ?? revokeOne.error

  return (
    <section className="card space-y-4 p-4">
      <div>
        <h3 className="text-sm font-semibold">Sign-in account</h3>
        <p className="hint mt-1">
          {configured ? (
            <>
              One account, <strong className="text-content">{auth.data?.username}</strong>. There
              is no user list and no roles — this is the person who owns the footage.
            </>
          ) : (
            <>
              No account yet. Set one here, then turn on “Require sign-in” above. The first
              account can only be claimed from your own network; after that it can be changed
              from anywhere with the current password.
            </>
          )}
        </p>
      </div>

      {auth.data?.misconfigured && (
        <p className="rounded border border-state-warn/40 bg-state-warn/10 p-2 text-xs text-state-warn">
          Sign-in is switched on with no account behind it, so nothing is actually being
          asked for. Setting a password below closes this.
        </p>
      )}

      {!configured && auth.data?.canClaimAccount === false && (
        <p className="rounded border border-state-warn/40 bg-state-warn/10 p-2 text-xs text-state-warn">
          You are reaching this from outside the local network, so the first account cannot
          be claimed here. Open the app from home, or run{' '}
          <code>entrypoint.sh recover-login set-password</code> on the host.
        </p>
      )}

      <div className="grid max-w-md gap-3">
        <div className="space-y-1">
          <label className="label" htmlFor="auth-username">Username</label>
          <input
            id="auth-username"
            className="input"
            value={username}
            autoComplete="username"
            onChange={(event) => setUsername(event.target.value)}
          />
        </div>

        {configured && (
          <div className="space-y-1">
            <label className="label" htmlFor="auth-current">Current password</label>
            <input
              id="auth-current"
              className="input"
              type="password"
              value={current}
              autoComplete="current-password"
              onChange={(event) => setCurrent(event.target.value)}
            />
            <p className="hint">
              Asked for so that a session someone else is holding cannot be used to change
              the password and lock you out.
            </p>
          </div>
        )}

        <div className="space-y-1">
          <label className="label" htmlFor="auth-password">
            {configured ? 'New password' : 'Password'}
          </label>
          <input
            id="auth-password"
            className="input"
            type="password"
            value={password}
            autoComplete="new-password"
            onChange={(event) => setPassword(event.target.value)}
          />
          <p className={cn('hint', tooShort && 'text-state-error')}>
            At least {MIN_PASSWORD_LENGTH} characters. The database this is stored in can be
            downloaded from Settings → Advanced, so length is what protects it if that file
            ever leaves the machine.
          </p>
        </div>

        <div className="space-y-1">
          <label className="label" htmlFor="auth-confirm">Repeat password</label>
          <input
            id="auth-confirm"
            className="input"
            type="password"
            value={confirm}
            autoComplete="new-password"
            onChange={(event) => setConfirm(event.target.value)}
          />
          {mismatch && <p className="text-xs text-state-error">Those do not match.</p>}
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        <button
          className="btn btn-primary"
          disabled={!canSave || save.isPending}
          onClick={() => {
            setDone(null)
            save.mutate()
          }}
        >
          {save.isPending ? 'Saving…' : configured ? 'Change password' : 'Create account'}
        </button>
        {configured && (
          <button
            className="btn btn-danger"
            disabled={clear.isPending || current.length === 0}
            onClick={() => {
              if (
                window.confirm(
                  'Delete the sign-in account?\n\nSign-in is switched off at the same time, ' +
                    'every browser is signed out, and anyone who can reach this address will ' +
                    'have full access again.',
                )
              ) {
                setDone(null)
                clear.mutate()
              }
            }}
          >
            Delete account and turn sign-in off
          </button>
        )}
      </div>

      {done && <p className="text-sm text-state-ok">{done}</p>}
      {error && <p className="text-sm text-state-error">{error.message}</p>}
      {auth.isError && <ErrorState title="Could not load sign-in settings" error={auth.error} retry={() => void auth.refetch()} />}

      {configured && (
        <div className="border-t border-border pt-3">
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-semibold">Signed-in browsers</h3>
            <button
              className="btn ml-auto"
              disabled={revokeOthers.isPending}
              onClick={() => revokeOthers.mutate()}
            >
              Sign out everywhere else
            </button>
          </div>
          <p className="hint mt-1">
            A “stay signed in” session lasts as long as the setting above. Changing the
            password ends all of them.
          </p>
          <ul className="mt-2 space-y-1.5">
            {sessions.isLoading && <li><Spinner label="Loading signed-in browsers…" /></li>}
            {sessions.isError && <li><ErrorState title="Could not load signed-in browsers" error={sessions.error} retry={() => void sessions.refetch()} /></li>}
            {(sessions.data ?? []).map((session) => (
              <li
                key={session.id}
                className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded border border-border px-2.5 py-2 text-xs"
              >
                <span className="font-medium text-content">
                  {session.current ? 'This browser' : describeAgent(session.userAgent)}
                </span>
                <span className="tabular text-content-muted">
                  last used {formatRelative(session.lastUsedAt)}
                </span>
                <span className="tabular text-content-faint">
                  {session.remembered ? 'stays signed in' : 'until the browser closes'} · expires{' '}
                  {formatDate(session.expiresAt)}
                </span>
                {session.createdIp && (
                  <span className="tabular text-content-faint">from {session.createdIp}</span>
                )}
                {!session.current && (
                  <button
                    className="ml-auto text-2xs text-content-faint hover:text-state-error"
                    onClick={() => revokeOne.mutate(session.id)}
                  >
                    sign out
                  </button>
                )}
              </li>
            ))}
            {sessions.data?.length === 0 && (
              <li className="hint">No sessions — sign-in is set up but nobody is signed in.</li>
            )}
          </ul>
        </div>
      )}
    </section>
  )
}

/** Enough of a User-Agent to recognise a row by, without pretending to parse one. */
function describeAgent(agent: string | null): string {
  if (!agent) return 'Unknown browser'
  const browser = ['Firefox', 'Edg', 'Chrome', 'Safari'].find((name) => agent.includes(name))
  const platform = ['Windows', 'Android', 'iPhone', 'iPad', 'Mac', 'Linux'].find((name) =>
    agent.includes(name),
  )
  const label = [browser === 'Edg' ? 'Edge' : browser, platform].filter(Boolean).join(' on ')
  return label || 'Unknown browser'
}

function archiveActivity(status: HevcArchiveStatus) {
  if (!status.enabled) return status.running ? 'Stopping' : 'Off'
  if (status.paused) return 'Queue paused'
  if (status.backupActive) return 'Waiting for backup'
  if (status.analysisActive) return 'Waiting for analysis'
  if (status.running) {
    const encoder = status.encoder === 'mixed' ? 'Intel VAAPI and CPU x265'
      : status.encoder === 'hevc_vaapi' ? 'Intel VAAPI'
      : status.encoder === 'libx265' ? 'CPU x265' : ''
    const activity = encoder ? `Converting with ${encoder}` : 'Converting'
    const batch = status.parallelActive ? ` · Parallel batch · ${status.running} active` : ''
    const fallback = status.fallbackActive ? ` · ${status.fallbackActive} retrying` : ''
    return activity + batch + fallback
  }
  return status.eligible ? 'Ready' : 'Idle'
}

function archiveReason(reason: string) {
  switch (reason) {
    case 'size_savings': return 'Saved less than 10%'
    case 'quality': return 'Too much detail lost'
    case 'camera_locked': return 'Protected by the camera'
    case 'unsupported_streams': return 'Unsupported tracks'
    case 'invalid_audio': return 'Invalid audio timing or missing packets'
    case 'invalid_source': return 'Invalid original file'
    case 'invalid_output': return 'Invalid converted file'
    case 'video_timing': return 'Video timing changed'
    case 'video_layout': return 'Video format changed'
    case 'audio_mismatch': return 'Audio changed'
    case 'frame_count': return 'Frame count or comparison mismatch'
    case 'verification_failed': return 'Verification failed'
    case 'source_probe_failed': return 'Could not inspect the original'
    case 'output_probe_failed': return 'Could not inspect the converted file'
    case 'quality_check_failed': return 'Could not compare video quality'
    case 'ffmpeg_failed': return 'FFmpeg conversion failed'
    case 'ffmpeg_timeout': return 'FFmpeg timed out'
    case 'RuntimeError': return 'Processing error'
    case 'unknown': return 'Reason unavailable'
    default: return reason.replaceAll('_', ' ').replace(/^./, letter => letter.toUpperCase())
  }
}

function archiveNote(reason: string) {
  switch (reason) {
    case 'size_savings': return 'Kept the original because the new file saved too little space.'
    case 'quality': return 'Kept the original because the new video lost too much detail.'
    case 'camera_locked': return 'Skipped a recording protected by the camera.'
    case 'unsupported_streams': return 'Kept the original because its tracks cannot be converted safely.'
    default: return archiveReason(reason)
  }
}

function archiveDuration(seconds: number) {
  if (seconds < 60) return 'under a minute'
  if (seconds < 86_400) return formatDuration(seconds)
  const hours = Math.round(seconds / 3600)
  const days = Math.floor(hours / 24)
  return `${days} day${days === 1 ? '' : 's'}${hours % 24 ? ` ${hours % 24}h` : ''}`
}

function ArchiveEstimate({ status, updatedAt, retry = false }: {
  status: HevcArchiveStatus; updatedAt: number; retry?: boolean
}) {
  const { data: display } = useDisplaySettings(false)
  const { etaSeconds, etaSamples, etaEncoder, etaParallel, etaBatches = 0, clipsPerHour } = status
  if (!status.enabled || etaSamples == null) return null
  if (!status.eligible && !status.running) return <p className="hint">No eligible clips left.</p>
  const timed = etaParallel ? etaBatches : etaSamples
  if (timed < 3) {
    return (
      <p className="hint">
        Estimating time remaining · {timed} of 3 {etaParallel ? 'parallel batches' : 'clips'} timed
      </p>
    )
  }
  if (etaSeconds == null) return <p className="hint">Estimating time remaining…</p>
  const active = status.running > 0 && !status.paused && !status.backupActive && !status.analysisActive
  const finishSeconds = retry && status.drainEtaSeconds !== undefined ? status.drainEtaSeconds : etaSeconds
  const finish = finishSeconds == null ? null : new Date(updatedAt + finishSeconds * 1000)
  const encoder = etaEncoder === 'hevc_vaapi' ? 'Intel VAAPI ' : etaEncoder === 'libx265' ? 'CPU x265 ' : ''
  const sample = etaParallel
    ? `${etaSamples.toLocaleString()} clips in ${etaBatches.toLocaleString()} recent parallel batches`
    : `${etaSamples.toLocaleString()} recent ${encoder}clips`
  return (
    <div className="space-y-1">
      <p className="text-sm font-medium">
        {retry && status.drainEtaSeconds !== undefined ? 'Current queue only' : 'Estimated processing time left'} · {archiveDuration(etaSeconds)}
        {clipsPerHour != null && ` · ${clipsPerHour.toLocaleString(undefined, { maximumFractionDigits: 1 })} clips/hour`}
      </p>
      {active && finish && (
        <p className="text-sm">
          Estimated finish{retry && status.drainEtaSeconds !== undefined ? ' at the recent arrival rate' : ''} · <time dateTime={finish.toISOString()}>{finish.toLocaleString(undefined, {
            timeZone: display?.timezone, weekday: 'short', day: 'numeric', month: 'short',
            hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
          })}</time>
        </p>
      )}
      <p className="hint">
        Based on {sample}, including skips{retry ? ' and recent waits between clips.' : '.'}
        {!retry && ' Assumes uninterrupted processing. Analysis, backups and new clips can delay completion.'}
      </p>
    </div>
  )
}

function ArchiveCounters({ status, held = false }: { status: HevcArchiveStatus; held?: boolean }) {
  return (
    <dl className="grid grid-cols-3 gap-x-2 gap-y-3 pt-1 md:grid-cols-6">
      {([
        [status.cpuRetry ? 'Main waiting' : 'Eligible', status.eligible],
        [status.cpuRetry ? 'Main active' : held && status.running ? 'On hold' : 'Active', status.running],
        ['Converted', status.completed],
        ['Skipped', status.skipped],
        ['Errors', status.errors],
        ['Saved', formatBytes(status.savedBytes)],
      ] as const).map(([label, value]) => (
        <div key={label}>
          <dt className="text-xs text-content-muted">{label}</dt>
          <dd className={cn('tabular text-sm font-semibold', label === 'Errors' && status.errors > 0 && 'text-state-error')}>
            {typeof value === 'number' ? value.toLocaleString() : value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

function ArchiveProgress({ history }: { history: ArchiveHistory }) {
  const { windows, recentFailures, lastSuccessAt } = history
  return (
    <div className="space-y-2 border-y border-border py-3 text-xs" aria-label="Archive history">
      <div className="flex flex-wrap items-baseline justify-between gap-1">
        <h4 className="font-semibold">Recent progress</h4>
        <span className="text-content-muted" title={lastSuccessAt ? formatDateTime(lastSuccessAt) : undefined}>
          {lastSuccessAt ? 'Last conversion ' + formatRelative(lastSuccessAt) : 'No successful conversion recorded'}
        </span>
      </div>
      <div className="grid gap-2 lg:grid-cols-2">
        {windows.map(w => (
          <div key={w.hours} className="rounded-lg border border-border bg-surface-raised p-3">
            <div className="mb-2 flex items-baseline justify-between gap-2">
              <strong>{w.hours === 1 ? 'Last hour' : 'Last ' + w.hours + ' hours'}</strong>
              <span className="tabular text-content-muted">{w.arrivals.toLocaleString()} new clips</span>
            </div>
            <dl className="grid grid-cols-3 gap-2">
              {([['Converted', w.completed], ['Skipped', w.skipped], ['Errors', w.errors]] as const).map(([label, value]) => (
                <div key={label} className="flex flex-col-reverse">
                  <dt className="text-content-muted">{label}</dt>
                  <dd className={cn('tabular text-base font-semibold', label === 'Errors' && value > 0 && 'text-state-error')}>{value.toLocaleString()}</dd>
                </div>
              ))}
            </dl>
            <p className="mt-2 border-t border-border pt-2 text-content-muted">
              {w.monitoredSeconds > 0
                ? `CPU retry cooling · ${formatDuration(w.coolingSeconds)} of ${formatDuration(w.monitoredSeconds)} monitored`
                : 'No CPU cooling data for this period'}
            </p>
          </div>
        ))}
      </div>
      <p className="text-content-muted">New clips include all recordings found by the scanner. A skip and a later retry count separately. Cooling time is measured while the current worker is monitoring the CPU.</p>
      {recentFailures.length > 0 && (
        <details>
          <summary className="cursor-pointer font-medium">Latest archive errors ({recentFailures.length})</summary>
          <p className="mt-2 text-content-muted">A failed comparison means the check could not finish. Low scores appear under skipped clips. Earlier failures may lack diagnostic details.</p>
          <ul className="divide-y divide-border">
            {recentFailures.map(f => (
              <li key={f.recordingId} className="space-y-1 py-2">
                <div className="flex flex-wrap justify-between gap-x-2">
                  <Link to={`/recordings/${f.recordingId}`} className="font-medium underline underline-offset-2">Recording #{f.recordingId}</Link>
                  <time dateTime={f.at} className="text-content-muted">{formatDateTime(f.at)}</time>
                </div>
                <div>{[archiveReason(f.stage), archiveReason(f.category), f.encoder === 'hevc_vaapi' ? 'Intel VAAPI' : f.encoder === 'libx265' ? 'CPU x265' : null,
                  f.exitCode != null ? 'Exit ' + f.exitCode : null,
                  f.elapsedS != null ? f.elapsedS.toFixed(2) + 's' : null].filter(Boolean).join(' · ')}</div>
                <div className="text-content-muted">Original decode {f.sourceDecode} · Converted decode {f.candidateDecode}</div>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

function ArchiveReasons({ status }: { status: HevcArchiveStatus }) {
  const groups = [
    { label: 'Skipped clips', rows: status.skipReasons ?? [] },
    { label: 'Errors', rows: status.errorReasons ?? [] },
  ].filter(group => group.rows.length)
  if (!groups.length) return null
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-content-muted">Skip and error details</summary>
      <div className="mt-2 grid gap-x-6 gap-y-3 sm:grid-cols-2">
        {groups.map(({ label, rows }) => (
          <div key={label}>
            <h4 className="font-medium">{label}</h4>
            <dl className="mt-1 space-y-1">
              {rows.map(({ reason, count }) => (
                <div key={reason} className="flex justify-between gap-3">
                  <dt className="break-words text-content-muted">{archiveReason(reason)}</dt>
                  <dd className="tabular">{count.toLocaleString()}</dd>
                </div>
              ))}
            </dl>
          </div>
        ))}
      </div>
    </details>
  )
}

function CpuRetryPanel({ status, updatedAt }: { status: HevcArchiveStatus; updatedAt: number }) {
  if (!status.cpuRetry) return null
  const { workerLimit, temperatureC, thermalState, pauseC, resumeC, arrivals, decisions, windowHours, netPerHour } = status.cpuRetry
  // Only the pause signals are shared. Intel batches and their timings belong to the main queue.
  const retry: HevcArchiveStatus = {
    ...status.cpuRetry,
    enabled: status.enabled && status.cpuRetry.enabled,
    paused: status.paused,
    backupActive: status.backupActive,
    analysisActive: status.analysisActive,
    encoder: 'libx265',
    etaEncoder: 'libx265',
  }
  const thermalHold = !retry.enabled || (!retry.running && !retry.eligible) ? null
    : thermalState === 'cooling' ? 'Paused for cooling'
    : thermalState === 'sensor_unavailable' ? 'Paused · CPU temperature unavailable'
    : null
  const sharedHold = retry.paused || retry.backupActive || retry.analysisActive
  const limits = [
    workerLimit != null && `${workerLimit} CPU worker${workerLimit === 1 ? '' : 's'}`,
    temperatureC != null && `CPU package ${temperatureC} °C`,
    pauseC != null && resumeC != null && `Pauses at ${pauseC} °C · Resumes at ${resumeC} °C`,
  ].filter(Boolean).join(' · ')
  return (
    <section className="space-y-2 border-t border-border pt-3" aria-label="CPU retry queue">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">CPU retry queue</h4>
        <span className={cn('text-xs font-medium', thermalHold && !sharedHold ? 'text-state-warn' : 'text-content-muted')} role="status">
          {thermalHold && !sharedHold ? thermalHold : archiveActivity(retry)}
        </span>
      </div>
      {limits && <p className="hint tabular">{limits}</p>}
      <p className="hint">
        Each eligible front clip that saved less than 10% gets one more attempt when enabled.
        Archive totals include these results. The estimate covers only the current retry queue.
      </p>
      <ArchiveCounters status={retry} held={!!thermalHold} />
      {retry.enabled && windowHours != null && arrivals != null && decisions != null && netPerHour != null && (
        <div className="rounded-md bg-surface-sunken px-3 py-2 text-xs">
          <p className="tabular">Last {windowHours} hours · {arrivals.toLocaleString()} potential retries · {decisions.toLocaleString()} finished</p>
          <p className="mt-1 text-content-muted">
            {netPerHour > 0 ? 'Demand exceeds completions by ' + netPerHour.toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' clips per hour. No finish date at this rate.'
              : netPerHour < 0 ? 'Finishing ' + Math.abs(netPerHour).toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' more clips per hour than are arriving.'
              : 'Arrivals and completions are balanced.'}
          </p>
        </div>
      )}

      {!thermalHold && <ArchiveEstimate status={retry} updatedAt={updatedAt} retry />}
      {retry.lastReason && (
        <p className="hint break-words">Latest retry note · {archiveNote(retry.lastReason)}</p>
      )}
    </section>
  )
}

function HevcArchivePanel() {
  const query = useQuery({
    queryKey: ['retention', 'hevc'],
    queryFn: api.retention.hevc,
    refetchInterval: ({ state }) =>
      state.data?.enabled || state.data?.running || state.data?.cpuRetry?.running ? 15_000 : 60_000,
  })
  const status = query.data
  return (
    <section className="mt-4 space-y-2 rounded-lg border border-border bg-surface-sunken p-3" aria-label="H.265 archive">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">H.265 archive</h3>
        {status && !query.isError && (
          <span className="text-xs font-medium text-content-muted" role="status">
            {status.cpuRetry && 'Main queue · '}{archiveActivity(status)}
          </span>
        )}
      </div>
      <p className="text-xs text-state-warn">
        When enabled, lossy compression permanently replaces eligible H.264 originals after analysis,
        including recordings already in the library.
      </p>
      {query.isLoading && <Spinner label="Loading archive progress…" />}
      {query.isError ? (
        <ErrorState title="Could not load archive progress" error={query.error} retry={() => query.refetch()} />
      ) : status && (
        <>
          <ArchiveCounters status={status} />
          {status.intelCompleted != null && (
            <p className="hint tabular">
              Converted by encoder · Intel VAAPI {status.intelCompleted.toLocaleString()} · CPU x265 {(status.completed - status.intelCompleted).toLocaleString()}
            </p>
          )}
          {status.parallelCompleted != null && status.parallelFallbacks != null && (
            <p className="hint tabular">
              Low-power Intel · {status.parallelCompleted.toLocaleString()} converted · {status.parallelFallbacks.toLocaleString()} retried with the standard encoder
            </p>
          )}
          <ArchiveEstimate status={status} updatedAt={query.dataUpdatedAt} />
          {status.lastReason && (
            <p className="hint break-words">Latest note · {archiveNote(status.lastReason)}</p>
          )}
          {status.history && <ArchiveProgress history={status.history} />}
          <ArchiveReasons status={status} />
          <CpuRetryPanel status={status} updatedAt={query.dataUpdatedAt} />
        </>
      )}
    </section>
  )
}

// Takes the pieces it needs rather than the whole mutation object: TanStack's
// UseMutationResult carries generics that would leak into this component's signature for
// no benefit.
function RetentionPanel({
  result,
  completed,
  editing,
  pending,
  onPreview,
  onRun,
}: {
  result: RetentionPlan | undefined
  completed: boolean
  editing: boolean
  pending: boolean
  onPreview: () => void
  onRun: (previewId: string) => void
}) {
  const passes = result?.passes ?? []
  const completePreview = !completed && result?.previewId && passes.length === 3 &&
    Object.keys(retentionLabels).every(rule => passes.some(pass => pass.rule === rule))
  const canRun = completePreview && !pending && !editing && !result?.blocked &&
    !passes.some(pass => pass.blocked) && passes.some(pass => pass.enabled && pass.candidateCount > 0)
  const run = () => {
    if (!canRun || !result?.previewId) return
    const counts = passes.map(pass => `${retentionLabels[pass.rule]} · ${pass.enabled ? pass.candidateCount.toLocaleString() : 'Off'}`)
    if (window.confirm([
      'Permanently delete eligible footage under the reviewed rules?', ...counts,
      'Static clips and parked sessions can be deleted even when size-based deletion is off.',
      'Manual protection always applies. Event handling follows the saved policy.',
    ].join('\n'))) onRun(result.previewId)
  }
  // The sweep stops the moment it has found enough, so its skip counters are a partial
  // tally of the rows it happened to walk past -- except here, where it ran to the end of
  // the library without reaching the target. Then they are complete, and they are the
  // answer to the only question worth asking at that point: why is it not freeing enough?
  const shortfall =
    result !== undefined && result.bytesToFree > 0 && result.wouldFreeBytes < result.bytesToFree

  return (
    <section className="card space-y-3 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">Retention</h3>
        <button className="btn ml-auto" onClick={onPreview} disabled={pending || editing}>
          {pending ? 'Working…' : 'Preview'}
        </button>
        <button className="btn" onClick={run} disabled={!canRun}>
          Run now
        </button>
      </div>
      <p className="text-xs text-content-muted">
        Preview the saved rules before each run. “Actually delete files” controls only the storage
        limit. Static clips and parked sessions have separate deletion switches. Parked sessions
        can include passing vehicles. Manually protected recordings are always kept.
      </p>
      {editing && <p className="hint" role="status">Save or discard changes and wait for settings to finish updating before previewing cleanup.</p>}

      {result && (
        <div className="space-y-2 text-sm">
          <h4 className="font-semibold">{completed ? 'Last cleanup run' : 'Preview · no files removed'}</h4>
          {!completed && !completePreview && <p className="hint">A complete preview is required before cleanup can run.</p>}
          <ul className="grid gap-2 lg:grid-cols-3">
            {passes.map(pass => (
              <li className="rounded border border-border p-3 text-xs tabular" key={pass.rule}>
                <div className="flex flex-wrap justify-between gap-1 font-medium">
                  <span>{retentionLabels[pass.rule]}</span>
                  <span>{pass.blocked ? 'Blocked' : !pass.enabled ? 'Off' : completed && pass.dryRun ? 'Report only' : 'Enabled'}</span>
                </div>
                <p className="mt-1">Candidates · {pass.candidateCount.toLocaleString()} · {formatBytes(pass.candidateBytes)}</p>
                {completed && (
                  <>
                    <p>Removed · {pass.deletedCount.toLocaleString()} · {formatBytes(pass.deletedBytes)} freed</p>
                    <p className={pass.failedCount ? 'text-state-error' : undefined}>Skipped · {pass.skippedCount.toLocaleString()} · Failed · {pass.failedCount.toLocaleString()}</p>
                  </>
                )}
                {pass.blocked && <p className="text-state-warn">{pass.candidateCount.toLocaleString()} blocked · {pass.blockedReason ?? 'Safety check failed'}</p>}
              </li>
            ))}
          </ul>
          {completed && passes.length > 0 && (
            <p role="status">Recordings removed · {passes.reduce((total, pass) => total + pass.deletedCount, 0).toLocaleString()} · {formatBytes(passes.reduce((total, pass) => total + pass.deletedBytes, 0))} freed</p>
          )}
          <div className="tabular flex flex-wrap gap-x-5 gap-y-1 text-content-muted">
            <span>{completed ? 'Before cleanup' : 'Current'} · {formatBytes(result.bytesBefore)}</span>
            <span>Limit · {formatBytes(result.bytesLimit)}</span>
            {!completed && <span>{result.wouldDeleteCount.toLocaleString()} distinct candidates · {formatBytes(result.wouldFreeBytes)}</span>}
          </div>

          {!completed && shortfall && Object.keys(result.skipped).length > 0 && (
            <div className="rounded border border-border bg-surface-sunken p-2 text-xs">
              <p className="text-content-muted">
                Not enough could be freed. Everything else was kept because:
              </p>
              <ul className="tabular mt-1 space-y-0.5 text-content-faint">
                {Object.entries(result.skipped).map(([reason, count]) => (
                  <li key={reason}>
                    {count} — {reason}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {result.blocked && (
            <p className="rounded border border-state-warn/40 p-2 text-xs text-state-warn">
              Blocked: {result.blockedReason}
            </p>
          )}

          {result.safety && (
            <ul className="space-y-0.5 text-xs">
              {result.safety.checks.map((check) => (
                <li key={check.name} className={check.passed ? 'text-content-muted' : 'text-state-error'}>
                  {check.passed ? '✓' : '✕'} {check.name}
                  {check.reason ? ` — ${check.reason}` : ''}
                </li>
              ))}
            </ul>
          )}

          {!completed && result.candidates.length > 0 && (
            <details className="text-xs">
              <summary className="cursor-pointer text-content-muted">
                Proposed candidates, including report-only rules{result.candidates.length > 50 ? ' · first 50' : ''}
              </summary>
              <ul className="tabular mt-1 space-y-0.5">
                {result.candidates.slice(0, 50).map((c) => (
                  <li key={c.recordingId} className="text-content-faint">
                    {c.filename} — {formatBytes(c.sizeBytes)}
                    {c.reason ? (
                      <span className="text-content-muted"> · {c.reason}</span>
                    ) : null}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  )
}
