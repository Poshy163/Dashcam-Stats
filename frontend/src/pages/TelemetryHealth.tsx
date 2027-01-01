import { useEffect } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'

import Spinner from '@/components/Spinner'
import { EmptyState, ErrorState, PageHeader, Pagination, StatTile } from '@/components/ui'
import { api } from '@/lib/api'
import { formatDateTime } from '@/lib/format'
import { listPage } from '@/lib/listFilters'

const reasonLabels: Record<string, string> = {
  analysis_pending: 'Analysis unfinished',
  analysis_outdated: 'Older telemetry revision',
  reviewed_legacy: 'Reviewed legacy data',
  repair_needed: 'Repair needed',
  no_samples: 'No telemetry samples',
  gps_no_fix: 'Camera reported no fix',
  gps_unreadable: 'GPS text unreadable',
  gps_rejected: 'Rejected positions',
  gps_coverage_incomplete: 'Missing GPS samples',
  telemetry_warnings: 'Telemetry warnings',
}

export default function TelemetryHealth() {
  const [params, setParams] = useSearchParams()
  const page = listPage(params.get('page'))
  const reason = params.get('reason') ?? ''
  const dateFrom = params.get('date_from') ?? ''
  const dateTo = params.get('date_to') ?? ''
  const update = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    if (key !== 'page') next.delete('page')
    setParams(next)
  }
  const query = useQuery({
    queryKey: ['telemetry-quality', page, reason, dateFrom, dateTo],
    queryFn: () => api.telemetryQuality({ page, pageSize: 50, reason: reason || undefined, dateFrom: dateFrom || undefined, dateTo: dateTo || undefined }),
    refetchInterval: 10_000,
  })
  const lastPage = query.data ? Math.max(1, query.data.issuePages) : undefined
  useEffect(() => {
    // Processing can resolve enough issues to remove the current page during a poll.
    if (lastPage === undefined || page <= lastPage) return
    const next = new URLSearchParams(params)
    if (lastPage === 1) next.delete('page')
    else next.set('page', String(lastPage))
    setParams(next, { replace: true })
  }, [lastPage, page, params, setParams])
  if (query.isLoading) return <Spinner label="Checking telemetry…" className="py-24" />
  if (query.isError) return <div className="space-y-4"><ErrorState error={query.error} retry={() => query.refetch()} />{params.size > 0 && <button className="btn" onClick={() => setParams({})}>Clear telemetry filters</button>}</div>
  if (!query.data) return null
  const data = query.data
  const coverage = data.gpsCoverage
  // The API retains its original "degraded" total for compatibility. Older
  // revisions and analyses with zero samples have no current quality verdict.
  const currentWarnings = Math.max(0, data.degraded - data.outdatedRecordings - data.emptyRecordings)
  const coveragePercent = coverage.totalPoints > 0
    ? `${(100 * coverage.acceptedPoints / coverage.totalPoints).toFixed(1)}%`
    : 'Unknown'

  return (
    <div className="space-y-4">
      <PageHeader
        title="Telemetry health"
        subtitle={`${data.recordings.toLocaleString()} recordings in the visible library${dateFrom || dateTo ? ' within the selected dates' : ''}. Front and rear clips count separately.`}
      />
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile label="Healthy" value={data.healthy.toLocaleString()} hint="Current analysis with complete GPS" tone="ok" />
        <StatTile label="Gaps or warnings" value={currentWarnings.toLocaleString()} hint="Current analyses with samples" tone={currentWarnings ? 'warn' : 'default'} />
        <StatTile label="No GPS fix" value={data.noFix.toLocaleString()} hint="Every sample reports no GPS fix" />
        <StatTile label="Pending analysis" value={data.pending.toLocaleString()} tone={data.pending ? 'busy' : 'default'} />
      </div>
      <section className="card space-y-3 p-4" aria-label="Telemetry review">
        <h2 className="font-medium">Review and repairs</h2>
        <p className="text-sm text-content-muted">
          {data.outdatedRecordings.toLocaleString()} recordings use earlier telemetry rules.
          Reviewed older recordings are listed separately from current GPS results.
          Reprocessing telemetry also repeats detection, plate reading and summaries.
        </p>
        <div className="flex flex-wrap gap-2">
          {([
            ['no_samples', data.emptyRecordings, 'Current analyses with no samples'],
            ['repair_needed', data.repairNeededRecordings, 'Repair needed'],
            ['reviewed_legacy', data.reviewedLegacyRecordings, 'Reviewed legacy data'],
          ] as const).map(([filter, count, label]) => count != null && (
            <button key={filter} className="btn text-xs aria-pressed:border-accent" aria-pressed={reason === filter}
              onClick={() => update('reason', reason === filter ? '' : filter)}>
              {label} · {count.toLocaleString()}
            </button>
          ))}
        </div>
      </section>

      <div className="card space-y-3 p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 className="font-medium">GPS sample coverage · {coverage.recordings.toLocaleString()} current analyses with samples</h2>
          <span className="tabular text-sm">{coveragePercent} · {coverage.acceptedPoints.toLocaleString()} / {coverage.totalPoints.toLocaleString()} samples have positions</span>
        </div>
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <StatTile label="Full GPS coverage" value={coverage.fullCoverageRecordings} hint="Recordings may still have warnings" />
          <StatTile label="GPS coverage gaps" value={coverage.gapRecordings} hint="Recordings with missing or rejected positions" />
          <StatTile label="Warnings with full GPS" value={coverage.warningOnlyRecordings} hint="Recordings with positions for every sample" />
          <StatTile label="Warning samples" value={coverage.problemSamples.toLocaleString()} hint={`Across ${coverage.warningRecordings} recordings`} />
        </div>
        <p className="text-xs text-content-muted">
          No-fix samples: {coverage.noFixPoints.toLocaleString()} · unreadable GPS samples: {coverage.ocrUnreadablePoints.toLocaleString()} · rejected samples: {coverage.rejectedPoints.toLocaleString()}.
          Accepted positions include repairs and interpolation. Accuracy can still vary.
          Warnings can concern timestamps, speed, OCR or repaired GPS.
        </p>
        <p className="text-xs text-content-muted">
          Library totals: {data.totalGaps.toLocaleString()} GPS gap runs · {data.pairedRecoveries.toLocaleString()} points recovered from the paired camera.
          {' '}This page checks text extracted from recorded footage. It does not measure live Android GPS or CarPlay location delay.
        </p>
      </div>

      <div className="card flex flex-wrap items-end gap-3 p-3">
        <label><span className="label mb-1 block">Issue reason</span><select className="input" value={reason} onChange={(e) => update('reason', e.target.value)}><option value="">All reasons</option>{Object.entries(reasonLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <label><span className="label mb-1 block">From</span><input type="date" className="input" value={dateFrom} onChange={(e) => update('date_from', e.target.value)} /></label>
        <label><span className="label mb-1 block">To</span><input type="date" className="input" value={dateTo} onChange={(e) => update('date_to', e.target.value)} /></label>
        <button className="btn" onClick={() => setParams({})}>Clear filters</button>
        <p className="hint w-full">Dates filter the summary, coverage and issue list in the camera’s timezone. Issue reason filters only the issue list.</p>
      </div>
      {data.issues.length === 0 ? (
        <EmptyState title={data.issueTotal > 0 ? 'No issues on this page' : reason || dateFrom || dateTo ? 'No issues match these filters' : data.recordings ? 'Telemetry looks healthy' : 'No recordings to assess'} description={data.issueTotal > 0 ? 'The issue list changed. Returning to an available page.' : reason || dateFrom || dateTo ? 'Clear or adjust the filters to inspect other recordings.' : undefined} />
      ) : (
        <div className="card overflow-x-auto">
          <p className="px-3 py-3 text-xs text-content-muted">
            Showing {data.issues.length} of {data.issueTotal.toLocaleString()} matching recordings, ordered by longest GPS gap, then warning count.
          </p>
          <table className="w-full min-w-[52rem] text-sm">
            <thead className="border-b border-border text-left text-xs text-content-muted">
              <tr>
                <th className="p-2 font-medium">Recording</th>
                <th className="p-2 font-medium">Status</th>
                <th className="p-2 font-medium">Revision and review</th>
                <th className="p-2 font-medium">GPS positions / samples</th>
                <th className="p-2 font-medium">Gap runs</th>
                <th className="p-2 font-medium">Longest</th>
                <th className="p-2 font-medium">Recovered points</th>
                <th className="p-2 font-medium">Warning samples</th>
                <th className="p-2 font-medium">Reasons</th>
                <th className="p-2 font-medium">Recorded</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {data.issues.map((item) => (
                <tr key={item.recordingId} className="hover:bg-surface-sunken">
                  <td className="p-2">
                    <Link className="font-medium hover:text-accent" to={`/recordings/${item.recordingId}`}>
                      {item.filename}
                    </Link>
                  </td>
                  <td className="p-2 capitalize text-content-muted">{item.reasons.includes('analysis_outdated') ? 'Earlier revision' : item.reasons.includes('no_samples') ? 'No samples' : item.status.replace('_', ' ')}</td>
                  <td className="p-2 text-xs text-content-muted">{item.revision ?? 'Unknown revision'} · {item.reviewState?.replaceAll('_', ' ') ?? 'No review recorded'}</td>
                  <td className="tabular p-2">{item.fixes}/{item.points}</td>
                  <td className="tabular p-2">{item.gaps}</td>
                  <td className="tabular p-2">{item.longestGapS.toFixed(0)}s</td>
                  <td className="tabular p-2">{item.recovered}</td>
                  <td className="tabular p-2">{item.problems}</td>
                  <td className="p-2 text-xs text-content-muted">
                    <div>{item.reasons.map((reason) => reasonLabels[reason] ?? reason.replaceAll('_', ' ')).join(' · ')}</div>
                    {item.realGpsLoss > 0 && <span className="mr-2">No-fix samples: {item.realGpsLoss}</span>}
                    {item.ocrUnreadable > 0 && <span className="mr-2">Unreadable samples: {item.ocrUnreadable}</span>}
                    {item.rejected > 0 && <span>Rejected samples: {item.rejected}</span>}
                  </td>
                  <td className="tabular p-2 text-content-muted">{formatDateTime(item.startedAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <Pagination page={data.issuePage} pages={data.issuePages} total={data.issueTotal} onChange={(value) => update('page', String(value))} />
    </div>
  )
}
