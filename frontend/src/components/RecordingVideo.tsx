import { forwardRef, useRef, useState, type ComponentPropsWithoutRef } from 'react'
import { api } from '@/lib/api'

type Props = Omit<ComponentPropsWithoutRef<'video'>, 'src'> & {
  recordingId: number
  videoCodec?: string | null
}

/** Key by recording ID so each clip can choose its own stream. */
export const RecordingVideo = forwardRef<HTMLVideoElement, Props>(function RecordingVideo(
  { recordingId, videoCodec, onError, onLoadedMetadata, ...props }, ref,
) {
  const hevc = /^(hevc|h\.?265|hvc1|hev1)$/i.test(videoCodec ?? '')
  const [compatible, setCompatible] = useState(() =>
    hevc && typeof document !== 'undefined'
      && !document.createElement('video').canPlayType('video/mp4; codecs="hvc1.1.6.L120.B0"'),
  )
  const [preparing, setPreparing] = useState(compatible)
  const resume = useRef({ time: 0, playing: false })
  const source = api.recordings.streamUrl(recordingId)
  const requestCompatible = (video: HTMLVideoElement) => {
    resume.current = { time: video.currentTime, playing: !video.paused }
    setPreparing(true)
    setCompatible(true)
  }
  return <>
    <video
      {...props}
      ref={ref}
      src={compatible ? `${source}?compatibility=true` : source}
      onError={(event) => {
        const video = event.currentTarget
        const code = video.error?.code
        if (!compatible && (code === 3 || code === 4)) {
          // MEDIA_ERR_DECODE / MEDIA_ERR_SRC_NOT_SUPPORTED. Network or user
          // cancellations do not indicate that re-encoding will help.
          requestCompatible(video)
        } else {
          setPreparing(false)
          onError?.(event)
        }
      }}
      onLoadedMetadata={(event) => {
        // An unsupported video track can leave just the AAC audio playing without an error.
        if (hevc && !compatible && event.currentTarget.videoWidth === 0) {
          requestCompatible(event.currentTarget)
          return
        }
        setPreparing(false)
        onLoadedMetadata?.(event)
        if (compatible) {
          const video = event.currentTarget
          if (resume.current.time > 0) video.currentTime = Math.min(resume.current.time, video.duration)
          if (resume.current.playing) void video.play().catch(() => undefined)
        }
      }}
    />
    {preparing && <p role="status" className="p-2 text-sm">Preparing compatible video…</p>}
  </>
})
