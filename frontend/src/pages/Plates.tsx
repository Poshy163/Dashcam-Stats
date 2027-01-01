import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'

import Spinner from '@/components/Spinner'
import { EmptyState, ErrorState, PageHeader, Pagination, PlateText } from '@/components/ui'
import { api, mediaUrl } from '@/lib/api'
import { formatDateTime } from '@/lib/format'
import { listPage, sameList } from '@/lib/listFilters'

export default function Plates() {
  const [params, setParams] = useSearchParams()

  const page = listPage(params.get('page'))
  const q = params.get('q') ?? ''
  // The box follows the URL as well as leading it — the same reconciliation Recordings and
  // Logs already do. Seeded once and never resynced, it kept showing "ABC" after Back had
  // taken the filter out of the URL and the list below had gone back to every plate: the
  // form claiming one thing and the results another, permanently, until something else was
  // typed. An inbound /plates?q=… link opened while the page was already mounted did the
  // same in reverse.
  const [term, setTerm] = useState(q)
  const [lastUrlQ, setLastUrlQ] = useState(q)
  if (q !== lastUrlQ) {
    setLastUrlQ(q)
    setTerm(q)
  }
  const sort = params.get('sort') ?? 'last_seen_desc'
  const flagged = params.get('flagged') === 'true' ? true : undefined

  // Debounced so typing a plate does not fire a request per keystroke.
  useEffect(() => {
    // A bookmark or Back navigation already has the right search term. Only editing
    // the term should reset pagination; mounting /plates?page=2 must retain page 2.
    if (term === q) return
    const timer = setTimeout(() => {
      const next = new URLSearchParams(params)
      if (term) next.set('q', term)
      else next.delete('q')
      next.delete('page')
      if (next.toString() !== params.toString()) setParams(next, { replace: true })
    }, 250)
    return () => clearTimeout(timer)
  }, [term, q, params, setParams])

  const filters = ['plates', q, sort, flagged] as const
  const query = useQuery({
    queryKey: [...filters, page],
    placeholderData: (previous, source) => sameList(filters, source?.queryKey) ? previous : undefined,
    queryFn: () => api.plates.list({ q: q || undefined, page, pageSize: 24, sort, flagged }),
    refetchInterval: 15_000,
  })
  const quality = useQuery({
    queryKey: ['plate-quality'],
    queryFn: api.plates.quality,
    refetchInterval: 15_000,
  })
  const remaining = quality.data?.cameras.reduce((sum, camera) => sum + camera.remainingRecordings, 0) ?? 0
  const failed = quality.data?.cameras.reduce((sum, camera) => sum + camera.failedRecordings, 0) ?? 0

  /**
   * Changing a *filter* resets to page 1, which is right — the old page number means
   * nothing against a different result set. Changing the page must not go through here:
   * it would set `page` and then delete it on the next line, leaving the URL untouched
   * and the Next button apparently inert. Use `setPage` for that.
   */
  const update = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value)
    else next.delete(key)
    next.delete('page')
    setParams(next)
  }

  const setPage = (value: number) => {
    const next = new URLSearchParams(params)
    next.set('page', String(value))
    setParams(next)
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title="Licence plates"
        subtitle={query.data ? `${query.data.total} plates on record` : undefined}
      />
      {quality.isError && <ErrorState title="Could not check plate validation progress" error={quality.error} retry={() => void quality.refetch()} />}

      {quality.data && remaining > 0 && (
        <div className="card space-y-1 p-3 text-sm" role="status">
          <div className="font-medium">Updating past plate readings</div>
          <p>{remaining.toLocaleString()} recordings still need validation.
            {quality.data.queuePaused ? ' Processing is paused.' : quality.data.autoRevalidate ? ' Affected footage is queued automatically in the background.' : ' Automatic validation is disabled in Settings.'}
          </p>
          <p className="text-content-muted">{quality.data.cameras.map(camera => `${camera.name ?? 'Unknown camera'}: ${camera.currentRecordings.toLocaleString()} / ${camera.eligibleRecordings.toLocaleString()} checked`).join(' · ')}</p>
          {failed > 0 && <Link className="text-state-warn underline" to="/queue">{failed} recordings failed validation — view the queue</Link>}
        </div>
      )}

      <div className="card flex flex-wrap items-end gap-3 p-3">
        <label className="min-w-[16rem] flex-1">
          <span className="label mb-1 block text-xs">Plate</span>
          <input
            className="input font-mono uppercase tracking-wide"
            placeholder="e.g. ABC or ABC123"
            value={term}
            onChange={(e) => setTerm(e.target.value.toUpperCase())}
            autoFocus
          />
        </label>
        <label>
          <span className="label mb-1 block text-xs">Sort</span>
          <select className="input w-auto" value={sort} onChange={(e) => update('sort', e.target.value)}>
            <option value="last_seen_desc">Most recent</option>
            <option value="observations_desc">Most sightings</option>
            <option value="confidence_desc">Highest confidence</option>
            <option value="alpha">Alphabetical</option>
          </select>
        </label>
        <label className="flex items-center gap-2 pb-1.5 text-sm">
          <input
            type="checkbox"
            checked={flagged === true}
            onChange={(e) => update('flagged', e.target.checked ? 'true' : '')}
          />
          Flagged only
        </label>
      </div>

      {query.isLoading && <Spinner className="py-20" />}
      {query.isError && <ErrorState error={query.error} retry={() => query.refetch()} />}
      {query.data?.items.length === 0 && (
        <EmptyState
          title={q ? `No plates matching "${q}"` : 'No plates yet'}
          description={
            q
              ? 'Try a shorter fragment — partial matches are supported.'
              : 'Plates appear here once footage has been analysed with plate detection enabled.'
          }
        />
      )}

      <div aria-busy={query.isPlaceholderData} className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
        {query.data?.items.map((plate) => {
          const crop = mediaUrl(plate.representativeCropPath)
          const vehicle = mediaUrl(plate.representativeVehiclePath)
          return (
            <Link
              key={plate.id}
              to={`/plates/${plate.id}`}
              className="card cockpit-panel overflow-hidden p-2.5 transition-all hover:border-accent/60 hover:shadow-card hover:-translate-y-0.5"
            >
              {vehicle ? (
                <img src={vehicle} alt="" loading="lazy" className="aspect-video w-full rounded object-cover" />
              ) : (
                <div className="flex aspect-video items-center justify-center rounded bg-surface-sunken text-2xs text-content-faint">
                  no vehicle image
                </div>
              )}
              {crop && (
                <img src={crop} alt="" loading="lazy" className="mt-1.5 h-9 rounded border border-border object-contain" />
              )}
              <div className="mt-2 space-y-1">
                <div className="flex items-center gap-1.5">
                  <PlateText
                    text={plate.displayText}
                    confidence={plate.bestConfidence}
                    matchedPattern={plate.patternName}
                  />
                  {plate.flagged && <span className="badge bg-state-warn/15 text-state-warn">flagged</span>}
                </div>
                <div className="tabular text-2xs text-content-faint">
                  {plate.observationCount} {plate.observationCount === 1 ? 'sighting' : 'sightings'} · {plate.journeyCount} {plate.journeyCount === 1 ? 'journey' : 'journeys'}
                </div>
                <div className="tabular text-2xs text-content-faint">
                  last seen {formatDateTime(plate.lastSeenAt)}
                </div>
              </div>
            </Link>
          )
        })}
      </div>

      {query.data && (
        <Pagination
          page={query.data.page}
          loadingPage={query.isPlaceholderData ? page : undefined}
          pages={query.data.pages}
          total={query.data.total}
          onChange={setPage}
        />
      )}
    </div>
  )
}
