/**
 * Typed API client.
 *
 * The backend serialises snake_case; the UI works in camelCase. Rather than maintaining
 * two parallel sets of field names, responses are converted once here on the way in and
 * requests converted on the way out. `types.ts` therefore describes the camelCase shape
 * the components actually see.
 */
import type {
  AuthSession,
  AuthState,
  CarPlayTimingOut,
  DashcamTemperatureCapture,
  DashcamTemperatureHistory,
  DisplaySettings,
  Heatmap,
  HeatmapFilters,
  Job,
  Journey,
  JourneyDetail,
  LogEntry,
  OsdDebug,
  Paginated,
  Plate,
  PlateObservation,
  QueueStats,
  Recording,
  RecordingNeighbours,
  ReprocessResult,
  RetentionPlan,
  RouteFilters,
  Routes,
  SafetyReport,
  SearchResults,
  SettingCategory,
  Status,
  TelemetryPoint,
  TelemetryQuality,
  TrackedObject,
  UnitLogEntry,
  UnitLogTag,
  Vehicle,
} from './types'
import { apiErrorMessage, apiHeaders } from './apiTransport'

export interface MovementClassTotals {
  movingObserved: number
  sampledStationary: number
  accOffCandidate: number
  unknown: number
}

export interface MovementManifestStatus {
  reportOnly: boolean
  transferFiltering: boolean
  state: 'unavailable' | 'ready' | 'stale' | 'invalid' | 'error'
  checkedAt?: string | null
  receivedAt?: string | null
  generatedAt?: string | null
  reportStatus?: string | null
  truncated?: boolean
  producerVersion?: string | null
  requiresLiveVerification?: boolean
  manifest?: { clipCount: number; totalBytes: number; classCounts: MovementClassTotals; classBytes: MovementClassTotals; reasonCounts: Record<string, number> } | null
  inventory?: { clipCount: number; totalBytes: number; matchedClips: number; matchedBytes: number; unmatchedClips: number; identityMismatches: number; classCounts: MovementClassTotals; classBytes: MovementClassTotals } | null
  cardIdentityVerified: boolean
  error?: string | null
  policyAnalysis?: {
    checkedAt: string
    generatedAt: string | null
    status: string
    stale: boolean
    clipCount: number
    statusCounts: Record<string, number>
    reasonCounts: Record<string, number>
  } | null
  intentionalExclusions?: {
    policyVersion: string
    status: string
    policyEnabled: boolean
    evaluatedAt: string | null
    stale: boolean
    currentCount: number
    currentBytes: number
    locallyIndexedCount: number
    historicalCount: number
    historicalBytes: number
    filesDeleted: false
    countsAsBackedUp: false
  }
}

export interface MaintenanceWakeStatus {
  active: boolean
  verified: boolean
  state: 'inactive' | 'active' | 'restoring' | 'expired' | 'failed'
  remainingS: number | null
  expiresAt?: string | null
  evidenceValidForS: number | null
  reason?: string | null
  countdownCancelled: boolean
  requiresIgnitionCycle: boolean
}

export interface CarPlayTraceStatus {
  requested: boolean
  expiresAt: string | null
  remainingS: number
  passiveEnabled: boolean
  unitOnline: boolean | null
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail?: unknown,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

const snakeToCamel = (s: string) => s.replace(/_([a-z0-9])/g, (_, c: string) => c.toUpperCase())
const camelToSnake = (s: string) => s.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`)

function convertKeys<T>(value: unknown, transform: (key: string) => string): T {
  if (Array.isArray(value)) {
    return value.map((v) => convertKeys(v, transform)) as T
  }
  if (value !== null && typeof value === 'object') {
    // Date instances and the like would be flattened into plain objects by the generic
    // branch below, so only plain objects are walked.
    if (Object.getPrototypeOf(value) !== Object.prototype) return value as T
    const out: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(value)) {
      out[transform(k)] = convertKeys(v, transform)
    }
    return out as T
  }
  return value as T
}

type Query = Record<string, string | number | boolean | null | undefined>

function buildQuery(params?: Query): string {
  if (!params) return ''
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(camelToSnake(key), String(value))
  }
  const qs = search.toString()
  return qs ? `?${qs}` : ''
}

/**
 * Called whenever the API answers 401, so the app can put the login page back up.
 *
 * A hook here rather than in the query client because not every call is a query — a
 * mutation firing after a thirty-day session finally expired has to reach it too, and this
 * is the one place every request already passes through.
 */
let onUnauthorized: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler
}

async function request<T>(
  path: string,
  options: RequestInit & { query?: Query; responseKeys?: 'raw' | 'map-layer' } = {},
): Promise<T> {
  const { query, responseKeys, ...init } = options
  const response = await fetch(`/api${path}${buildQuery(query)}`, {
    ...init,
    headers: apiHeaders(init.headers),
    // Explicit rather than relying on the default. The session cookie is what
    // authenticates every one of these, and a silent change of default here would log
    // everyone out with no obvious cause.
    credentials: 'same-origin',
  })

  if (response.status === 401) onUnauthorized?.()

  if (!response.ok) {
    let detail: unknown
    let message = `${response.status} ${response.statusText}`
    try {
      detail = await response.json()
      message = apiErrorMessage(detail, message)
    } catch {
      /* a non-JSON error body is still an error; keep the status line */
    }
    throw new ApiError(message, response.status, detail)
  }

  if (response.status === 204) return undefined as T
  const json = await response.json()
  if (responseKeys === 'raw') return json as T
  if (responseKeys === 'map-layer') {
    // Map coordinates are nested numeric tuples. Only the envelope has keys to convert.
    const layer = Object.fromEntries(Object.entries(json).map(([key, value]) => [snakeToCamel(key), value]))
    layer.sourceRevision = response.headers.get('X-Map-Revision')
    return layer as T
  }
  return convertKeys<T>(json, snakeToCamel)
}

function post<T>(path: string, body?: unknown, opts: { responseKeys?: 'raw' } = {}): Promise<T> {
  return request<T>(path, {
    method: 'POST',
    body: body === undefined ? undefined : JSON.stringify(convertKeys(body, camelToSnake)),
    ...opts,
  })
}

/** What POST /api/scan reports back, so the Settings page can summarise the run. */
export interface ScanResult {
  scanId: number | null
  seen: number
  new: number
  changed: number
  unsettled: number
  missing: number
  queued: number
  errors: number
  damagedHidden: number
  damagedDeleted: number
  damagedDeleteBlocked: number
  damagedRestored: number
  errorMessage: string | null
}

/** Live progress of a pull from the head unit. */
export interface IngestStatus {
  state:
    | 'disabled'
    | 'idle'
    | 'running'
    | 'ok'
    | 'partial'
    | 'error'
    | 'offline'
    | 'unauthorized'
    | 'cancelled'
  /**
   * Where a running transfer currently is. Separate from `state`, which says how a run
   * ended.
   */
  phase: 'idle' | 'connecting' | 'scanning' | 'analysing' | 'preparing' | 'transferring' | 'verifying'
  /** A stop is acknowledged; the run retains ownership until shutdown and cleanup settle. */
  cancellationRequested?: boolean
  unitOnline: boolean
  filesTotal: number
  filesDone: number
  bytesTotal: number
  bytesDone: number
  /** Average across the whole run, including the seconds before any bytes moved. */
  throughputMbs: number
  /** Rate over the last few seconds — the one to show while somebody is watching. */
  speedMbsRecent: number
  /** Null unless bytes are actually moving; an estimate is not offered otherwise. */
  etaSeconds: number | null
  currentFile: string | null
  backlogFiles: number
  backlogBytes: number
  /** False until this process has actually listed the card; zero is not evidence yet. */
  backlogKnown: boolean
  /** Recordings left alone because the camera is still writing them. */
  activeSkipped: number
  /** Temporary analysis wait; these files are still pending on the card. */
  policyDeferredFiles?: number
  policyDeferredBytes?: number
  policyDeferredUntilUtc?: string | null
  analysisWaitUntilUtc?: string | null
  analysisWaitReason?: 'awaiting_parked_clip' | 'pending_analysis' | null
  /** The unit's WiFi frequency in MHz as last read by the band gate; null when unknown. */
  wifiFrequencyMhz: number | null
  /** True while a transfer is being held waiting for a 5 GHz link. */
  wifiBandHold: boolean
  /** Why it is being held, including whether 5 GHz is in range. Null unless held. */
  wifiBandHoldReason: string | null
  /** Free space on the footage volume as measured at the start of the last run; null if never measured. */
  destinationFreeBytes?: number | null
  /** True when the last run left recordings on the card because the footage volume is below its reserve. */
  spaceHold?: boolean
  /** Why, in a sentence that names the reserve and how much was held back. Null unless held. */
  spaceHoldReason?: string | null
  /** The unit's running time in seconds as last read by the arrival gate; null if unknown. */
  unitUptimeS: number | null
  /** True while the first pull is being held until the unit has been running long enough. */
  arrivalHold: boolean
  /** Why the pull is being held for arrival. Null unless held. */
  arrivalHoldReason: string | null
  /** True while the pull is being held because the ignition is on and CarPlay would be cut. */
  ignitionHold: boolean
  /** Why it is being held for the ignition. Null unless held. */
  ignitionHoldReason: string | null
  /** Footage copying is held until required radio shutdown can be verified; idle retries retain the reason. */
  radioQuietingHold?: boolean
  radioQuietingHoldReason?: string | null
  /** Current configured policy; the active ignition-off timer may have latched a different duration. */
  sleepWindowSeconds: number | null
  /** Server-estimated remaining time for this ignition-off cycle, not the current policy value. */
  sleepCountdownRemainingS: number | null
  /** A recent server response may still contain an old head-unit observation. */
  unitObservedAt?: string | null
  unitObservationFresh?: boolean
  unitObservationAgeS?: number | null
  unitObservationTtlS?: number
  sleepCountdownSource?: 'estimated' | 'unknown' | 'not_running'
  /** Where ignition-off timing was observed; neither source reads the native timer. */
  sleepCountdownEvidenceSource?: 'unit' | 'server' | null
  /** Remaining evidence validity when this response was produced, independent of the estimated sleep time. */
  sleepCountdownValidForS?: number | null
  sleepCountdownReason?: string | null
  ignitionState: 'on' | 'off' | 'unknown'
  ignitionOffAt: string | null
  sleepWindowPrediction: {
    willPass: boolean
    headroomS: number
    copyRemainingS?: number
    reserveS?: number
    estimatedDurationS: number
    summary: string
  } | null
  /** The recording watcher's last verdict in one line; null until it has collected once. */
  recorderHealth: string | null
  /** Whether that verdict was clean. Null when no verdict yet. */
  recorderHealthOk: boolean | null
  /** When the verdict was collected. Null when no verdict yet. */
  recorderHealthAt: string | null
  startedAt: string | null
  lastSuccessTs: string | null
  lastError: string | null
  lastStopReason?: IngestRunAccounting['stopReason']
  lastRadioRecoveryPending?: boolean
  radioInventory?: ReceiverInventory
  startupWatcher?: StartupWatcher
  obdInventoryClear?: boolean | null
}

export interface ReceiverInventory {
  state: 'unknown' | 'unavailable' | 'partial' | 'available'
  observedAt: string | null
  stale: boolean
  values: Partial<{
    android: string
    sdk: number
    kernel: string
    patch: string
    vendorPatch: string
    build: string
    chip: string
    driver: string
    firmware: string
    country: string
    apCountry: string
    bluetooth: 'ON' | 'OFF'
    hci: string
    revision: number
    manufacturer: number
    lmp: string
    subversion: number
    btCrashes: number
    halCrashes: number
    apCrashes: number
    supplicantCrashes: number
    wificondCrashes: number
  }>
}

export interface StartupWatcher {
  state: 'verified' | 'stale' | 'mismatch' | 'unverified' | 'disabled' | 'unavailable' | 'pending' | 'blocked' | 'degraded'
  versionCode: number | null
  watcherVersionCode: number | null
  ageSeconds: number | null
  checkedAt: string | null
}

export interface IngestRadioDeviceState {
  /** Exact state observed before the transition; transport means the hotspot carries ADB. */
  baseline: 'on' | 'off' | 'transport' | 'unknown'
  disableAttempted: boolean
  disableVerified: boolean
  restoreAttempted: boolean
  restoreVerified: boolean
}

export interface IngestRadioTransitionStatus {
  /** Durable state-machine phase. Kept open so an older UI can render a newer phase. */
  phase: string
  active: boolean
  recoveryRequired: boolean
  createdAt: string
  updatedAt: string
  completedAt: string | null
  bluetooth: IngestRadioDeviceState
  hotspot: IngestRadioDeviceState
  obdLogger: {
    quiesceCapable: boolean
    quiesceAttempted: boolean
    quiesceVerified: boolean
    resumeAttempted: boolean
    resumeVerified: boolean
  }
  /**
   * Which side actually proved the radios came back: `server` over ADB, `unit` from the
   * dashcam's own pre-sleep watchdog, or null when nothing has proved it yet. The last of
   * those is not a failure -- it is the ordinary state of a window still in progress.
   */
  restoreEvidenceSource: 'server' | 'unit' | null
  unitReportedAt: string | null
  /** Set when the dashcam's report said it was about to sleep, rather than merely ending. */
  unitSleepReportedAt: string | null
}

/** Durable safety evidence for the current, or most recent, radio transition. */
export interface IngestRadioStatus {
  quietingEnabled: boolean
  transition: IngestRadioTransitionStatus | null
}

export interface IngestRunAccounting {
  firstInventoryAt: string | null
  lastInventoryAt: string | null
  footageFoundFiles: number | null
  footageFoundBytes: number | null
  footageSavedFiles: number
  footageSavedBytes: number
  footageRemainingFiles: number | null
  footageRemainingBytes: number | null
  activeSkipped?: number | null
  obdInventoryClear?: boolean | null
  obdCopied: number | null
  obdCopiedBytes: number | null
  obdDuplicates: number | null
  obdFailed: number | null
  stopReason: 'sleep_deadline' | 'ignition_on' | 'unit_reboot' | 'radio_safety' | 'radio_recovery' | 'cancelled' | 'failure' | null
  radioRecoveryPending: boolean
  receiveSeconds: number | null
  wifiObservedAt: string | null
  wifiFrequencyMhz: number | null
  wifiSignalDbm: number | null
  wifiLinkMbps: number | null
  temperatureObservedAt: string | null
  socTemperatureC: number | null
}

export interface IngestRun {
  id: number
  startedAt: string | null
  finishedAt: string | null
  trigger: string
  state: string
  filesTransferred: number
  bytesTransferred: number
  /** Legacy reported rate, with a time interval that varies by outcome. */
  throughputMbsAvg: number
  endToEndMbs: number | null
  footageReceiveMbs: number | null
  accounting?: IngestRunAccounting | null
  error: string | null
}

export interface OBDTrialChange {
  revision: number
  enabled: boolean
  fallbackReason: string | null
  source: 'legacy_migration' | 'operator' | 'health' | 'unknown'
  changedAtUtc: string | null
}

export interface OBDTrialSettings extends OBDTrialChange {
  schemaVersion: number
  storageState: 'ready' | 'unavailable'
  error: string | null
  legacyKeyPresent: boolean
  recentChanges: OBDTrialChange[]
}

export interface OBDRestartObservation {
  transition: string
  observedAtUtc: string | null
  bootCount: number | null
  bootCountDelta: number | null
  bootReason: string
  bootReasonSource: string
  causeConfidence: 'reported' | 'unknown'
  previousProcessExit: string | null
  previousProcessExitAtUtc?: string | null
  appVersionCode?: number
  buildGitSha?: string
}

export interface OBDRestartEvidence extends OBDRestartObservation {
  schemaVersion: number
  storageState: 'pending' | 'ready' | 'invalid' | 'read_failed' | 'write_failed' | 'probe_unavailable'
  history: OBDRestartObservation[]
}

export interface OBDLoggerStatus {
  schemaVersion?: number
  loggerVersion?: string
  appVersionName?: string
  appVersionCode?: number
  pollPlanVersion?: number
  trialSettings?: OBDTrialSettings | null
  restartEvidence?: OBDRestartEvidence | null
  temperatureCapture?: DashcamTemperatureCapture | null
  buildGitSha?: string
  capabilities?: string[]
  state?: string
  ownershipEnabled?: boolean
  adapterState?: string
  adapterReachable?: boolean
  adapterConnected?: boolean
  ecuConnected?: boolean
  engineRunning?: boolean
  vehicleState?: string
  batteryVoltage?: number | null
  batteryVoltageSource?: 'dashcam_elm_atrv' | string | null
  batteryVoltageSampleAtUtc?: string | null
  batteryVoltageFresh?: boolean
  batteryVoltageRawResponse?: string | null
  batteryVoltageQuality?: 'valid' | 'stale' | 'invalid' | 'failed' | 'unavailable' | string
  bleOwner?:
    | 'unowned'
    | 'dashcam_voltage_only'
    | 'dashcam_full_obd'
    | 'external_obd_client_voltage_only'
    | 'phone_reserved'
    | 'transitioning'
    | 'conflict_detected'
    | string
  headUnitState?: 'awake' | 'sleep_requested' | 'asleep' | 'unknown' | string
  voltageOnlyMode?: boolean
  wifiConnected?: boolean
  accStateKnown?: boolean
  accOn?: boolean
  ingestionSleepHoldKnown?: boolean
  ingestionSleepHold?: boolean
  sleepWindowPolicy?: string
  sleepWindowTargetS?: number | null
  sleepWindowObservedS?: number | null
  sleepWindowVerified?: boolean
  sleepWindowError?: string | null
  currentDriveId?: string | null
  lastDriveId?: string | null
  lastDriveFinishedAtUtc?: string | null
  pendingBundleCount?: number
  sampleCount?: number
  lastError?: string | null
  lastErrorAtUtc?: string | null
  updatedAtUtc?: string | null
}

export interface OBDBundle {
  id: number
  driveId: string
  schemaVersion: number
  bundleSha256: string
  filename: string
  sizeBytes: number
  vehicleId: string
  driveStartedAt: string
  driveFinishedAt: string
  sampleCount: number
  diagnosticCount: number
  metadataTrusted: boolean
  state: string
  lastError: string | null
  failureKind: string | null
  verifiedAt: string | null
  duplicate: boolean
  warnings: string[]
}

export interface OBDRecordingGap {
  previousDriveId: string
  nextDriveId: string
  previousObservationAt: string
  nextObservationAt: string
  observationIntervalS: number
  nominalIntervalS: number
  unobservedExcessS: number
  classification: 'likely_reconnect' | 'unconfirmed_interruption'
  interruptionReason: string
  movingBefore: boolean | null
  movingAfter: boolean | null
  timestampBasis: 'response_completion' | 'row_observation'
}

export interface OBDFuelEconomy {
  averageFuelConsumptionL100km: number | null
  fuelEconomyDistanceKm: number | null
  fuelEconomyFuelL: number | null
  fuelEconomyDurationS: number | null
  fuelEconomyCoveragePct: number | null
  fuelEconomyTimeCoveragePct: number | null
}

export interface OBDDriveSummary extends OBDFuelEconomy {
  driveId: string
  vehicleId: string
  startedAt: string
  finishedAt: string
  originalTimezone: string | null
  startReason: string | null
  stopReason: string | null
  obdProtocol: string | null
  completionStatus: string
  producerCompletionStatus: string
  lifecycleStatus: 'complete' | 'interrupted' | 'recovered' | string
  cleanEnd: boolean
  interruptionReason: string | null
  firstSampleAt: string | null
  lastSampleAt: string | null
  lastSuccessfulResponseAt: string | null
  finalizationObservedAt: string | null
  connectionLossCount: number
  gapCount: number
  longestGapS: number | null
  dataCompletenessPercentage: number | null
  processingStatus: string
  lastProcessingError: string | null
  summarySource: 'producer' | 'derived' | string
  summaryGeneratedAt: string | null
  durationS: number | null
  distanceKm: number | null
  averageSpeedKmh: number | null
  maximumSpeedKmh: number | null
  averageRpm: number | null
  maximumRpm: number | null
  idleDurationS: number | null
  estimatedFuelUsedL: number | null
  maximumCoolantTemperatureC: number | null
  maximumEngineLoadPct: number | null
  missingDataDurationS: number | null
  expectedSampleCount: number
  receivedSamplePercentage: number | null
  sampleCount: number
  errorCount: number
  dtcsObserved: string[]
  bundleId: number
  bundleFilename: string
  bundleSha256: string
  bundleAvailable: boolean
  bundleDownloadUrl: string | null
  exportStatus: string
  backupStatus: string
  storageStatus: string
  copiedAt: string | null
  storedAt: string | null
  verifiedAt: string | null
  bundleError: string | null
  validationWarnings: string[]
  gapAnalysis?: OBDGapAnalysis | null
  recordingGapBefore?: OBDRecordingGap | null
  recordingGapAfter?: OBDRecordingGap | null
  gapScope?: 'within_segment'
  missingDataDurationDefinition?: string
  producerMissingDataDurationS?: number | null
  producerMissingDataDurationDefinition?: string
}

export interface OBDCadenceQuality {
  observationCount: number
  firstObservedAt: string | null
  lastObservedAt: string | null
  expectedCadenceS: number
  gapThresholdS: number
  medianCadenceS: number | null
  p95CadenceS: number | null
  p99CadenceS: number | null
  maximumCadenceS: number | null
  cadenceIsSampled: boolean
  gapCount: number
  totalGapDurationS: number
  longestGapS: number | null
  outOfOrderCount: number
  gaps: { startAt: string; endAt: string; durationS: number; excessS: number }[]
  gapsTruncated: boolean
}

export interface OBDSignalQuality extends OBDCadenceQuality {
  name: string
  label: string
  pid: string | null
  tier: 'fast' | 'medium' | 'slow' | string
  provenance: 'measured' | 'derived' | string
  discrete: boolean
  supported: boolean
  expectedObservationCount: number
  receivedObservationCount: number
  missingObservationCount: number
  missingRunCount: number | null
  longestMissingRun: number | null
  coveragePercentage: number | null
}

export interface OBDGapAnalysis {
  schemaVersion: number
  pollPlanVersion: number
  nominalCycleS: number
  gapTolerance: number
  supportedPidSource: string
  supportedPids: string[]
  transport: OBDCadenceQuality & {
    expectedObservationCount: number
    receivedObservationCount: number
    sequenceGapCount: number
    coveragePercentage: number | null
  }
  signals: OBDSignalQuality[]
  aggregateSignalCompletenessPercentage: number | null
}

export interface OBDDrivesTotals extends OBDFuelEconomy {
  driveCount: number
  totalDistanceKm: number
  totalDurationS: number
  totalIdleDurationS: number
  totalFuelUsedL: number | null
  maximumSpeedKmh: number | null
  maximumRpm: number | null
  maximumCoolantTemperatureC: number | null
  totalSampleCount: number
  firstDriveAt: string | null
  lastDriveAt: string | null
}

export interface OBDSeriesSample {
  sampleId: string
  t: string
  sequence: number
  ecuDataStatus: 'live' | 'last_known' | string
  quality: { transport?: string; parser?: string; missingPids?: number[]; pidResponseAgeMs?: Record<string, number> | null } | null
  provenance: Record<string, 'measured' | 'derived' | string>
  engineRpm: number | null
  vehicleSpeedKmh: number | null
  coolantTemperatureC: number | null
  intakeAirTemperatureC: number | null
  engineLoadPct: number | null
  throttlePositionPct: number | null
  timingAdvanceDeg: number | null
  massAirFlowGS: number | null
  shortTermFuelTrimPct: number | null
  longTermFuelTrimPct: number | null
  oxygenSensor1VoltageV: number | null
  oxygenSensor2VoltageV: number | null
  milOn: boolean | null
  dtcCount: number | null
  adapterVoltageV: number | null
  estimatedFuelRateLH: number | null
  estimatedFuelConsumptionL100km: number | null
}

export interface OBDSignalMetadata {
  name: string
  label: string
  pid: string | null
  tier: string
  expectedCadenceS: number
  provenance: 'measured' | 'derived' | string
  discrete: boolean
}

/**
 * What the adapter's voltage reading supports saying about the battery.
 *
 * Two measurements out of one number, kept apart deliberately: `charging` is the alternator
 * while the engine ran, and `stateOfCharge` is the battery's own resting voltage - which is
 * null whenever the engine never stopped inside the drive, because a battery at 40% and one
 * at 100% both read ~14 V while being charged.
 */
export interface OBDBattery {
  observedMinV: number
  observedMaxV: number
  lastV: number
  crankingDipV: number | null
  charging: {
    state: 'healthy' | 'low' | 'high'
    summary: string
    typicalV: number
    minV: number
    maxV: number
    sampleCount: number
  } | null
  stateOfCharge: {
    percent: number
    /** What one 0.1 V adapter step is worth on the charge curve at this voltage. */
    uncertaintyPct: number
    restingV: number
    confidence: 'settled' | 'provisional' | 'single_reading'
    restDurationS: number
    engineOffConfirmed: boolean
    sampleCount: number
    measuredAt: string
    summary: string
  } | null
  stateOfChargeUnavailableReason?: string
}

export interface OBDDriveSeries {
  diagnosticTotal?: number
  diagnosticPage?: number
  diagnosticPages?: number
  sampling?: { totalSampleCount: number; returnedSampleCount: number; downsampled: boolean; method: string }
  drive: OBDDriveSummary
  journey: { id: number; title: string | null; overlapS: number } | null
  units: Record<string, string>
  signalMetadata: OBDSignalMetadata[]
  battery: OBDBattery | null
  samples: OBDSeriesSample[]
  diagnostics: { observedAt: string | null; kind: string; payload: Record<string, unknown> }[]
}

export interface CarPlayMilestone {
  at: string
  afterIgnitionS: number
}

export interface OBDCarPlayOutcome {
  status: 'unknown' | 'saved_phone_joined' | 'phone_handshake' | 'decoder_observed' | 'carplay_session' | 'zlink_video' | 'carplay_video'
  ignitionAt: string | null
  observedUntil: string | null
  hotspot: CarPlayMilestone | null
  savedPhoneLease: CarPlayMilestone | null
  phoneHandshake: CarPlayMilestone | null
  phoneHandoff: CarPlayMilestone | null
  videoSession: (CarPlayMilestone & {
    outputConfirmed: boolean
    durationS: number
    releaseScope: 'during_drive' | 'shutdown' | 'cross_ignition' | 'outside_window'
    releaseAfterStopS: number
  }) | null
  helper: (CarPlayMilestone & { action: 'early_retry' | 'waiting_connect' | 'waiting_cycle' }) | null
  recoveryChecks: (CarPlayMilestone & {
    stage: 'early' | 'plan' | 'late' | 'stalled' | 'silent'
    reason: string
    signals?: string[]
  })[]
  socketWaits?: (CarPlayMilestone & { event: 'error' | 'eof'; durationS: number })[]
  watcherObserved?: true | null
  projectionSamples?: (CarPlayMilestone & { active: boolean | null; checkpointS: number | null })[]
  missedCheckpointsS?: number[]
  retryDue: (CarPlayMilestone & { outsideWindow: boolean }) | null
}

/** Whether the camera's burned-in GPS stamp agrees with the engine that the car moved. */
export interface OBDCameraGps {
  status: 'ok' | 'frozen' | 'pending' | 'no_footage' | 'not_moving' | 'unknown'
  windowStart: string | null
  windowEnd: string | null
  obdMovingS: number
  obdMovingShare: number
  overlayReadings: number
  overlayMovingReadings: number
  overlayMovingShare: number
  /** 95th percentile of the readings showing movement, so one misread digit cannot set it. */
  overlayTopSpeedKmh: number | null
  overlayPositions: number
  recordings: number
  pendingRecordings: number
}

export interface OBDCameraGpsRecent {
  frozen: { driveId: string; startedAt: string; distanceKm: number | null }[]
}

export interface OBDIgnitionCoverageCounts {
  rows: number
  speedRows: number
  rpmRows: number
  speedAndRpmRows: number
  voltageRows: number
  voltageOnlyRows: number
}

export type OBDIgnitionCoverage = Record<'accOn' | 'accOff' | 'unknown' | 'total', OBDIgnitionCoverageCounts> & {
  sampling?: { nominalCycleS: number; cumulativeExcessS: number | null }
  startup: {
    firstSpeedAt?: string | null
    accToFirstSpeedS?: number | null
    observedAccOnAt: string | null
    firstSpeedRpmAt: string | null
    accToFirstSpeedRpmS: number | null
    driveToFirstSpeedRpmS: number | null
    lowVoltageParkedWaits: number | null
    startupVoltageRechecks: number | null
    stages: { bluetoothReadyS?: number; adapterReadyS?: number; ecuReadyS?: number }
  }
}

export interface TemperatureAdvisory {
  state: 'fresh' | 'missing' | 'stale' | 'invalid' | 'unavailable'
  observedAt: string | null
  socC: number | null
  sustainedHot?: boolean
  expiresAt?: string
}

export interface OBDStatus {
  logger: OBDLoggerStatus | null
  loggerCheckedAt: string | null
  eventStream: {
    available: boolean
    checkedAt: string | null
    lastReceivedAt: string | null
    accepted: number
    duplicates: number
    sequenceGap: number
    lastError: string | null
    syncActive?: boolean
    syncPhase?: 'idle' | 'reading' | 'storing' | 'cleanup_pending'
    syncStartedAt?: string | null
    syncAgeS?: number | null
    skippedAttempts?: number
    lastSkippedAt?: string | null
  }
  waitingOnUnit: number
  currentBundleCopy: string | null
  lastCopyAt: string | null
  lastCopyError: string | null
  copyThroughputMbs: number
  counts: Record<string, number>
  storedDriveCount: number
  lastStoredDrive: OBDBundle | null
  lastCompletedDrive: OBDBundle | null
  lastStorageError: string | null
  duplicateCount: number
  failedCount: number
}

export interface OBDLoggerEvent {
  id: number
  sequence: number
  occurredAt: string
  receivedAt: string
  kind:
    | 'app.boot'
    | 'app.service'
    | 'network.wifi'
    | 'power.sleep_window'
    | 'obd.ble_connection'
    | 'obd.elm_session'
    | 'obd.ecu_session'
    | 'obd.poll_health'
    | 'drive.lifecycle'
    | 'ingest.handoff'
    | 'radio.observation'
    | 'bundle.export'
    | 'receipt.verification'
    | string
  level: 'info' | 'warning' | 'error'
  outcome: string
  reasonCode: string | null
  driveId: string | null
  metrics: Record<string, number>
  appVersionName: string
  appVersionCode: number
  buildGitSha: string
}

interface HevcQueueStatus {
  enabled: boolean
  eligible: number
  running: number
  completed: number
  skipped: number
  errors: number
  savedBytes: number
  lastReason: string | null
  etaSeconds?: number | null
  drainEtaSeconds?: number | null
  etaSamples?: number
  clipsPerHour?: number | null
}

export interface DatabaseSnapshot {
  id: string
  sha256: string
  sizeBytes: number
  createdAt: string
}

export interface ArchiveHistory {
  windows: {
    hours: number
    completed: number
    skipped: number
    errors: number
    arrivals: number
    coolingSeconds: number
    monitoredSeconds: number
  }[]
  lastSuccessAt: string | null
  recentFailures: {
    recordingId: number
    at: string
    encoder: string | null
    stage: string
    category: string
    exitCode: number | null
    elapsedS: number | null
    sourceDecode: 'ok' | 'failed' | 'unknown'
    candidateDecode: 'ok' | 'failed' | 'unknown'
  }[]
}

export interface LiveActivity {
  workerAvailable: boolean
  backup: Pick<IngestStatus, 'state' | 'phase' | 'unitOnline' | 'spaceHold' | 'wifiBandHold' | 'radioQuietingHold' | 'cancellationRequested'>
  archive: (Pick<HevcArchiveStatus, 'enabled' | 'paused' | 'backupActive' | 'analysisActive' | 'running' | 'encoder' | 'parallelActive' | 'fallbackActive'> & {
    mainWaiting: boolean | null
    cpuRetry?: Pick<NonNullable<HevcArchiveStatus['cpuRetry']>, 'enabled' | 'running' | 'thermalState' | 'temperatureC' | 'pauseC' | 'resumeC'>
  }) | null
}

export interface HevcArchiveStatus extends HevcQueueStatus {
  history?: ArchiveHistory
  paused: boolean
  backupActive: boolean
  analysisActive: boolean
  skipReasons?: { reason: string; count: number }[]
  errorReasons?: { reason: string; count: number }[]
  cpuRetry?: HevcQueueStatus & {
    windowHours?: number
    arrivals?: number
    decisions?: number
    netPerHour?: number
    workerLimit?: number
    temperatureC?: number | null
    thermalState?: 'ready' | 'cooling' | 'sensor_unavailable' | 'idle'
    pauseC?: number
    resumeC?: number
  }
  encoder?: 'hevc_vaapi' | 'libx265' | 'mixed' | null
  parallelActive?: boolean
  fallbackActive?: number
  intelCompleted?: number
  parallelCompleted?: number
  parallelFallbacks?: number
  etaBatches?: number
  etaParallel?: boolean
  etaEncoder?: 'hevc_vaapi' | 'libx265' | 'mixed' | null
}

export interface RecordingFilters extends Query {
  availability?: 'all' | 'available' | 'missing'
  page?: number
  pageSize?: number
  cameraId?: number
  journeyId?: number
  state?: string
  hasGps?: boolean
  hasDetections?: boolean
  dateFrom?: string
  dateTo?: string
  search?: string
  sort?: string
}

export const api = {
  status: () => request<Status>('/status'),
  overview: () => request<{
    snapshot: Status | null
    asOf: string | null
    refreshing: boolean
    refreshFailed: boolean
    volumeFreeBytes: number | null
    reserveBytes: number
    workerAvailable: boolean
  }>('/overview'),
  activity: () => request<LiveActivity>('/activity'),
  health: () => fetch('/health').then((r) => r.json()),

  auth: {
    /** Reachable signed out — it is how the app finds out that it is signed out. */
    state: () => request<AuthState>('/auth/state'),
    login: (username: string, password: string, remember: boolean) =>
      post<{ authenticated: boolean; username: string; expiresAt: string }>('/auth/login', {
        username,
        password,
        remember,
      }),
    logout: () => post<void>('/auth/logout'),
    /** Creates the account, or changes it. Signs every other browser out either way. */
    setCredential: (username: string, password: string, currentPassword?: string) =>
      request<void>('/auth/credential', {
        method: 'PUT',
        body: JSON.stringify(
          convertKeys({ username, password, currentPassword }, camelToSnake),
        ),
      }),
    /** Deletes the account and switches sign-in off with it. */
    clearCredential: (currentPassword?: string) =>
      post<void>('/auth/credential/clear', { currentPassword }),
    sessions: () => request<AuthSession[]>('/auth/sessions'),
    revokeSession: (id: number) => request<void>(`/auth/sessions/${id}`, { method: 'DELETE' }),
    revokeOtherSessions: () => post<{ revoked: number }>('/auth/sessions/revoke-all'),
  },

  recordings: {
    list: (filters?: RecordingFilters) =>
      request<Paginated<Recording> & { availableCount: number; historyCount: number }>('/recordings', { query: filters }),
    get: (id: number) => request<Recording>(`/recordings/${id}`),
    neighbours: (id: number) => request<RecordingNeighbours>(`/recordings/${id}/neighbours`),
    telemetry: (id: number) => request<TelemetryPoint[]>(`/recordings/${id}/telemetry`),
    /** What the overlay reader saw at this instant, and what it made of it. */
    osdDebug: (id: number, t: number) =>
      request<OsdDebug>(`/recordings/${id}/osd-debug`, { query: { t } }),
    /** The rendered composite: frame, cropped strip, and the thresholded mask. */
    osdDebugImage: (id: number, t: number) =>
      `/api/recordings/${id}/osd-debug.png?t=${encodeURIComponent(t)}`,
    detections: (id: number) => request<TrackedObject[]>(`/recordings/${id}/detections`),
    plates: (id: number) => request<PlateObservation[]>(`/recordings/${id}/plates`),
    reprocess: (id: number, stages: string[]) =>
      post<{ jobId: number }>(`/recordings/${id}/reprocess`, { stages }),
    updateEvent: (id: number, patch: { protected?: boolean; eventType?: string | null; eventNotes?: string | null }) =>
      request<Recording>(`/recordings/${id}/event`, {
        method: 'PATCH',
        body: JSON.stringify(convertKeys(patch, camelToSnake)),
      }),
    exportClipUrl: (id: number, start = 0, end?: number) =>
      `/api/recordings/${id}/export.mp4${buildQuery({ start, end })}`,
    exportMetadataUrl: (id: number) => `/api/recordings/${id}/export.json`,
    /** Streamed with HTTP range support so the player can seek. */
    streamUrl: (id: number) => `/stream/${id}`,
  },

  journeys: {
    motionQuality: () => request<{
      total: number; pending: number; moving: number; unconfirmed: number; unknown: number
    }>('/journeys/motion-quality'),
    list: (query?: Query) => request<Paginated<Journey>>('/journeys', { query }),
    get: (id: number) => request<JourneyDetail>(`/journeys/${id}`),
    merge: (journeyIds: number[]) => post<Journey>('/journeys/merge', { journeyIds }),
    split: (id: number, atRecordingId: number) =>
      post<Journey[]>(`/journeys/${id}/split`, { atRecordingId }),
    reprocess: (id: number, stages: string[]) =>
      post<{ queued: number; skipped: number; paused?: boolean }>(`/journeys/${id}/reprocess`, { stages }),
  },

  plates: {
    quality: () => request<{
      revision: string
      autoRevalidate: boolean
      queuePaused: boolean
      region: string
      cameras: { cameraId: number | null; name: string | null; eligibleRecordings: number; currentRecordings: number; remainingRecordings: number; failedRecordings: number; excludedRecordings: number }[]
    }>('/plates/quality'),
    /** `q` does partial matching: "ABC" matches "ABC123". */
    list: (query?: Query & { q?: string }) => request<Paginated<Plate>>('/plates', { query }),
    get: (id: number) => request<Plate>(`/plates/${id}`),
    observations: (id: number, query?: Query) =>
      request<Paginated<PlateObservation>>(`/plates/${id}/observations`, { query }),
    update: (id: number, patch: { flagged?: boolean; notes?: string; dismissed?: boolean }) =>
      request<Plate>(`/plates/${id}`, {
        method: 'PATCH',
        body: JSON.stringify(convertKeys(patch, camelToSnake)),
      }),
    correct: (id: number, text: string) => post<Plate>(`/plates/${id}/correct`, { text }),
    merge: (id: number, targetPlateId: number) =>
      post<Plate>(`/plates/${id}/merge`, { targetPlateId }),
  },

  vehicles: {
    list: (query?: Query) => request<Paginated<Vehicle>>('/vehicles', { query }),
    get: (id: number) => request<Vehicle>(`/vehicles/${id}`),
  },

  map: {
    revision: (signal?: AbortSignal) => request<string | null>('/system/map-revision', { signal }),
    /** Grid-aggregated fixes, ready for a heat layer. See the `Heatmap` type. */
    heatmap: (filters?: HeatmapFilters) => request<Heatmap>('/map/heatmap', { query: filters, responseKeys: 'map-layer' }),
    /** The paths themselves, split at signal gaps. See the `Routes` type. */
    routes: (filters?: RouteFilters) => request<Routes>('/map/routes', { query: filters, responseKeys: 'map-layer' }),
  },

  jobs: {
    list: (query?: Query) => request<Paginated<Job>>('/jobs', { query }),
    stats: () => request<QueueStats>('/jobs/stats'),
    pause: () => post<QueueStats>('/jobs/pause'),
    resume: () => post<QueueStats>('/jobs/resume'),
    retryFailed: () => post<{ retried: number }>('/jobs/retry-failed'),
    retry: (id: number) => post<Job>(`/jobs/${id}/retry`),
    cancel: (id: number) => request<void>(`/jobs/${id}`, { method: 'DELETE' }),
  },

  ingest: {
    status: () => request<IngestStatus>('/ingest/status'),
    carplayTraceStatus: () => request<CarPlayTraceStatus>('/ingest/carplay-trace'),
    startCarplayTrace: (durationS = 900) => post<CarPlayTraceStatus>('/ingest/carplay-trace', { durationS }),
    stopCarplayTrace: () => request<CarPlayTraceStatus>('/ingest/carplay-trace', { method: 'DELETE' }),
    movementStatus: () => request<MovementManifestStatus>('/ingest/movement-status'),
    maintenanceStatus: () => request<MaintenanceWakeStatus>('/ingest/maintenance'),
    startMaintenance: (durationS: number) => post<MaintenanceWakeStatus>('/ingest/maintenance', { durationS }),
    stopMaintenance: () => request<MaintenanceWakeStatus>('/ingest/maintenance', { method: 'DELETE' }),
    radioStatus: () => request<IngestRadioStatus>('/ingest/radio-status'),
    run: () => post<{ started: boolean; state: string }>('/ingest/run'),
    cancel: () => post<{ cancelled: boolean }>('/ingest/cancel'),
    // The URL comes back with the API key masked — it is rendered straight into the page.
    showTest: () => post<{ shown: boolean; url: string }>('/ingest/show-test'),
    history: (query?: Query) => request<Paginated<IngestRun>>('/ingest/history', { query }),
  },

  obd: {
    status: () => request<OBDStatus>('/obd/status'),
    events: (query?: Query) => request<Paginated<OBDLoggerEvent>>('/obd/events', { query }),
    bundles: (query?: Query) => request<Paginated<OBDBundle>>('/obd/bundles', { query }),
    drives: (query?: Query) => request<Paginated<OBDDriveSummary>>('/obd/drives', { query }),
    drivesSummary: () => request<OBDDrivesTotals>('/obd/drives/summary'),
    carplayOutcome: (driveId: string) =>
      request<OBDCarPlayOutcome>(`/obd/drives/${encodeURIComponent(driveId)}/carplay-outcome`),
    cameraGps: (driveId: string) =>
      request<OBDCameraGps>(`/obd/drives/${encodeURIComponent(driveId)}/camera-gps`),
    cameraGpsRecent: () => request<OBDCameraGpsRecent>('/obd/camera-gps/recent'),
    ignitionCoverage: (driveId: string) =>
      request<OBDIgnitionCoverage>(`/obd/drives/${encodeURIComponent(driveId)}/ignition-coverage`),
    driveSeries: (driveId: string, query?: { start?: string; end?: string; signals?: string; maxPoints?: number; diagnosticPage?: number; diagnosticPageSize?: number }) =>
      request<OBDDriveSeries>(`/obd/drives/${encodeURIComponent(driveId)}/series`, { query }),
    driveDiagnostics: (driveId: string, query: { start?: string; end?: string; diagnosticPage: number; diagnosticPageSize: number }) =>
      request<Pick<OBDDriveSeries, 'diagnostics' | 'diagnosticPage' | 'diagnosticPages' | 'diagnosticTotal'>>(
        `/obd/drives/${encodeURIComponent(driveId)}/diagnostics`, { query },
      ),
    driveForJourney: (journeyId: number) =>
      request<{ drive: OBDDriveSummary | null; overlapS: number | null; matchedDistanceKm?: number }>(
        `/obd/drives/for-journey/${journeyId}`,
      ),
    reprocessDrive: (driveId: string) =>
      post<{ result: Record<string, unknown>; drive: OBDDriveSummary }>(
        `/obd/drives/${encodeURIComponent(driveId)}/reprocess`,
      ),
    validate: (id: number) =>
      post<{ valid: boolean; bundle: OBDBundle }>(`/obd/bundles/${id}/validate`),
    rebuildStorage: () =>
      post<{ registered: number; duplicates: number; quarantined: number }>(
        '/obd/storage/rebuild',
      ),
  },

  settings: {
    display: () => request<DisplaySettings>('/settings/display'),
    // Setting keys are dotted backend identifiers ("storage.max_footage_gb"); converting
    // them to camelCase would break the round-trip, so these calls keep keys verbatim.
    get: () => request<SettingCategory[]>('/settings', { responseKeys: 'raw' }),
    update: (values: Record<string, unknown>) =>
      request<SettingCategory[]>('/settings', {
        method: 'PUT',
        body: JSON.stringify({ values }),
        responseKeys: 'raw',
      }),
    reset: (keys: string[]) => post<SettingCategory[]>('/settings/reset', { keys }, { responseKeys: 'raw' }),
  },

  scan: {
    now: () => post<ScanResult>('/scan'),
    processNew: () => post<{ queued: number }>('/process'),
    /**
     * Rebuild the queue from the footage, or requeue a targeted subset of it.
     *
     * With neither flag set this is a full reset: the queue is emptied, in-flight runs are
     * stopped, and it is rebuilt thumbnails-first then oldest-to-newest. The two flags are
     * targeted repairs and leave the rest of the queue alone.
     */
    previewReprocess: (stages: string[], onlyFailed: boolean, onlyOutdated: boolean) =>
      post<ReprocessResult>('/reprocess/preview', { stages, onlyFailed, onlyOutdated }),
    reprocessAll: (stages: string[], onlyFailed = false, onlyOutdated = false) =>
      post<ReprocessResult>('/reprocess', { stages, onlyFailed, onlyOutdated }),
  },

  telemetryQuality: (query?: { page?: number; pageSize?: number; reason?: string; dateFrom?: string; dateTo?: string }) => request<TelemetryQuality>('/telemetry/quality', { query }),

  retention: {
    hevc: () => request<HevcArchiveStatus>('/retention/hevc'),
    plan: () => post<RetentionPlan>('/retention/plan'),
    run: (previewId: string) => request<RetentionPlan>('/retention/run', { method: 'POST', query: { previewId } }),
    safety: () => request<SafetyReport>('/retention/safety'),
    history: (query?: Query) => request<Paginated<unknown>>('/retention/history', { query }),
  },

  logs: {
    list: (query?: Query) => request<Paginated<LogEntry>>('/logs', { query }),
  },

  unitLogs: {
    list: (query?: Query) => request<Paginated<UnitLogEntry>>('/unit-logs', { query }),
    tags: () => request<UnitLogTag[]>('/unit-logs/tags'),
    carplayTiming: (query?: Query) =>
      request<CarPlayTimingOut>('/unit-logs/carplay-timing', { query }),
    temperature: (query: { hours: 1 | 6 | 24 | 168 }) =>
      request<DashcamTemperatureHistory>('/unit-logs/temperature', { query }),
    temperatureAdvisory: () => request<TemperatureAdvisory>('/unit-logs/temperature/advisory'),
  },

  search: (q: string) => request<SearchResults>('/search', { query: { q } }),

  system: {
    hardware: () => request<Status['hardware']>('/system/hardware'),
    info: () => request<Record<string, unknown>>('/system/info'),
    database: () => request<Record<string, unknown> & {
      downloads?: DatabaseSnapshot[]
      localBackups?: { status: 'external' | 'unavailable' } | {
        status: 'available'; count: number; totalBytes: number
        latestModifiedAt: string | null; latestBytes: number | null
      }
    }>('/system/database'),
    createBackup: () => post<DatabaseSnapshot>('/system/database/backup'),
    backupUrl: (id: string) => '/api/system/database/backup/' + encodeURIComponent(id),
    restore: (file: File) =>
      request<{ validated: boolean; restartRequired: boolean; message: string }>('/system/database/restore', {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: file,
      }),
  },
}

/** Resolve a stored media path (thumbnail, crop) to a URL the browser can fetch. */
export function mediaUrl(path: string | null | undefined): string | undefined {
  if (!path) return undefined
  return `/media/${path.replace(/^\/+/, '')}`
}
