import { forwardRef, useRef, useState, type ComponentPropsWithoutRef, type MutableRefObject, type SyntheticEvent } from 'react'
import { api } from '@/lib/api'

type Props = Omit<ComponentPropsWithoutRef<'video'>, 'src'> & {
  recordingId: number
  videoCodec?: string | null
  /** The caller can still request a seek before metadata arrives or after a failed load. */
  position?: MutableRefObject<number>
}

/** Key by recording ID so each clip can choose its own stream. */
export const RecordingVideo = forwardRef<HTMLVideoElement, Props>(function RecordingVideo(
  { recordingId, videoCodec, position, onError, onLoadStart, onLoadedMetadata, onPause, onSeeked, onTimeUpdate, ...props }, ref,
) {
  const hevc = /^(hevc|h\.?265|hvc1|hev1)$/i.test(videoCodec ?? '')
  const [compatible, setCompatible] = useState(() =>
    hevc && typeof document !== 'undefined'
      && !document.createElement('video').canPlayType('video/mp4; codecs="hvc1.1.6.L120.B0"'),
  )
  const [preparing, setPreparing] = useState<'compatible' | 'retry' | null>(compatible ? 'compatible' : null)
  const ownPosition = useRef(0)
  const offset = position ?? ownPosition
  const recovering = useRef(false)
  const resume = useRef(false)
  const source = api.recordings.streamUrl(recordingId)
  // Changing src and calling load() both emit pause/timeupdate at zero. Keep
  // those events out of the timeline until we can restore the requested seek.
  const remember = (video: HTMLVideoElement) => {
    if (recovering.current || !Number.isFinite(video.currentTime)) return false
    if ((video.readyState === 0 || video.error) && video.currentTime === 0) return false
    offset.current = video.currentTime
    return true
  }
  const requestCompatible = (video: HTMLVideoElement) => {
    recovering.current = true
    resume.current = !video.paused
    setPreparing('compatible')
    setCompatible(true)
  }
  const fail = (event: SyntheticEvent<HTMLVideoElement>) => {
    recovering.current = true
    resume.current = false
    setPreparing(null)
    onError?.(event)
  }
  return <>
    <video
      {...props}
      ref={ref}
      src={compatible ? `${source}?compatibility=true` : source}
      onLoadStart={event => {
        if (recovering.current && !preparing) setPreparing('retry')
        onLoadStart?.(event)
      }}
      onPause={event => { if (remember(event.currentTarget)) onPause?.(event) }}
      onSeeked={event => { if (remember(event.currentTarget)) onSeeked?.(event) }}
      onTimeUpdate={event => { if (remember(event.currentTarget)) onTimeUpdate?.(event) }}
      onError={(event) => {
        const video = event.currentTarget
        const code = video.error?.code
        remember(video)
        if (!compatible && (code === 3 || code === 4)) {
          // MEDIA_ERR_DECODE / MEDIA_ERR_SRC_NOT_SUPPORTED. Network or user
          // cancellations do not indicate that re-encoding will help.
          requestCompatible(video)
        } else {
          fail(event)
        }
      }}
      onLoadedMetadata={(event) => {
        const video = event.currentTarget
        // An unsupported video track can leave just the AAC audio playing without an error.
        if ((hevc || compatible) && video.videoWidth === 0) {
          if (!compatible) requestCompatible(video)
          else {
            video.pause()
            fail(event)
          }
          return
        }
        recovering.current = false
        setPreparing(null)
        if (offset.current > 0) {
          if (Number.isFinite(video.duration)) offset.current = Math.min(offset.current, video.duration)
          video.currentTime = offset.current
        }
        onLoadedMetadata?.(event)
        if (resume.current) void video.play().catch(() => undefined)
        resume.current = false
      }}
    />
    {preparing && (
      <p role="status" className="bg-surface-raised p-2 text-sm text-content">
        {preparing === 'compatible' ? 'Preparing compatible video…' : 'Retrying playback…'}
      </p>
    )}
  </>
})
