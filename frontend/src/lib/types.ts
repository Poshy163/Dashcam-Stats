/**
 * API response shapes, mirroring backend/app/api/schemas.py.
 *
 * A note that matters throughout: this dashcam writes no telemetry metadata, so GPS and
 * speed are recovered by OCR of a burned-in overlay. Every value derived from it carries a
 * confidence, and `hasFix` is a real distinction — the camera prints `E:00.0000 N:00.0000`
 * when it has no satellite lock, which is not a coordinate. Anything that renders a
 * position must check `hasFix` rather than testing for non-null numbers.
 */

/**
 * `settling` and `invalid` are the two ends of "not being processed, and that is fine".
 * A settling file is still being written and will be picked up on a later scan; an invalid
 * one is empty or has no video stream and never will be. `failed` sits between them: it
 * was tried, it did not work, and it will be tried again.
 */
export type RecordingState =
  | 'discovered'
  | 'settling'
  | 'metadata_extracted'
  | 'queued'
  | 'processing'
  | 'completed'
  | 'failed'
  | 'invalid'
  | 'ignored'
  | 'deleted'

export type StageState = 'pending' | 'running' | 'done' | 'failed' | 'skipped'
export type JobState = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
export type CameraRole = 'front' | 'rear' | 'cabin' | 'other'

export interface Camera {
  id: number
  key: string
  name: string
  role: CameraRole
}

export interface Recording {
  id: number
  filename: string
  relPath: string
  camera: Camera | null
  journeyId: number | null

  startedAt: string | null
  endedAt: string | null
  durationS: number | null
  /** True when the time came from the decoded overlay rather than the filename. */
  timeFromOsd: boolean

  sizeBytes: number
  container?: string | null
  videoCodec: string | null
  videoProfile?: string | null
  width: number | null
  height: number | null
  fps: number | null
  fpsContainer?: number | null
  bitrate?: number | null
  pixFmt?: string | null
  hasAudio: boolean
  audioCodec?: string | null
  audioSampleRate?: number | null
  audioChannels?: number | null

  state: RecordingState
  metadataState: StageState
  telemetryState: StageState
  detectionState: StageState
  plateState: StageState
  metadataRevision: string | null
  telemetryRevision: string | null
  detectionRevision: string | null
  plateRevision: string | null
  errorMessage: string | null

  hasGps: boolean
  gpsPointCount: number
  distanceM: number | null
  avgSpeedKmh: number | null
  maxSpeedKmh: number | null
  gpsGapCount: number
  gpsLongestGapS: number
  gpsRecoveredCount: number
  gpsNoFixCount: number
  gpsOcrGapCount: number
  gpsRejectedCount: number
  telemetryProblemCount: number

  vehicleCount: number
  plateCount: number
  thumbnailPath: string | null
  /** The row is kept after the file goes, so history survives retention cleanup. */
  fileMissing: boolean
  /** Hidden from normal library views by the damaged-footage policy. */
  ignored: boolean
  protected: boolean
  eventType: string | null
  eventNotes: string | null

  /** Problems in the source file itself — a wrapped PTS, frames that will not decode. */
  warnings: string[]
  /** True when the camera wrote a damaged file. Not an application error. */
  sourceDamaged: boolean
}

export interface RecordingNeighbour {
  id: number
  filename: string
  startedAt: string | null
}

export interface RecordingNeighbours {
  previous: RecordingNeighbour | null
  next: RecordingNeighbour | null
}

export interface TelemetryPoint {
  tOffsetS: number
  capturedAt: string | null
  lat: number | null
  lon: number | null
  /** False means the camera had no satellite lock; lat/lon are null and must not be plotted. */
  hasFix: boolean
  speedKmh: number | null
  /** Derived from consecutive fixes — a bearing, not a compass reading. */
  headingDeg: number | null
  ocrConfidence: number | null
  rawText: string | null
  quality: TelemetryQuality
}

export interface TelemetryQuality {
  source?: string
  ocrStatus?: string
  timeStatus?: string
  timeSource?: string
  overlayCapturedAt?: string | null
  expectedAt?: string | null
  timeDeltaS?: number | null
  gpsStatus?: string
  gpsSource?: string
  interpolated?: boolean
  candidateCount?: number
  problems?: string[]
}

export interface Journey {
  motionJson?: {
    revision: string
    status: 'moving' | 'unconfirmed' | 'unknown'
    rejectedSpeedSamples: number
    observedDistanceM: number | null
    gpsDistancePartial?: boolean | null
    observedMaxSpeedKmh: number | null
  } | null
  id: number
  title: string | null
  startedAt: string
  endedAt: string
  durationS: number
  distanceM: number | null
  avgSpeedKmh: number | null
  maxSpeedKmh: number | null
  hasGps: boolean
  recordingCount: number
  vehicleCount: number
  uniquePlateCount: number
  startLat: number | null
  startLon: number | null
  endLat: number | null
  endLon: number | null
  manual: boolean
}

/** One fix on a route: where it was, and which clip and moment it came from. */
export type RoutePoint = [lat: number, lon: number, recordingId: number, offsetS: number]

export interface JourneyDetail extends Journey {
  gpsDistancePartial?: boolean | null
  recordings: Recording[]
  /**
   * Drawable segments. Separate lines rather than one, because the breaks between them
   * are real — lost signal or a gap between clips — and joining across them draws a road
   * that was never taken.
   */
  route: RoutePoint[][]
}

export interface TrackedObject {
  id: number
  recordingId: number
  classLabel: string
  confidenceMax: number
  firstSeenOffsetS: number
  lastSeenOffsetS: number
  durationS: number
  frameCount: number
  lat: number | null
  lon: number | null
  cropPath: string | null
}

export interface Plate {
  id: number
  /** Normalised for matching and display. */
  displayText: string
  normalisedText: string
  /** Null when OCR output matched no known Australian format — shown as uncertain. */
  patternName: string | null
  region: string | null
  firstSeenAt: string | null
  lastSeenAt: string | null
  observationCount: number
  journeyCount: number
  bestConfidence: number
  flagged: boolean
  dismissed: boolean
  notes: string | null
  representativeCropPath: string | null
  representativeVehiclePath: string | null
}

export interface PlateObservation {
  id: number
  plateId: number
  recordingId: number
  recordingFilename: string
  journeyId: number | null
  cameraName: string | null
  tOffsetS: number
  capturedAt: string | null
  /** Unmodified OCR output, always kept beside the normalised value. */
  rawText: string
  normalisedText: string
  ocrConfidence: number
  detectionConfidence: number
  voteCount: number
  recognitionMethod?: string | null
  confirmation?: 'multi_frame' | 'single_frame' | null
  framesChecked?: number | null
  supportingFrameOffsetsS?: number[] | null
  lat: number | null
  lon: number | null
  plateCropPath: string | null
  vehicleCropPath: string | null
}

export interface Vehicle {
  id: number
  classLabel: string | null
  primaryPlate: Plate | null
  /** Null unless a classifier actually produced them — never inferred. */
  make: string | null
  model: string | null
  colour: string | null
  classifier: string | null
  firstSeenAt: string | null
  lastSeenAt: string | null
  observationCount: number
  representativeCropPath: string | null
  /** Where the sighting came from, so the crop leads back to the footage. */
  recordingId: number | null
  firstSeenOffsetS: number | null
  lat: number | null
  lon: number | null
}

export interface Job {
  id: number
  recordingId: number | null
  recordingFilename: string | null
  kind: string
  stages: string[] | null
  state: JobState
  progress: number
  stageCurrent: string | null
  speedRealtime: number | null
  decoder: string | null
  inferenceDevice: string | null
  stageDevices?: Record<string, string>
  resourceState: string | null
  attempts: number
  maxAttempts: number
  queuedAt: string
  startedAt: string | null
  finishedAt: string | null
  errorMessage: string | null
}

export interface QueueStats {
  queued: number
  running: number
  failed: number
  completedToday: number
  /** Waiting or running thumbnail jobs. Already counted in `queued`/`running`. */
  thumbnailsPending: number
  /** Which pass the run is working through. */
  phase: 'thumbnails' | 'analysis' | 'idle'
  paused: boolean
  backupPriorityActive: boolean
  throughputPerHour: number | null
  estimatedMinutesRemaining: number | null
}

/** What "reprocess all footage" did. A full run resets the queue; the targeted ones add to it. */
export interface ReprocessResult {
  queued: number
  matched?: number
  skipped?: number
  stageCounts?: Record<string, number>
  stages: string[]
  reset?: boolean
  recordings?: number
  thumbnailsQueued?: number
  analysisQueued?: number
  cleared?: Partial<Record<JobState, number>>
  aborted?: number
  paused?: boolean
}

export interface TelemetryQualityRecording {
  reviewState?: string | null
  revision?: string | null
  recordingId: number
  filename: string
  startedAt: string | null
  points: number
  fixes: number
  gaps: number
  longestGapS: number
  recovered: number
  realGpsLoss: number
  ocrUnreadable: number
  rejected: number
  problems: number
  status: 'healthy' | 'degraded' | 'no_fix' | 'pending'
  reasons: string[]
}

export interface TelemetryGpsCoverage {
  recordings: number
  totalPoints: number
  acceptedPoints: number
  noFixPoints: number
  ocrUnreadablePoints: number
  rejectedPoints: number
  fullCoverageRecordings: number
  gapRecordings: number
  warningRecordings: number
  warningOnlyRecordings: number
  problemSamples: number
}

export interface TelemetryQuality {
  recordings: number
  healthy: number
  degraded: number
  noFix: number
  pending: number
  totalGaps: number
  pairedRecoveries: number
  outdatedRecordings: number
  reviewedLegacyRecordings?: number
  repairNeededRecordings?: number
  emptyRecordings: number
  gpsCoverage: TelemetryGpsCoverage
  issueTotal: number
  issueLimit: number
  issuePage: number
  issuePages: number
  issues: TelemetryQualityRecording[]
}

export interface HardwareInfo {
  gpu: {
    name: string | null
    vendor: string | null
    driver: string | null
    renderNodes: string[]
  }
  decode: {
    vaapiAvailable: boolean
    vaapiCodecs: string[]
    hardwareDecode: boolean
  }
  inference: {
    openvinoAvailable: boolean
    openvinoDevices: string[]
    preferredDevice: string
    backendName?: string
    backend?: {
      available: boolean
      engine: string | null
      using: string | null
      device: string | null
      accelerated: boolean
    }
  }
  /** The effective processing choice; the fields above describe detected capabilities. */
  policy?: {
    decode: string
    decodeReason: string | null
    gpuInferenceDisabled: string | null
  }
  cpu: { model: string | null; cores: number }
  ffmpeg: { version: string | null }
  /** Human-readable diagnostics, e.g. "/dev/dri mapped but not accessible to uid 1000". */
  notes: string[]
}

/**
 * Whether an optional analysis feature can actually run, and whether it has.
 *
 * Exists so the UI can tell two very different zeroes apart. "0 vehicles seen" across 674
 * recordings reads as a finding — the roads were empty — when the truth was that the
 * detection models could not be downloaded and the stage never ran. A count only means
 * something once you know the thing producing it was working.
 */
export interface FeatureStatus {
  key: string
  label: string
  enabled: boolean
  ready: boolean
  blockedReason: string | null
  results: number
}

export interface Status {
  totals: {
    recordings: number
    journeys: number
    telemetryPoints: number
    trackedObjects: number
    plates: number
    footageBytes: number
    footageFiles: number
    durationS: number
  }
  features?: FeatureStatus[]
  processing: {
    completed: number
    pending: number
    processing: number
    failed: number
    /** Empty, or carrying no video stream. Never retried; see RecordingState. */
    invalid: number
    /** Still being written, so not yet work that is waiting. */
    settling: number
    recordingsToday: number
    throughputPerHour: number | null
  }
  storage: {
    volumeFreeBytes: number | null
    volumeTotalBytes: number | null
    reserveBytes: number
    limitBytes: number
    usedBytes: number
    deletionEnabled: boolean
    cleanupEnabled: boolean
    idleDeleteEnabled: boolean
    parkedDeleteEnabled: boolean
    footageWritable: boolean | null
  }
  latestJourney: Journey | null
  hardware: HardwareInfo
  version: string
  /** The camera's timezone, used to render every timestamp in the UI. */
  timezone?: string
}

export interface LogEntry {
  id: number
  ts: string
  level: string
  logger: string
  message: string
  context: Record<string, unknown> | null
  recordingId: number | null
  jobId: number | null
}

/**
 * One filtered line of the head unit's OWN system log (the built-in recorder, the
 * platform, the kernel) -- distinct from `LogEntry`, which is this server's log, and
 * from the OBD app's structured event stream.
 */
export interface UnitLogEntry {
  id: number
  occurredAt: string
  receivedAt: string
  pid: number
  tid: number
  level: string
  tag: string
  message: string
}

export interface UnitLogTag {
  tag: string
  count: number
}

export type CarPlayLocationProvider = 'Gps' | 'Fused' | 'Network' | 'Passive'

type CarPlayLocationMeasurements = Partial<Record<
  `loc${CarPlayLocationProvider}${'FixElapsedMs' | 'AgeMs' | 'HaccM' | 'Satellites'}`,
  number | null
>>
type CarPlayLocationFlags = Partial<Record<
  `loc${CarPlayLocationProvider}${'Present' | 'Enabled' | 'ZlinkListener'}`,
  number | null
>>

/** Location-service observations from the head unit; no coordinates are collected. */
export interface CarPlayGpsContext extends CarPlayLocationMeasurements, CarPlayLocationFlags {
  gpsCaptureStatus?: string | null
  gpsCaptureMs?: number | null
  gpsCaptureStartMs?: number | null
  gpsPollGapMs?: number | null
  gpsDumpRc?: number | null
  /** Requested next observation interval, not GPS receiver update rate. */
  gpsNextIntervalMs?: number | null
  gpsBurstReason?: string | null
  gpsBurstStartMs?: number | null
  gpsBurstElapsedMs?: number | null
  gpsBurstEnd?: string | null
  gpsFixAdvanced?: number | null
  /** Age of the last fix observed by this worker, even when the current read failed. */
  gpsLastKnownFixAgeMs?: number | null
  /** Process presence only; neither field proves a CarPlay connection or GPS forwarding. */
  gpsZlinkProcessPresent?: number | null
  gpsNativeProcessPresent?: number | null
  locationEnabled?: number | null
  gpsStarted?: number | null
  gnssReports?: number | null
  /** Cumulative GNSS statistics, not the current trip's acquisition time. */
  gnssTtffReports?: number | null
  gnssTtffMeanS?: number | null
  gnssTtffSdS?: number | null
  locationMode?: number | null
  gpsUptimeMs?: number | null
}

/** One reading of the CarPlay video surface, sampled on the unit. */
export interface CarPlayDiagnosticContext extends CarPlayGpsContext {
  diagnosticSchema?: number | null
  /** Expensive tracing is explicitly leased; active means eligible, not tracing this instant. */
  codecTraceRequested?: 0 | 1 | null
  codecTraceActive?: 0 | 1 | null
  codecTraceUntilEpochS?: number | null
  codecTraceRemainingS?: number | null
  /** The capture deadline fired; this does not diagnose decoder overload. */
  codecWatchdogFired?: 0 | 1 | null
  memAvailableKib?: number | null
  cpuPressureAvg10?: number | null
  ioPressureAvg10?: number | null
  memoryPressureAvg10?: number | null
  cpuMinKhz?: number | null
  cpuMaxKhz?: number | null
  zlinkRssKib?: number | null
  zlinkThreads?: number | null
  zlinkTcpSockets?: number | null
  zlinkRxQueueBytes?: number | null
  zlinkTxQueueBytes?: number | null
  /** Shared codec service, not exclusively CarPlay. */
  decoderServiceCpuPct?: number | null
  /** Local buffer-ready to presentation delay, not end-to-end latency. */
  readyToPresentSamples?: number | null
  readyToPresentP95Ms?: number | null
  readyToPresentMaxMs?: number | null
  /** Device-local report time without year/zone; may predate collection. */
  codecReportedLocal?: string | null
  codecLatencyAvgUs?: number | null
  codecLatencyMaxUs?: number | null
  codecLatencyMinUs?: number | null
  codecLatencyN?: number | null
  codecLifetimeMs?: number | null
  codecWidth?: number | null
  codecHeight?: number | null
  codecProfile?: number | null
  codecLevel?: number | null
  codecFlushCount?: number | null
  codecResolutionChangeCount?: number | null
  codecSetSurfaceCount?: number | null
  codecUsedMaxInputSize?: number | null
  codecLowLatencyOn?: number | null
  codecLowLatencyOff?: number | null
  gfxSinceNs?: number | null
  gfxFrames?: number | null
  gfxJanky?: number | null
  gfxP95Ms?: number | null
  gfxHighInputLatency?: number | null
  gfxSlowUiThread?: number | null
  deviceTcpRetransSegs?: number | null
  deviceUdpRcvbufErrors?: number | null
  deviceUdpSndbufErrors?: number | null
  zlinkTcpInfoSockets?: number | null
  zlinkTcpRttMaxMs?: number | null
  zlinkTcpRtoMaxMs?: number | null
  zlinkTcpRetransPending?: number | null
  zlinkTcpRetransTotal?: number | null
  zlinkQueuedLayers?: number | null
  zlinkQueuedFramesMax?: number | null
  zlinkMainRuntimeNs?: number | null
  zlinkMainWaitNs?: number | null
  zlinkStartTicks?: number | null
  contextAgeMs?: number | null
  framePollGapMs?: number | null
  ringOverlap?: number | null
  ringGapMs?: number | null
  surfaceUnchangedMs?: number | null
  wifiCountryCode?: string | null
  peerTcpSockets?: number | null
  peerRxQueueBytes?: number | null
  peerTxQueueBytes?: number | null
  peerTcpRttMaxMs?: number | null
  peerRecentRttMaxMs?: number | null
  peerReceiveAgeMinMs?: number | null
  peerBytesReceivedTotal?: number | null
  apStationCount?: number | null
  apSignalMinDbm?: number | null
  apRxBitrateMinMbps?: number | null
  apTxRetriesTotal?: number | null
  apTxFailedTotal?: number | null
  linkPollGapMs?: number | null
  linkProbeMs?: number | null
  linkContextAgeMs?: number | null
  wirePeerRxQueueBytes?: number | null
  wirePeerTcpRttMaxMs?: number | null
}

export interface CarPlayTimingSample extends CarPlayDiagnosticContext {
  occurredAt: string
  sessionId?: string | null
  zlinkProcessPresent?: boolean | null
  hotspotNeighbourCount?: number | null
  hotspotNeighbourStates?: Record<string, number> | null
  surfaceKind?: 'package_window' | 'unattributed_surfaceview' | null
  accOn: boolean
  phoneAttached: boolean
  load: number | null
  socC: number | null
  zlinkCpuPct: number | null
  hotspotRxKbit: number | null
  /** Reported netdev drop/error counter delta; zero does not rule out Wi-Fi retries or latency. */
  apDrops: number | null
  /** The OBD logger's CPU. It polls over BLE, which shares this unit's one radio. */
  obdCpuPct: number | null
  bluetoothOn: boolean | null
  staMhz: number | null
  staRssi: number | null
  apMhz: number | null
  layer: string
  fps: number
  medianMs: number | null
  p95Ms: number | null
  maxMs: number | null
  latePct: number | null
  frames: number
  periodMs: number | null
  hitches?: number | null
  newFrames?: number | null
  spanS?: number | null
  lateThresholdMs?: number | null
}

/** A minute of samples: rates averaged, everything else at its worst. */
export interface CarPlayTimingMinute {
  bucketStart: string
  sessionId?: string | null
  /**
   * Which surface this row is for. There is always more than one, and they are not
   * pooled: measured live, two surfaces in the same minute ran 35 ms and 53 ms
   * cadences, and the mean of the two was a rate neither ever achieved.
   */
  layer: string
  /** Position in SurfaceFlinger's list; `#N` is reassigned between sessions. */
  layerIndex: number
  samples: number
  fps: number | null
  latePct: number | null
  p95Ms: number | null
  maxMs: number | null
  socC: number | null
  load: number | null
  zlinkCpuPct: number | null
  hotspotRxKbit: number | null
  apDrops: number | null
  obdCpuPct: number | null
  staMhz: number | null
  apMhz: number | null
}

export interface CarPlayTimingEvent extends CarPlayDiagnosticContext {
  occurredAt: string
  accOn?: boolean | null
  sessionId: string | null
  kind: string
  hotspotNeighbourCount: number | null
  hotspotNeighbourStates: Record<string, number> | null
  surfaceKind?: 'package_window' | 'unattributed_surfaceview' | null
  zlinkProcessPresent: boolean | null
  staMhz: number | null
  apMhz: number | null
  layer: string | null
  layerIndex: number | null
}

export interface CarPlayTimingSession {
  sessionId: string
  startedAt: string
  endedAt: string
  sampleCount: number
  eventCount: number
  surfaceNoNewFrames: number
  surfaceUnavailable: number
}

export interface CarPlayTimingOut {
  hours: number
  total: number
  samples: CarPlayTimingSample[]
  minutes: CarPlayTimingMinute[]
  events?: CarPlayTimingEvent[]
  sessions?: CarPlayTimingSession[]
}

export type DashcamTemperatureQuality = 'valid' | 'unavailable' | 'invalid'

/** Advisory capture health, separate from the time a saved reading reached the server. */
export interface DashcamTemperatureCapture {
  schemaVersion: 1
  source: 'companion_temperature_v1'
  sensor: 'soc-thmzone'
  state: 'starting' | 'running' | 'sensor_unavailable' | 'storage_unavailable' | 'clock_unavailable'
  lastCapturedAtUtc: string | null
  lastCapturedElapsedMs: number | null
  intervalMs: 30000
  retainedReadings: number
  error: 'sensor_unavailable' | 'journal_unavailable' | 'mirror_unavailable' | 'clock_unavailable' | null
}

export interface DashcamTemperatureObservation {
  occurredAt: string
  socC: number | null
  sessionId: string | null
  quality: DashcamTemperatureQuality
  source?: 'companion_temperature_v1' | 'carplay_timing'
}

export interface DashcamTemperaturePoint extends DashcamTemperatureObservation {
  segmentId: string
  samples: number
  kind: 'min' | 'max' | 'last'
}

/** Retained camera observations; reading this history never probes or wakes the camera. */
export interface DashcamTemperatureHistory {
  source: 'retained_carplay_timing' | 'retained_device_temperature'
  sensor: 'soc-thmzone'
  hours: number
  rangeStart: string
  rangeEnd: string
  bucketS: number
  gapThresholdS: number
  latest: DashcamTemperatureObservation | null
  minimumC: number | null
  maximumC: number | null
  uniqueObservationCount: number
  sourceRowCount: number
  inputTruncated: boolean
  outputTruncated: boolean
  truncated: boolean
  points: DashcamTemperaturePoint[]
  companionObservationCount?: number
  legacyObservationCount?: number
  collector?: (DashcamTemperatureCapture & { checkedAtUtc?: string | null }) | null
}

export type SettingType = 'bool' | 'int' | 'float' | 'string' | 'select' | 'path' | 'bytes'

export interface SettingDef {
  key: string
  label: string
  type: SettingType
  value: unknown
  default: unknown
  description: string
  minimum: number | null
  maximum: number | null
  choices: { value: string; label: string }[]
  unit: string | null
  dangerous: boolean
  /** Key of a boolean setting that gates this one; used to grey out dependents. */
  requires: string | null
  // snake_case on purpose. Unlike every other response, settings are fetched with
  // raw keys so the dotted setting identifiers survive the round trip, which means these
  // two arrive exactly as the backend spells them. Declaring them camelCase made both
  // permanently `undefined`, and `!setting.isDefault` therefore always true — so a "reset
  // to default" link appeared beside all forty controls on a fresh install, next to
  // settings nobody had touched.
  read_only: boolean
  is_default: boolean
}

export interface DisplaySettings {
  timezone: string
  tileUrl: string
  attribution: string
  maxZoom: number
}

export interface SettingCategory {
  key: string
  label: string
  description: string
  settings: SettingDef[]
}

/**
 * Whether this deployment asks for a password, and whether this browser has given it.
 *
 * `required` and `authenticated` are all a signed-out visitor is told. The rest describes
 * the configured account and arrives only once the caller is entitled to know it — either
 * signed in, or sign-in is off and the deployment is open to them anyway.
 */
export interface AuthState {
  required: boolean
  authenticated: boolean
  username: string | null
  configured: boolean
  /** Sign-in is switched on with no account behind it, so the app is serving unguarded. */
  misconfigured: boolean
  /** Whether this browser is on the local network, and so may claim the first account. */
  canClaimAccount: boolean
  rememberDays: number | null
}

export interface AuthSession {
  id: number
  createdAt: string
  expiresAt: string
  lastUsedAt: string
  remembered: boolean
  userAgent: string | null
  createdIp: string | null
  /** The browser making the request. Shown as "This browser" and never offered a revoke. */
  current: boolean
}

export interface RetentionCandidate {
  recordingId: number
  filename: string
  startedAt: string | null
  sizeBytes: number
  reason: string
}

export interface RetentionPass {
  rule: 'size' | 'idle' | 'parked'
  enabled: boolean
  candidateCount: number
  candidateBytes: number
  deletedCount: number
  deletedBytes: number
  skippedCount: number
  failedCount: number
  dryRun: boolean
  blocked: boolean
  blockedReason: string | null
}

export interface RetentionPlan {
  previewId?: string | null
  passes?: RetentionPass[]
  bytesBefore: number
  bytesLimit: number
  bytesToFree: number
  candidates: RetentionCandidate[]
  wouldDeleteCount: number
  wouldFreeBytes: number
  blocked: boolean
  blockedReason: string | null
  /** False in the recommended read-only deployment: the plan is a report, not an action. */
  deletionEnabled: boolean
  /**
   * Why candidates were passed over, by reason.
   *
   * Only exhaustive when the sweep ran out of recordings before it reached its target --
   * it stops as soon as enough has been found, so anything older than the last candidate
   * was never examined. The panel shows these only in the case where that is not true,
   * which is also the only case anyone asks the question.
   */
  skipped: Record<string, number>
  safety: SafetyReport
}

export interface SafetyCheck {
  name: string
  passed: boolean
  reason: string | null
}

export interface SafetyReport {
  ok: boolean
  checks: SafetyCheck[]
  blockedReason: string | null
}

export interface Paginated<T> {
  items: T[]
  total: number
  page: number
  pageSize: number
  pages: number
}

export interface SearchResults {
  plates: Plate[]
  recordings: Recording[]
  journeys: Journey[]
}

/**
 * A heat map of where the vehicle has actually been.
 *
 * `points` are `[lat, lon, weight]` triples on a grid the server rounded to `precision`
 * decimal places. Aggregation happens in SQL because one second of footage is one fix, so
 * a year of driving is millions of coordinates; grouping into cells bounds the payload by
 * the area covered rather than the time spent covering it.
 */
export interface Heatmap {
  sourceRevision: string | null
  points: [number, number, number][]
  /** Grid resolution in decimal places: 2 is about 1.1 km, 3 about 110 m, 4 about 11 m. */
  precision: number
  cells: number
  /** Weight of the busiest cell; the colour ramp normalises against this. */
  maxWeight: number
  /** Total fixes represented, which at the 1 Hz sample rate is also seconds of driving. */
  totalPoints: number
  averageSpeedKmh: number | null
  /** True when the cell cap was reached, so only the densest cells are shown. */
  truncated: boolean
}

export interface HeatmapFilters {
  /** Index signature so this satisfies the api client's `Query` shape. */
  [key: string]: string | number | boolean | null | undefined
  precision?: number
  start?: string
  end?: string
  journeyId?: number
  camera?: string
  minSpeedKmh?: number
}

/**
 * Every drive as drawable lines, to trace the roads under the heat map.
 *
 * A drive is several lines, not one. The camera loses its lock in tunnels, rejected
 * readings leave holes, and a journey stitches together clips minutes apart — joining
 * across any of those would draw a road that does not exist.
 */
export interface Routes {
  sourceRevision: string | null
  /** Polylines, each a list of [lat, lon] pairs. */
  lines: [number, number][][]
  journeys: number
  segments: number
  points: number
  /** Simplification tolerance actually applied, in metres. */
  simplifyM: number
  /** True when the point cap was reached, so the network shown is incomplete. */
  truncated: boolean
}

export interface RouteFilters {
  [key: string]: string | number | boolean | null | undefined
  start?: string
  end?: string
  journeyId?: number
  simplifyM?: number
}

/**
 * What the overlay reader extracted from one frame.
 *
 * `decodedText` and `parsed` are separate on purpose: text that decoded wrongly looks
 * nothing like text that decoded fine and then failed validation, and telling those two
 * apart is most of diagnosing a telemetry problem.
 */
export interface OsdDebug {
  recordingId: number
  filename: string
  offsetS: number
  region: { x: number; y: number; width: number; height: number }
  templatesLoaded: boolean
  decodedText: string
  confidence: number
  glyphs: number
  rereadAvailable: boolean
  rereadError: string | null
  parsed: {
    capturedAt: string | null
    lat: number | null
    lon: number | null
    hasFix: boolean
    speedKmh: number | null
    problems: string[]
    timeStatus: string
    gpsStatus: string
  }
  timeline: {
    frameNumber: number | null
    videoPtsS: number
    relativeTimeS: number
    expectedAt: string | null
  }
  storedSample: (TelemetryPoint & { dtS: number }) | null
  imageUrl: string
}
