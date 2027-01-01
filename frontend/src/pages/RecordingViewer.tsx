import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'

import Spinner from '@/components/Spinner'
import { RecordingVideo } from '@/components/RecordingVideo'
import {
  DerivedHint,
  ErrorState,
  PageHeader,
  PlateText,
  StateBadge,
} from '@/components/ui'
import { api, mediaUrl } from '@/lib/api'
import { clipWindow } from '@/lib/clipWindow'
import { historyOnly } from '@/lib/journeyPlayback'
import { recordingTelemetry } from '@/lib/playbackTelemetry'
import { cn } from '@/lib/cn'
import {
  formatBytes,
  formatClock,
  formatCoords,
  formatDateTime,
  formatDuration,
  formatSpeed,
} from '@/lib/format'
import type { RecordingNeighbour, StageState } from '@/lib/types'
import { rowIdFilter } from '@/lib/listFilters'

const REPROCESS_OPTIONS = [
  ['everything', 'Everything'],
  ['metadata', 'From metadata'],
  ['telemetry', 'From telemetry'],
  ['detection', 'Object detection'],
  ['plates', 'Licence plate detection'],
] as const

const EXPORT_CLIP_SECONDS = 30
const SEEK_STEP_SECONDS = 5

const PLAYER_EXCLUSIONS = [
  'input', 'textarea', 'select', 'button', 'a', 'video', 'audio', 'summary', '[contenteditable]',
  '[role="button"]', '[role="slider"]', '[role="switch"]', '[role="checkbox"]', '[role="radio"]',
  '[role="tab"]', '[role="textbox"]', '[role="combobox"]', '[role="listbox"]', '[role="menu"]',
].join(', ')

function NeighbourLink({ neighbour, direction, loading }: { neighbour: RecordingNeighbour | null | undefined; direction: 'previous' | 'next'; loading: boolean }) {
  const label = direction === 'previous' ? '← Previous clip' : 'Next clip →'
  if (!neighbour) {
    return (
      <span className={cn('btn cursor-default opacity-50', direction === 'next' && 'ml-auto')} aria-disabled="true" title={loading ? 'Looking up adjacent clips' : 'No more footage from this camera in that direction'}>
        {label}
      </span>
    )
  }
  return (
    <Link
      to={`/recordings/${neighbour.id}`}
      className={cn('btn min-w-0', direction === 'next' && 'ml-auto')}
      title={`${neighbour.filename}${neighbour.startedAt ? ` · ${formatDateTime(neighbour.startedAt)}` : ''}`}
      rel={direction === 'previous' ? 'prev' : 'next'}
      aria-keyshortcuts={direction === 'previous' ? 'Shift+ArrowLeft' : 'Shift+ArrowRight'}
    >
      {label}
    </Link>
  )
}

const CLASS_COLOUR: Record<string, string> = {
  car: 'bg-cyan text-slate-950 font-bold',
  truck: 'bg-accent text-slate-950 font-bold',
  bus: 'bg-state-warn text-slate-950',
  motorcycle: 'bg-state-ok text-slate-950',
  bicycle: 'bg-state-ok text-slate-950',
  person: 'bg-state-error text-white',
}

/**
 * What an empty result actually means for a stage.
 *
 * "No objects detected in this recording" is a claim about the footage. When the stage
 * never ran it is not merely unhelpful, it is false — and it is exactly the empty state
 * that let a total detection outage sit unnoticed across 671 recordings, because nothing
 * on any screen distinguished "analysed, found nothing" from "never analysed". The API has
 * always sent the stage state; no component read it.
 */
function emptyStateFor(stage: StageState, noun: string): string {
  switch (stage) {
    case 'done':
      return `No ${noun} in this recording.`
    case 'failed':
      return `Analysis failed for this recording, so no ${noun} were recorded. Reprocess to try again.`
    case 'running':
      return `Analysis is still running; ${noun} will appear when it finishes.`
    default:
      return `This recording has not been analysed for ${noun}. Reprocess it to fill this in.`
  }
}

function detectionCoverageLabel(stage: StageState): string {
  switch (stage) {
    case 'done':
      return 'Sampled analysis completed'
    case 'running':
      return 'Analysis still running; coverage is incomplete'
    case 'failed':
      return 'Analysis failed; coverage may be incomplete'
    case 'skipped':
      return 'Object detection was skipped'
    default:
      return 'Object detection has not run yet'
  }
}

/**
 * What the overlay reader saw, for the frame currently on screen.
 *
 * Every telemetry bug in this project was found by pulling a frame, cropping the strip and
 * looking at the thresholded mask. That loop lived in throwaway scripts against a mounted
 * share; putting it in the app means the next one can be diagnosed from the page that
 * shows the problem, by whoever is looking at it.
 *
 * Fetched on demand rather than as the video plays: it decodes a frame server-side, which
 * is far too expensive to run on every timeupdate.
 */
function OsdDebugPanel({
  recordingId,
  time,
  autoOpen,
  openAt,
}: {
  recordingId: number
  time: number
  /** Arrived from a link that asked for this panel, so read a frame without being asked. */
  autoOpen: boolean
  /** Offset the link asked for, when it named one. */
  openAt?: number
}) {
  const [pinned, setPinned] = useState<number | null>(
    autoOpen ? (Number.isFinite(openAt) ? Number(openAt) : 0) : null,
  )
  const at = pinned ?? 0
  const section = useRef<HTMLElement>(null)

  const debug = useQuery({
    queryKey: ['osd-debug', recordingId, at],
    queryFn: () => api.recordings.osdDebug(recordingId, at),
    enabled: pinned !== null,
    staleTime: 60_000,
  })

  useEffect(() => {
    // The panel sits well below the player, so a deep link that only opened it would land
    // at the top of the page and leave the reader hunting for what they clicked on.
    if (autoOpen) section.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }, [autoOpen])

  return (
    <section id="overlay-reader" ref={section} className="card p-3">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h2 className="text-sm font-semibold">Overlay reader</h2>
        <button className="btn text-xs" onClick={() => setPinned(Number(time.toFixed(2)))}>
          {pinned === null ? 'Inspect this frame' : 'Re-read at ' + formatClock(time)}
        </button>
      </div>

      {pinned === null && (
        <p className="hint">
          Shows the frame, the strip cropped from it, and the thresholded image the glyph
          classifier actually reads &mdash; the three places a telemetry problem can hide.
        </p>
      )}

      {debug.isLoading && <Spinner label="Decoding that frame…" className="py-6" />}
      {debug.isError && <ErrorState error={debug.error} retry={() => debug.refetch()} />}

      {debug.data && (
        <div className="space-y-2">
          {debug.data.rereadAvailable ? (
            <img
              src={api.recordings.osdDebugImage(recordingId, at)}
              alt="Frame, cropped overlay strip, and the thresholded mask"
              className="w-full rounded border border-border"
            />
          ) : (
            <p className="rounded border border-state-warn/40 bg-state-warn/5 p-2 text-xs text-state-warn">
              {debug.data.rereadError}. The stored processing sample below is still
              available and is the authoritative result used by the application.
            </p>
          )}
          <div className="rounded border border-border p-2">
            <div className="mb-1 text-xs font-medium">Canonical timeline</div>
            <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs sm:grid-cols-4">
              <div>
                <dt className="text-content-faint">Frame number</dt>
                <dd className="tabular">{debug.data.timeline.frameNumber ?? '—'}</dd>
              </div>
              <div>
                <dt className="text-content-faint">Video PTS</dt>
                <dd className="tabular">{debug.data.timeline.videoPtsS.toFixed(3)}s</dd>
              </div>
              <div>
                <dt className="text-content-faint">Expected time</dt>
                <dd className="tabular">{formatDateTime(debug.data.timeline.expectedAt)}</dd>
              </div>
              <div>
                <dt className="text-content-faint">Stored sample delta</dt>
                <dd className="tabular">
                  {debug.data.storedSample ? `${debug.data.storedSample.dtS.toFixed(3)}s` : '—'}
                </dd>
              </div>
            </dl>
          </div>
          {debug.data.storedSample && (
            <div className="rounded border border-border p-2">
              <div className="mb-1 text-xs font-medium">Stored processing sample</div>
              <div className="tabular break-all text-xs">
                {debug.data.storedSample.rawText || '(nothing decoded)'}
              </div>
              <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-xs sm:grid-cols-3">
                <div>
                  <dt className="text-content-faint">Sample offset</dt>
                  <dd className="tabular">{debug.data.storedSample.tOffsetS.toFixed(3)}s</dd>
                </div>
                <div>
                  <dt className="text-content-faint">Time</dt>
                  <dd>{debug.data.storedSample.quality.timeStatus ?? 'unknown'} · {debug.data.storedSample.quality.timeSource ?? 'unknown'}</dd>
                </div>
                <div>
                  <dt className="text-content-faint">GPS</dt>
                  <dd>{debug.data.storedSample.quality.gpsStatus ?? 'unknown'} · {debug.data.storedSample.quality.gpsSource ?? 'none'}</dd>
                </div>
                <div>
                  <dt className="text-content-faint">Position</dt>
                  <dd className="tabular">
                    {debug.data.storedSample.hasFix
                      ? formatCoords(debug.data.storedSample.lat, debug.data.storedSample.lon)
                      : 'unavailable'}
                  </dd>
                </div>
                <div>
                  <dt className="text-content-faint">Candidates</dt>
                  <dd>{debug.data.storedSample.quality.candidateCount ?? 1}</dd>
                </div>
                <div>
                  <dt className="text-content-faint">Interpolated</dt>
                  <dd>{debug.data.storedSample.quality.interpolated ? 'yes' : 'no'}</dd>
                </div>
              </dl>
              {(debug.data.storedSample.quality.problems?.length ?? 0) > 0 && (
                <ul className="mt-2 space-y-0.5 text-xs text-state-warn">
                  {debug.data.storedSample.quality.problems?.map((problem) => (
                    <li key={problem}>{problem}</li>
                  ))}
                </ul>
              )}
            </div>
          )}
          <div className="text-xs font-medium">Seeked frame re-read</div>
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs sm:grid-cols-3">
            <div>
              <dt className="text-content-faint">Decoded</dt>
              <dd className="tabular break-all">{debug.data.decodedText || '—'}</dd>
            </div>
            <div>
              <dt className="text-content-faint">Confidence</dt>
              <dd className="tabular">{debug.data.confidence.toFixed(2)}</dd>
            </div>
            <div>
              <dt className="text-content-faint">Glyphs found</dt>
              <dd className="tabular">{debug.data.glyphs}</dd>
            </div>
            <div>
              <dt className="text-content-faint">Position</dt>
              <dd className="tabular">
                {debug.data.parsed.hasFix
                  ? formatCoords(debug.data.parsed.lat, debug.data.parsed.lon)
                  : 'no fix'}
              </dd>
            </div>
            <div>
              <dt className="text-content-faint">Parse status</dt>
              <dd>{debug.data.parsed.timeStatus} / {debug.data.parsed.gpsStatus}</dd>
            </div>
            <div>
              <dt className="text-content-faint">Speed</dt>
              <dd className="tabular">{formatSpeed(debug.data.parsed.speedKmh)}</dd>
            </div>
            <div>
              <dt className="text-content-faint">Templates</dt>
              <dd>{debug.data.templatesLoaded ? 'loaded' : 'missing'}</dd>
            </div>
          </dl>
          {debug.data.parsed.problems.length > 0 && (
            <ul className="space-y-0.5 text-xs text-state-warn">
              {debug.data.parsed.problems.map((problem) => (
                <li key={problem}>{problem}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  )
}


export default function RecordingViewer() {
  const { id } = useParams()
  const recordingId = rowIdFilter(id ?? null)
  if (recordingId === undefined) return (
    <div className="space-y-4">
      <ErrorState title="Invalid recording ID" error={new Error('Choose a recording with a valid positive whole-number ID.')} />
      <Link to="/recordings" className="btn">Back to recordings</Link>
    </div>
  )
  return <RecordingViewerContent key={recordingId} recordingId={recordingId} />
}

function RecordingViewerContent({ recordingId }: { recordingId: number }) {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const client = useQueryClient()
  const videoRef = useRef<HTMLVideoElement>(null)
  const position = useRef(0)
  const [currentTime, setCurrentTime] = useState(0)
  const [playbackFailed, setPlaybackFailed] = useState(false)
  const lastUpdate = useRef(0)
  const [stage, setStage] = useState<string>('everything')

  // `?debug=1` opens the overlay reader and scrolls to it; `&t=` picks the frame. That
  // link is what the queue points at for the job running right now, so arriving here
  // should land on the panel rather than at the top of a page the reader must then search.
  const wantsDebug = params.get('debug') === '1'
  const debugAt = Number(params.get('t') ?? 0)

  const recording = useQuery({
    queryKey: ['recording', recordingId],
    queryFn: () => api.recordings.get(recordingId),
    enabled: Number.isFinite(recordingId),
  })
  const telemetry = useQuery({
    queryKey: ['recording-telemetry', recordingId],
    queryFn: () => api.recordings.telemetry(recordingId),
    enabled: Number.isFinite(recordingId),
  })
  const detections = useQuery({
    queryKey: ['recording-detections', recordingId],
    queryFn: () => api.recordings.detections(recordingId),
    enabled: Number.isFinite(recordingId),
  })
  const plates = useQuery({
    queryKey: ['recording-plates', recordingId],
    queryFn: () => api.recordings.plates(recordingId),
    enabled: Number.isFinite(recordingId),
  })
  const neighbours = useQuery({
    queryKey: ['recording-neighbours', recordingId],
    queryFn: () => api.recordings.neighbours(recordingId),
    enabled: Number.isFinite(recordingId),
  })

  const reprocess = useMutation({
    mutationFn: () => api.recordings.reprocess(recordingId, [stage]),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ['recording', recordingId] })
      client.invalidateQueries({ queryKey: ['jobs'] })
      // The counts as well as the list, or the Queue page this navigates to shows the
      // pre-request figures until its next poll.
      client.invalidateQueries({ queryKey: ['queue-stats'] })
      navigate('/queue')
    },
  })
  const updateEvent = useMutation({
    mutationFn: (patch: { protected?: boolean; eventType?: string | null }) =>
      api.recordings.updateEvent(recordingId, patch),
    onSuccess: async (updated) => {
      const key = ['recording', recordingId]
      // A background read can have started before the protection write committed.
      await client.cancelQueries({ queryKey: key, exact: true })
      client.setQueryData(key, updated)
      for (const root of ['recordings', 'journey', 'search', 'retention']) {
        void client.invalidateQueries({ queryKey: [root] })
      }
    },
  })

  const seek = useCallback((t: number, play = true) => {
    if (!Number.isFinite(t)) return
    const video = videoRef.current
    const duration = video && Number.isFinite(video.duration) ? video.duration : recording.data?.durationS
    const next = Math.max(0, Math.min(t, duration && duration > 0 ? duration : Infinity))
    position.current = next
    setCurrentTime(next)
    if (!video || playbackFailed) return
    if (video.readyState !== 0) video.currentTime = next
    if (play) void video.play().catch(() => undefined)
  }, [playbackFailed, recording.data?.durationS])

  // Deep links from plate sightings and journey maps carry ?t=<seconds>.
  const requestedTime = Number(params.get('t') ?? NaN)
  const lastRequest = useRef<number>()
  useEffect(() => {
    if (!recording.data || Object.is(lastRequest.current, requestedTime)) return
    lastRequest.current = requestedTime
    seek(requestedTime, false)
  }, [requestedTime, recording.data, seek])

  // Throttle routine playback only. A seek, pause or end must always be exact.
  const updateTime = (video: HTMLVideoElement, final = false) => {
    const now = performance.now()
    if (!final && now - lastUpdate.current < 250) return
    lastUpdate.current = now
    setCurrentTime(video.currentTime)
  }

  const { point, ageS } = useMemo(
    () => recordingTelemetry(telemetry.data ?? [], currentTime),
    [telemetry.data, currentTime],
  )

  // Dashcam footage is a chain of fixed-length files; reviewing an incident means
  // stepping along it, which the Back button and a 563-page list cannot do.
  const previousId = neighbours.isSuccess ? neighbours.data.previous?.id : undefined
  const nextId = neighbours.isSuccess ? neighbours.data.next?.id : undefined
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return
      if (event.target instanceof Element && event.target.closest(PLAYER_EXCLUSIONS)) return
      const video = videoRef.current
      switch (event.key) {
        case 'ArrowLeft':
        case 'ArrowRight': {
          const forward = event.key === 'ArrowRight'
          if (event.shiftKey) {
            const target = forward ? nextId : previousId
            if (target === undefined || event.repeat) return
            navigate(`/recordings/${target}`)
            event.preventDefault()
          } else if (video) {
            const offset = playbackFailed || video.readyState === 0 ? position.current : video.currentTime
            seek(offset + (forward ? SEEK_STEP_SECONDS : -SEEK_STEP_SECONDS), false)
            event.preventDefault()
          }
          return
        }
        case ' ':
        case 'k':
          if (video && !playbackFailed) {
            event.preventDefault()
            if (event.repeat) return
            if (video.paused) void video.play().catch(() => undefined)
            else video.pause()
          }
          return
        default:
          return
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [navigate, previousId, nextId, playbackFailed, seek])

  if (recording.isLoading) return <Spinner label="Loading recording…" className="py-24" />
  if (recording.isError) return <ErrorState error={recording.error} retry={() => recording.refetch()} />
  if (!recording.data) return null

  const r = recording.data
  const history = historyOnly(r)
  const unavailable = history || r.state === 'settling'
  const duration = r.durationS ?? 0
  const tracks = detections.data ?? []
  const exportUrl = (time: number) => {
    const range = clipWindow(time, EXPORT_CLIP_SECONDS, r.durationS)
    return api.recordings.exportClipUrl(r.id, range.start, range.end)
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={r.filename}
        subtitle={
          <span className="flex flex-wrap items-center gap-2">
            <StateBadge state={r.state} />
            <span>{r.camera?.name ?? 'Unknown camera'}</span>
            <span>{formatDateTime(r.startedAt)}</span>
            {r.protected && <span className="rounded-full bg-state-ok/15 px-2 py-0.5 text-xs text-state-ok">Protected event</span>}
            {r.timeFromOsd && (
              <span className="text-xs text-content-faint" title="Time read from the camera's on-screen overlay">
                clock from overlay
              </span>
            )}
          </span>
        }
        actions={
          <>
            {!history && <button
              className={cn('btn', r.protected && 'btn-primary')}
              aria-pressed={r.protected}
              onClick={() => updateEvent.mutate({ protected: !r.protected })}
              disabled={updateEvent.isPending}
            >
              {r.protected ? 'Protected' : 'Protect clip'}
            </button>}
            {!history && !playbackFailed && <a
              className="btn"
              href={exportUrl(currentTime)}
              onClick={event => { event.currentTarget.href = exportUrl(videoRef.current?.currentTime ?? currentTime) }}
              title="Download 30 seconds around the current playback position"
            >
              Export 30s
            </a>}
            <a className="btn" href={api.recordings.exportMetadataUrl(r.id)}>GPS + plate data</a>
            <select disabled={unavailable || reprocess.isPending} aria-label="Recording analysis stages" className="input w-auto" value={stage} onChange={(e) => setStage(e.target.value)}>
              {REPROCESS_OPTIONS.map(([value, label]) => (
                <option key={value} value={value}>{label}</option>
              ))}
            </select>
            <button className="btn" onClick={() => reprocess.mutate()} disabled={unavailable || reprocess.isPending}>
              Reprocess
            </button>
          </>
        }
      />

      {updateEvent.isError && <ErrorState title="Could not update clip protection" error={updateEvent.error} />}
      {reprocess.isError && <ErrorState title="Could not reprocess this recording" error={reprocess.error} />}

      {r.eventType && (
        <div className="card flex items-center gap-3 border-state-warn/40 p-3 text-sm">
          <span className="font-medium text-state-warn">Event detected:</span>
          <span>{r.eventType.replaceAll('_', ' ')}</span>
          {!history && !r.protected && (
            <button className="btn ml-auto text-xs" disabled={updateEvent.isPending} onClick={() => updateEvent.mutate({ protected: true })}>
              Keep permanently
            </button>
          )}
        </div>
      )}

      {r.state === 'failed' && r.errorMessage && (
        <div className="card border-state-error/40 p-3">
          <div className="text-sm font-medium text-state-error">Processing failed</div>
          <p className="mt-1 text-sm text-content-muted">{r.errorMessage}</p>
        </div>
      )}

      {r.sourceDamaged && (
        <div className="card border-state-warn/40 p-3">
          <div className="text-sm font-medium text-state-warn">This file is damaged</div>
          <p className="mt-1 text-sm text-content-muted">
            The camera wrote a file the decoder cannot fully read, so playback may stutter,
            show blocky artefacts or stop early. Nothing here can repair it — the picture
            was never written correctly.
          </p>
          {r.warnings.length > 0 && (
            <ul className="mt-2 space-y-0.5 text-xs text-content-faint">
              {r.warnings.map((w) => (
                <li key={w}>{w}</li>
              ))}
            </ul>
          )}
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(18rem,1fr)]">
        <div className="space-y-3">
          {neighbours.isError ? (
            <ErrorState title="Could not load adjacent clips" error={neighbours.error} retry={() => void neighbours.refetch()} />
          ) : (
            <nav aria-label="Adjacent recordings" aria-busy={neighbours.isPending} className="flex items-center justify-between gap-3 text-xs">
              <NeighbourLink neighbour={neighbours.data?.previous} direction="previous" loading={neighbours.isPending} />
              <span className="hidden font-mono text-2xs text-content-faint sm:inline" title="Space: play / pause · ← →: seek 5 s · Shift+← →: previous / next clip">
                Space · ← → · Shift+← →
              </span>
              <NeighbourLink neighbour={neighbours.data?.next} direction="next" loading={neighbours.isPending} />
            </nav>
          )}
          {history ? (
            <div className="card space-y-2 p-4 text-sm">
              <h2 className="font-semibold">History only</h2>
              <p>{r.fileMissing ? 'This recording is no longer on disk.' : 'This recording is unavailable.'} You can still review saved analysis and export its data.</p>
              {duration > 0 && (
                <label className="block">Review saved timeline · {formatClock(currentTime)}
                  <input type="range" className="block w-full" min={0} max={duration} step={0.1}
                    value={currentTime} onChange={event => setCurrentTime(Number(event.target.value))} />
                </label>
              )}
            </div>
          ) : (
            <RecordingVideo
              key={r.id}
              ref={videoRef}
              position={position}
              aria-label={`Recording ${r.filename}`}
              className="w-full rounded-lg bg-black"
              recordingId={r.id}
              videoCodec={r.videoCodec}
              controls
              preload="metadata"
              playsInline
              onTimeUpdate={event => updateTime(event.currentTarget)}
              onPause={event => updateTime(event.currentTarget, true)}
              onSeeked={event => updateTime(event.currentTarget, true)}
              onEnded={event => updateTime(event.currentTarget, true)}
              onLoadedMetadata={() => { setPlaybackFailed(false); setCurrentTime(position.current) }}
              onError={() => { setPlaybackFailed(true); setCurrentTime(position.current) }}
            />
          )}
          {playbackFailed && !history && (
            <ErrorState title="Could not play this recording" error={new Error(`The video could not be loaded or decoded. Retry at ${formatClock(currentTime)} or choose another clip.`)}
              retry={() => videoRef.current?.load()} />
          )}

          <section className="card p-3">
            <div className="mb-2 flex items-baseline justify-between">
              <h2 className="text-sm font-semibold">Detections</h2>
              <span className="tabular text-xs text-content-faint">
                {formatClock(currentTime)} / {formatClock(duration)}
              </span>
            </div>

            {detections.isLoading ? (
              <Spinner label="Loading detections…" />
            ) : detections.isError ? (
              <ErrorState title="Could not load detections" error={detections.error} retry={() => void detections.refetch()} />
            ) : tracks.length === 0 ? (
              <p className="hint">{emptyStateFor(r.detectionState, 'objects detected')}</p>
            ) : (
              <div className="space-y-2">
                <div
                  className="relative h-16 w-full overflow-hidden rounded bg-surface-sunken"
                  aria-label="Object activity timeline"
                >
                  {tracks.map((track) => {
                    const left = duration ? (track.firstSeenOffsetS / duration) * 100 : 0
                    const width = duration
                      ? Math.max(0.8, ((track.lastSeenOffsetS - track.firstSeenOffsetS) / duration) * 100)
                      : 1
                    const row = ['car', 'truck', 'bus'].includes(track.classLabel) ? 0 : 1
                    return (
                      <button
                        key={track.id}
                        className={cn(
                          'absolute h-4 rounded-sm opacity-80 transition-opacity hover:opacity-100',
                          CLASS_COLOUR[track.classLabel] ?? 'bg-state-idle',
                        )}
                        style={{ left: `${left}%`, width: `${width}%`, top: row === 0 ? 6 : 30 }}
                        title={`${track.classLabel} · ${formatClock(track.firstSeenOffsetS)}`}
                        onClick={() => seek(track.firstSeenOffsetS)}
                        aria-label={`Seek to ${track.classLabel} at ${formatClock(track.firstSeenOffsetS)}`}
                      />
                    )
                  })}
                  <div
                    className="absolute inset-x-1 bottom-1.5 h-1 overflow-hidden rounded-full bg-border"
                    title={detectionCoverageLabel(r.detectionState)}
                  >
                    {r.detectionState === 'done' && <div className="h-full w-full bg-state-ok" />}
                  </div>
                  {duration > 0 && (
                    <div
                      className="pointer-events-none absolute top-0 h-full w-px bg-content"
                      style={{ left: `${(currentTime / duration) * 100}%` }}
                    />
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-content-faint">
                  <span className="inline-flex items-center gap-1.5">
                    <span className="h-2.5 w-3 rounded-sm bg-state-busy" />
                    Object activity
                  </span>
                  <span className="inline-flex items-center gap-1.5">
                    <span
                      className={cn(
                        'h-1 w-3 rounded-full',
                        r.detectionState === 'done' ? 'bg-state-ok' : 'bg-border',
                      )}
                    />
                    {detectionCoverageLabel(r.detectionState)}
                  </span>
                  {r.detectionState === 'done' && (
                    <span>Blank areas have no stored detections; sampling or partial decoding can leave gaps.</span>
                  )}
                </div>
              </div>
            )}
          </section>
        </div>

        <div className="space-y-3">
          <section className="card cockpit-panel p-4">
            <div className="hud-tag mb-2">
              <span className="h-1.5 w-1.5 rounded-full bg-cyan animate-pulse"></span>
              Telemetry
            </div>
            {telemetry.isLoading ? (
              <Spinner label="Loading telemetry…" />
            ) : telemetry.isError ? (
              <ErrorState title="Could not load telemetry" error={telemetry.error} retry={() => void telemetry.refetch()} />
            ) : telemetry.data && telemetry.data.length > 0 ? (
              <div className="space-y-3">
                {!point && <p className="hint">{ageS == null ? 'No telemetry yet at this position.' : `Telemetry gap · last sample ${ageS.toFixed(1)}s ago.`}</p>}
                <div className="rounded-xl border border-accent/40 bg-surface-sunken/80 p-3 flex items-center justify-between shadow-inner">
                  <div>
                    <span className="font-mono text-2xs uppercase tracking-wider text-content-muted">Vehicle Speed</span>
                    <div className="font-mono text-3xl font-black text-accent">{formatSpeed(point?.speedKmh)}</div>
                  </div>
                  <div className="text-right font-mono text-2xs space-y-1">
                    <div>HDG: <span className="text-content font-bold">{point?.headingDeg != null ? `${Math.round(point.headingDeg)}°` : '—'}</span></div>
                    <div>OCR CONF: <span className="text-cyan font-bold">{point?.ocrConfidence != null ? `${Math.round(point.ocrConfidence * 100)}%` : '—'}</span></div>
                  </div>
                </div>

                <dl className="space-y-1.5 text-xs font-mono">
                  <Row label="Timestamp" value={point?.capturedAt ? formatDateTime(point.capturedAt) : '—'} />
                  <Row
                    label="GPS Position"
                    value={
                      point?.hasFix ? (
                        <span className="text-content font-semibold">
                          {formatCoords(point.lat, point.lon)}
                          {point.quality.interpolated && (
                            <span className="ml-1 text-2xs text-cyan">(interp)</span>
                          )}
                        </span>
                      ) : point?.quality.gpsStatus === 'no_fix' ? (
                        <span className="text-state-warn">No GPS fix</span>
                      ) : (
                        'Position unavailable'
                      )
                    }
                  />
                  <Row
                    label="True Heading"
                    value={
                      point?.headingDeg != null ? (
                        <DerivedHint>{Math.round(point.headingDeg)}°</DerivedHint>
                      ) : (
                        '—'
                      )
                    }
                  />
                </dl>
              </div>
            ) : (
              <p className="hint font-mono text-xs">
                {emptyStateFor(r.telemetryState, 'telemetry samples')}
              </p>
            )}
          </section>

          <section className="card p-3">
            <h2 className="mb-2 text-sm font-semibold">
              Licence plates {plates.data?.length ? `(${plates.data.length})` : ''}
            </h2>
            {plates.isLoading ? (
              <Spinner label="Loading plate sightings…" />
            ) : plates.isError ? (
              <ErrorState title="Could not load plate sightings" error={plates.error} retry={() => void plates.refetch()} />
            ) : plates.data && plates.data.length > 0 ? (
              <ul className="space-y-2">
                {plates.data.map((observation) => (
                  <li key={observation.id} className="flex items-center gap-2">
                    {mediaUrl(observation.plateCropPath) && (
                      <img
                        src={mediaUrl(observation.plateCropPath)}
                        alt=""
                        className="h-8 rounded border border-border object-contain"
                      />
                    )}
                    <button className="min-w-0 flex-1 text-left" onClick={() => seek(observation.tOffsetS)}>
                      <PlateText text={observation.normalisedText} confidence={observation.ocrConfidence} />
                      <div className="tabular text-2xs text-content-faint">
                        {formatClock(observation.tOffsetS)}
                        {observation.confirmation === 'multi_frame' && ` · ${observation.voteCount} frames agreed`}
                        {observation.confirmation === 'single_frame' && ' · single-frame read'}
                      </div>
                    </button>
                    <Link to={`/plates/${observation.plateId}`} className="text-xs text-accent">
                      history
                    </Link>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="hint">{emptyStateFor(r.plateState, 'plates read')}</p>
            )}
          </section>

          {!history && <OsdDebugPanel
            recordingId={r.id}
            time={currentTime}
            autoOpen={wantsDebug}
            openAt={debugAt}
          />}

          <section className="card p-3">
            <h2 className="mb-2 text-sm font-semibold">Details</h2>
            <dl className="space-y-1.5 text-sm">
              <Row label="Duration" value={formatDuration(r.durationS)} />
              <Row label="Size" value={formatBytes(r.sizeBytes)} />
              <Row label="Container" value={r.container ?? 'Unknown'} />
              <Row label="Codec" value={r.videoCodec ?? '—'} />
              <Row label="Video profile" value={r.videoProfile ?? 'Unknown'} />
              <Row label="Resolution" value={r.width ? `${r.width}×${r.height}` : '—'} />
              <Row label="Frame rate" value={r.fps ? `${r.fps.toFixed(2)} fps` : '—'} />
              <Row label="Declared frame rate" value={r.fpsContainer != null ? `${r.fpsContainer.toFixed(2)} fps` : 'Unknown'} />
              <Row label="Bitrate" value={r.bitrate != null ? `${(r.bitrate / 1_000_000).toFixed(2)} Mbit/s` : 'Unknown'} />
              <Row label="Pixel format" value={r.pixFmt ?? 'Unknown'} />
              <Row label="Audio" value={r.metadataState !== 'done' ? 'Unknown' : r.hasAudio ? (r.audioCodec ?? 'present') : 'none'} />
              {r.hasAudio && <>
                <Row label="Audio sample rate" value={r.audioSampleRate != null ? `${r.audioSampleRate} Hz` : 'Unknown'} />
                <Row label="Audio channels" value={r.audioChannels ?? 'Unknown'} />
              </>}
              <Row label="Capture time source" value={!r.startedAt ? 'Unknown' : r.timeFromOsd ? 'Overlay OCR' : 'Filename'} />
              {r.journeyId && (
                <div className="flex justify-between gap-3">
                  <dt className="text-content-muted">Journey</dt>
                  <dd>
                    <Link to={`/journeys/${r.journeyId}`} className="text-accent hover:underline">
                      view
                    </Link>
                  </dd>
                </div>
              )}
            </dl>
            <p className="hint mt-3">
              Media properties come from the stored file probe. The frame rate may be
              recovered when the declared rate is implausible. Capture time uses the
              configured timezone; an overlay time is an OCR estimate.
            </p>
          </section>
        </div>
      </div>
    </div>
  )
}

function Row({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="flex justify-between gap-3">
      <dt className="shrink-0 text-content-muted">{label}</dt>
      <dd className="tabular truncate text-right">{value}</dd>
    </div>
  )
}
