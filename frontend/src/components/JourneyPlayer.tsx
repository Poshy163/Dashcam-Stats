import { useCallback, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '@/lib/api'
import { playbackSignals } from '@/lib/playbackTelemetry'
import { formatClock, formatDateTime, formatDuration, formatSpeed } from '@/lib/format'
import { buildPlayableTimeline, playbackAtTimestamp } from '@/lib/journeyPlayback'
import { ErrorState } from '@/components/ui'
import { RecordingVideo } from '@/components/RecordingVideo'
import type { JourneyDetail, Recording } from '@/lib/types'

function lastReading(ageS: number | null) {
  return ageS == null ? '—' : `— (last ${ageS.toFixed(1)}s ago)`
}

function roleName(recording: Recording): string {
  const role = recording.camera?.role
  return role ? role[0]!.toUpperCase() + role.slice(1) : recording.camera?.name ?? 'Camera'
}

/** A journey-scale player backed by the original minute clips.
 *
 * Loading one enormous generated file would make first play expensive and duplicate footage
 * on disk. This presents the surviving clips as one continuous timeline instead: reaching
 * an edge (or scrubbing anywhere) selects the right file and offset automatically. Original
 * timestamps are retained separately so the OBD overlay remains synchronized when a deleted
 * parked interval is skipped.
 */
export default function JourneyPlayer({ journey, driveId }: { journey: JourneyDetail; driveId?: string }) {
  const video = useRef<HTMLVideoElement>(null)
  const pendingOffset = useRef(0)
  const cameras = useMemo(() => {
    const roles = new Set(journey.recordings.map((recording) => recording.camera?.role ?? 'other'))
    return Array.from(roles).filter((role) => buildPlayableTimeline(journey.recordings, role).length > 0)
  }, [journey.recordings])
  const [camera, setCamera] = useState(cameras.includes('front') ? 'front' : cameras[0] ?? 'other')
  const timeline = useMemo(
    () => buildPlayableTimeline(journey.recordings, camera),
    [camera, journey.recordings],
  )
  const duration = timeline.at(-1)?.timelineEndS ?? 0
  const [clipIndex, setClipIndex] = useState(0)
  const [elapsed, setElapsed] = useState(0)
  const [absoluteTimestampMs, setAbsoluteTimestampMs] = useState(timeline[0]?.startedAtMs ?? 0)
  const [continuePlaying, setContinuePlaying] = useState(false)
  const [cameraNotice, setCameraNotice] = useState<string | null>(null)
  const [playbackError, setPlaybackError] = useState(false)
  const segment = timeline[clipIndex]
  const clip = segment?.recording
  // A bounded lookback lets a valid observation carry across a clip boundary.
  const windowStart = segment ? new Date(segment.startedAtMs - 10_000).toISOString() : undefined
  const windowEnd = segment ? new Date(segment.startedAtMs + segment.durationS * 1000).toISOString() : undefined

  const series = useQuery({
    queryKey: ['obd-series', driveId, windowStart, windowEnd],
    queryFn: () => api.obd.driveSeries(driveId!, { start: windowStart, end: windowEnd, signals: 'vehicle_speed,engine_rpm,engine_load', diagnosticPageSize: 1 }),
    enabled: Boolean(driveId && segment),
    staleTime: 300_000,
  })
  const obd = useMemo(
    () => playbackSignals(series.data, absoluteTimestampMs),
    [absoluteTimestampMs, series.data],
  )

  const seekFootage = useCallback((target: number, play = true) => {
    if (timeline.length === 0) return
    const bounded = Math.max(0, Math.min(duration, target))
    let next = timeline.findIndex((item) => bounded >= item.timelineStartS && bounded < item.timelineEndS)
    if (next < 0) next = timeline.length - 1
    const item = timeline[next]!
    const offset = Math.max(0, Math.min(item.durationS, bounded - item.timelineStartS))
    pendingOffset.current = offset
    setContinuePlaying(play && next !== clipIndex)
    if (next !== clipIndex) setPlaybackError(false)
    setClipIndex(next)
    setElapsed(bounded)
    setAbsoluteTimestampMs(item.startedAtMs + offset * 1000)
    if (next === clipIndex && video.current && !playbackError) {
      if (video.current.readyState !== 0) video.current.currentTime = offset
      if (play) void video.current.play().catch(() => undefined)
    }
  }, [clipIndex, duration, playbackError, timeline])

  const switchCamera = (role: typeof camera) => {
    if (role === camera) return
    const captureTime = segment && video.current && !playbackError && video.current.readyState !== 0
      ? segment.startedAtMs + Math.min(segment.durationS, video.current.currentTime) * 1000
      : absoluteTimestampMs
    const target = playbackAtTimestamp(buildPlayableTimeline(journey.recordings, role), captureTime)
    if (!target) return
    setContinuePlaying(target.exact && !playbackError && video.current?.paused === false)
    pendingOffset.current = target.offsetS
    setCamera(role)
    setClipIndex(target.clipIndex)
    setElapsed(target.elapsedS)
    setAbsoluteTimestampMs(target.timestampMs)
    setPlaybackError(false)
    setCameraNotice(target.exact ? null : `This angle has no footage at ${formatDateTime(new Date(captureTime).toISOString())}. Paused at the nearest available moment: ${formatDateTime(new Date(target.timestampMs).toISOString())}.`)
  }

  if (!clip || !segment) return null
  const updatePosition = () => {
    const offset = Math.min(segment.durationS, pendingOffset.current)
    setElapsed(Math.min(duration, segment.timelineStartS + offset))
    setAbsoluteTimestampMs(segment.startedAtMs + offset * 1000)
  }

  return (
    <section className="card overflow-hidden" aria-label="Journey footage">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border p-3">
        <div>
          <h2 className="font-semibold">Journey playback</h2>
          <p className="text-xs text-content-muted">
            {formatDuration(duration)} available · deleted gaps skipped · OBD kept in sync
          </p>
        </div>
        {cameras.length > 1 && (
          <div className="flex rounded-lg bg-surface-sunken p-1" aria-label="Camera angle">
            {cameras.map((role) => (
              <button key={role} aria-pressed={camera === role} className={`rounded-md px-3 py-1.5 text-xs font-semibold ${camera === role ? 'bg-surface-raised shadow-sm' : 'text-content-muted'}`} onClick={() => switchCamera(role)}>
                {roleName(journey.recordings.find((r) => (r.camera?.role ?? 'other') === role)!)}
              </button>
            ))}
          </div>
        )}
      </div>
      {cameraNotice && <p className="border-b border-border p-3 text-sm text-state-warn" role="status">{cameraNotice}</p>}
      {series.isError && <ErrorState title="Could not load the playback telemetry" error={series.error} retry={() => void series.refetch()} />}
      {playbackError && <ErrorState title="Could not play this clip" error={new Error(`Retry at ${formatClock(elapsed)} on the journey timeline or select another clip or camera.`)} retry={() => video.current?.load()} />}
      <div className="relative bg-black">
        <RecordingVideo
          ref={video}
          key={clip.id}
          position={pendingOffset}
          aria-label={`${roleName(clip)} camera, clip ${clipIndex + 1} of ${timeline.length}`}
          className="aspect-video w-full"
          recordingId={clip.id}
          videoCodec={clip.videoCodec}
          controls
          preload="metadata"
          playsInline
          onLoadedMetadata={(event) => {
            setPlaybackError(false)
            updatePosition()
            if (continuePlaying) void event.currentTarget.play().catch(() => undefined)
            setContinuePlaying(false)
          }}
          onError={() => {
            setContinuePlaying(false)
            updatePosition()
            setPlaybackError(true)
          }}
          onTimeUpdate={updatePosition}
          onPause={updatePosition}
          onSeeked={updatePosition}
          onEnded={(event) => {
            if (clipIndex < timeline.length - 1) seekFootage(segment.timelineEndS + 0.001)
            else {
              pendingOffset.current = event.currentTarget.currentTime
              updatePosition()
              setContinuePlaying(false)
              setElapsed(duration)
            }
          }}
        />
        <div className="pointer-events-none absolute left-3 top-3 flex gap-2">
          <span className="rounded-md bg-black/75 px-2 py-1 text-xs font-semibold text-white">{roleName(clip)}</span>
          <span className="rounded-md bg-black/75 px-2 py-1 text-xs tabular text-white">clip {clipIndex + 1} / {timeline.length}</span>
        </div>
        {driveId && !playbackError && !series.isError && (
          <div className="pointer-events-none border border-white/20 bg-black/80 p-2 text-xs text-white sm:absolute sm:bottom-14 sm:right-3 sm:rounded-xl sm:p-3">
            {series.isLoading ? 'Loading OBD…' : (
              <>
                <div className="font-bold tabular">{obd.speed.value != null ? <span className="text-2xl">{formatSpeed(obd.speed.value)}</span> : `Speed ${lastReading(obd.speed.ageS)}`}</div>
                <div className="mt-1 text-white/80">{obd.rpm.value != null ? `${Math.round(obd.rpm.value).toLocaleString()} rpm` : `RPM ${lastReading(obd.rpm.ageS)}`}</div>
                <div className="text-white/80">{obd.load.value != null ? `${Math.round(obd.load.value)}% load` : `Load ${lastReading(obd.load.ageS)}`}</div>
              </>
            )}
          </div>
        )}
      </div>
      <div className="space-y-2 p-3">
        <input
          className="w-full accent-accent"
          type="range"
          min={0}
          max={duration || 1}
          step={0.1}
          value={elapsed}
          aria-label="Journey timeline"
          aria-valuetext={`${formatClock(elapsed)} of ${formatClock(duration)}`}
          onChange={(event) => { setCameraNotice(null); seekFootage(Number(event.target.value), !playbackError && video.current?.paused === false) }}
        />
        <div className="flex justify-between text-xs text-content-muted">
          <span className="tabular">{formatClock(elapsed)} / {formatClock(duration)}</span>
          <span>{absoluteTimestampMs ? formatDateTime(new Date(absoluteTimestampMs).toISOString()) : '—'}</span>
        </div>
      </div>
    </section>
  )
}
