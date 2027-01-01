"""API response and request models.

Two rules run through all of these:

* Absolute filesystem paths never cross the API boundary. Clients get ids and
  media-relative paths, which are resolved server-side through the path guards.
* A plate is never returned without its confidence and its raw OCR text. The UI is
  required to present uncertainty rather than assert correctness, and it can only do that
  if the data carries it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api.deps import SQLITE_MAX_INT
from app.core.logging import redact, redact_text

T = TypeVar("T")


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Paginated(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int
    pages: int


class CameraOut(ApiModel):
    id: int
    key: str
    name: str
    role: str


class RecordingOut(ApiModel):
    id: int
    filename: str
    rel_path: str
    camera: CameraOut | None = None
    journey_id: int | None = None

    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_s: float | None = None
    time_from_osd: bool = False

    size_bytes: int = 0
    container: str | None = None
    video_codec: str | None = None
    video_profile: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    #: Container-declared rate when plausible; absent if the probe had to recover it.
    fps_container: float | None = None
    bitrate: int | None = None
    pix_fmt: str | None = None
    has_audio: bool = False
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None

    state: str
    metadata_state: str
    telemetry_state: str
    detection_state: str
    plate_state: str
    metadata_revision: str | None = None
    telemetry_revision: str | None = None
    detection_revision: str | None = None
    plate_revision: str | None = None
    error_message: str | None = None

    has_gps: bool = False
    gps_point_count: int = 0
    distance_m: float | None = None
    avg_speed_kmh: float | None = None
    max_speed_kmh: float | None = None
    gps_gap_count: int = 0
    gps_longest_gap_s: float = 0.0
    gps_recovered_count: int = 0
    gps_no_fix_count: int = 0
    gps_ocr_gap_count: int = 0
    gps_rejected_count: int = 0
    telemetry_problem_count: int = 0

    vehicle_count: int = 0
    plate_count: int = 0
    thumbnail_path: str | None = None
    file_missing: bool = False
    ignored: bool = False
    protected: bool = False
    event_type: str | None = None
    event_notes: str | None = None

    #: Carried only so the two fields below can be derived from it; the raw probe output
    #: is internal detail and never reaches a client.
    probe_json: dict[str, Any] | None = Field(default=None, exclude=True)

    #: Problems found in the source file itself -- a wrapped PTS, an unreadable frame, a
    #: frame rate the container lied about. Surfaced so a damaged recording reads as a bad
    #: file rather than as the application misbehaving.
    warnings: list[str] = Field(default_factory=list)
    source_damaged: bool = False

    @model_validator(mode="after")
    def _lift_probe_warnings(self) -> RecordingOut:
        if isinstance(self.probe_json, dict):
            self.warnings = [str(w) for w in self.probe_json.get("warnings") or []]
            self.source_damaged = bool(self.probe_json.get("source_damaged")) or bool(self.warnings)
        return self


class RecordingPage(Paginated[RecordingOut]):
    # Counts use the same filters as the list, before selecting an availability tab.
    available_count: int
    history_count: int


class RecordingNeighbourOut(ApiModel):
    id: int
    filename: str
    started_at: datetime | None = None


class RecordingNeighboursOut(BaseModel):
    """The clips either side of one on the same camera, for the viewer's prev/next."""

    previous: RecordingNeighbourOut | None = None
    next: RecordingNeighbourOut | None = None


class TelemetryPointOut(ApiModel):
    t_offset_s: float
    captured_at: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    #: When false the camera had no satellite lock. lat/lon are null and must not be
    #: plotted — the overlay prints a zero placeholder, which is not a position.
    has_fix: bool = False
    speed_kmh: float | None = None
    #: Derived from consecutive fixes, not reported by the camera.
    heading_deg: float | None = None
    ocr_confidence: float | None = None
    #: Exact production OCR text, retained so debug mode never substitutes a different
    #: seeked frame for the sample that was actually stored.
    raw_text: str | None = None
    #: Field-level extraction, validation and interpolation provenance.
    quality: dict[str, Any] = Field(default_factory=dict)


class JourneyOut(ApiModel):
    motion_json: dict | None = None
    id: int
    title: str | None = None
    started_at: datetime
    ended_at: datetime
    duration_s: float
    distance_m: float | None = None
    avg_speed_kmh: float | None = None
    max_speed_kmh: float | None = None
    has_gps: bool = False
    recording_count: int = 0
    vehicle_count: int = 0
    unique_plate_count: int = 0
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    manual: bool = False


class JourneyDetailOut(JourneyOut):
    gps_distance_partial: bool | None = None
    recordings: list[RecordingOut] = Field(default_factory=list)
    #: Drawable segments, each ``[lat, lon, recording_id, t_offset_s]``.
    #:
    #: Segments rather than one line, because a journey is not one unbroken road: signal is
    #: lost under cover, readings that fail validation are dropped, and clips can have
    #: minutes between them. Joining across those draws a road that was never taken.
    #:
    #: Each point carries where it came from. Without that the map could only guess, and it
    #: guessed badly — the click handler treated a point's position in the array as elapsed
    #: seconds into the journey's first recording, so clicking the far end of a drive
    #: opened the wrong clip at a time that had nothing to do with the place clicked.
    route: list[list[tuple[float, float, int, float]]] = Field(default_factory=list)


class TrackedObjectOut(ApiModel):
    id: int
    recording_id: int
    class_label: str
    confidence_max: float
    first_seen_offset_s: float
    last_seen_offset_s: float
    duration_s: float
    frame_count: int
    lat: float | None = None
    lon: float | None = None
    crop_path: str | None = None


class PlateOut(ApiModel):
    id: int
    display_text: str
    normalised_text: str
    #: Null means the reading matched no known Australian format. The UI flags that
    #: rather than presenting a guess as a confirmed plate.
    pattern_name: str | None = None
    region: str | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    observation_count: int = 0
    journey_count: int = 0
    best_confidence: float = 0.0
    flagged: bool = False
    dismissed: bool = False
    notes: str | None = None
    representative_crop_path: str | None = None
    representative_vehicle_path: str | None = None


class PlateObservationOut(ApiModel):
    id: int
    plate_id: int
    recording_id: int
    recording_filename: str | None = None
    journey_id: int | None = None
    camera_name: str | None = None
    t_offset_s: float
    captured_at: datetime | None = None
    #: The untouched OCR output, always kept beside the normalised value.
    raw_text: str
    normalised_text: str
    ocr_confidence: float
    detection_confidence: float
    vote_count: int = 1
    lat: float | None = None
    lon: float | None = None
    plate_crop_path: str | None = None
    vehicle_crop_path: str | None = None
    ocr_mirrored: bool | None = None
    orientation_method: str | None = None
    orientation_margin: float | None = None
    normalisation_substitutions: int | None = None
    recognition_method: str | None = None
    confirmation: str | None = None
    frames_checked: int | None = None
    supporting_frame_offsets_s: list[float] | None = None


class VehicleOut(ApiModel):
    id: int
    class_label: str | None = None
    primary_plate: PlateOut | None = None
    #: Where and when this was seen, so the sighting leads back to the footage.
    #:
    #: The row always carried these; the schema simply dropped them, which left the
    #: Vehicles page showing ten thousand crops with no way to reach any of the recordings
    #: they came from.
    recording_id: int | None = None
    first_seen_offset_s: float | None = None
    lat: float | None = None
    lon: float | None = None
    #: Null unless a classifier actually produced them. Nothing is inferred.
    make: str | None = None
    model: str | None = None
    colour: str | None = None
    classifier: str | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    observation_count: int = 0
    representative_crop_path: str | None = None


class JobOut(ApiModel):
    id: int
    recording_id: int | None = None
    recording_filename: str | None = None
    kind: str
    stages: list[str] | None = None
    state: str
    progress: float = 0.0
    stage_current: str | None = None
    speed_realtime: float | None = None
    decoder: str | None = None
    inference_device: str | None = None
    stage_devices: dict[str, str] = Field(default_factory=dict)
    resource_state: str | None = None
    attempts: int = 0
    max_attempts: int = 3
    queued_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error_message: str | None = None


class QueueStatsOut(BaseModel):
    queued: int = 0
    running: int = 0
    failed: int = 0
    completed: int = 0
    completed_today: int = 0
    #: Waiting or running jobs from the thumbnail-first pass, which is a phase of the run
    #: rather than a queue of its own. Included in ``queued``/``running``.
    thumbnails_pending: int = 0
    #: "thumbnails", "analysis" or "idle" -- which pass the queue is working through.
    phase: str = "idle"
    paused: bool = False
    backup_priority_active: bool = False
    throughput_per_hour: float | None = None
    estimated_minutes_remaining: float | None = None


class LogEntryOut(ApiModel):
    id: int
    ts: datetime
    level: str
    logger: str
    message: str
    context: dict[str, Any] | None = None
    recording_id: int | None = None
    job_id: int | None = None

    @field_validator("message")
    @classmethod
    def redact_message(cls, value: str) -> str:
        # Older persisted logs predate current redaction rules. Reading them must
        # not reveal those credentials or require rewriting the source evidence.
        return redact_text(value)

    @field_validator("context")
    @classmethod
    def redact_context(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return redact(value)


class UnitLogEntryOut(ApiModel):
    """One filtered line of the head unit's own system log."""

    id: int
    occurred_at: datetime
    received_at: datetime
    pid: int
    tid: int
    level: str
    tag: str
    message: str

    @field_validator("message")
    @classmethod
    def redact_message(cls, value: str) -> str:
        return redact_text(value)


class SettingOut(BaseModel):
    key: str
    label: str
    type: str
    value: Any = None
    default: Any = None
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    choices: list[dict[str, str]] = Field(default_factory=list)
    unit: str | None = None
    dangerous: bool = False
    read_only: bool = False
    requires: str | None = None
    is_default: bool = True


class SettingCategoryOut(BaseModel):
    key: str
    label: str
    description: str = ""
    settings: list[SettingOut] = Field(default_factory=list)


class DisplaySettingsOut(BaseModel):
    timezone: str
    tile_url: str
    attribution: str
    max_zoom: int


class SettingsUpdate(BaseModel):
    values: dict[str, Any]


class SettingsReset(BaseModel):
    keys: list[str]


# --------------------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------------------


class AuthStateOut(BaseModel):
    """What the browser is told before it has signed in.

    ``required`` and ``authenticated`` are the whole answer for a visitor who has not. The
    remaining fields describe the configured account, and are filled in only once the
    caller is entitled to know -- either because they are signed in, or because sign-in is
    off and the deployment is open to them anyway. An unauthenticated stranger learns that
    a password is wanted and nothing else.
    """

    required: bool
    authenticated: bool
    username: str | None = None
    #: Whether an account exists at all, which is what the Settings page keys off.
    configured: bool = False
    #: Sign-in is switched on with no account behind it, so the app is serving unguarded.
    #: Only reachable by hand-editing the database or restoring a backup from a deployment
    #: that had one. Reported so the Security panel can say so rather than let a page that
    #: reads "protected" sit in front of one that is not.
    misconfigured: bool = False
    #: Whether this caller may claim the first account. Restricted to the local network so
    #: that the window before a password is set is not an open invitation on a public
    #: hostname; the UI uses it to explain itself rather than to enforce anything.
    can_claim_account: bool = False
    remember_days: int | None = None


class LoginRequest(BaseModel):
    username: str = Field(max_length=128)
    #: Deliberately unbounded here. Pydantic v2 puts the offending value in `input` on
    #: every validation error, and FastAPI serialises that straight into the 422 body — so
    #: a `max_length` on this field would echo the submitted password back to the caller
    #: and into anything that logs response bodies. The bound is applied in the handler.
    password: str
    #: "Stay signed in" — a persistent cookie lasting ``security.remember_days``.
    remember: bool = False


class LoginResponse(BaseModel):
    authenticated: bool
    username: str
    expires_at: datetime


class CredentialRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8, max_length=1024)
    #: Required when an account already exists and sign-in is on, so that a session someone
    #: else is holding cannot be used to change the password and lock the owner out.
    current_password: str | None = Field(default=None, max_length=1024)


class UnifiCredentialRequest(BaseModel):
    """How to sign in to the UniFi console. Either an API key, or a username and password.

    An API key is preferred: it is scoped to the Network application and can be revoked from
    the console without disturbing anybody's login. Write-only -- there is no schema that
    reads either value back.
    """

    api_key: str | None = Field(default=None, max_length=512)
    username: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, max_length=1024)


class CredentialClearRequest(BaseModel):
    current_password: str | None = Field(default=None, max_length=1024)


class AuthSessionOut(BaseModel):
    id: int
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime
    remembered: bool
    user_agent: str | None = None
    created_ip: str | None = None
    #: True for the browser making this request, so the UI can label it and refuse to
    #: present signing itself out as if it were signing out something else.
    current: bool = False


class ReprocessRequest(BaseModel):
    #: "metadata" | "telemetry" | "detection" | "plates" | "everything"
    stages: list[str] = Field(default_factory=lambda: ["everything"])


class ReprocessAllRequest(ReprocessRequest):
    #: Limit the rerun to recordings that previously failed, rather than the whole library.
    only_failed: bool = False
    #: Queue only recordings whose stored stage revision is older than this release.
    only_outdated: bool = False


#: A row id inside a request body. Path and query bounds do not reach here, and
#: ``Journey.id.in_(journey_ids)`` binds these straight to SQLite. See deps.SQLITE_MAX_INT.
BodyRowId = Annotated[int, Field(ge=1, le=SQLITE_MAX_INT)]


class MergeRequest(BaseModel):
    #: Bounded in length as well: this is a UI multi-select, and the library holds ~130
    #: journeys, so a list longer than this is not something a person assembled.
    journey_ids: list[BodyRowId] = Field(max_length=1000)


class SplitRequest(BaseModel):
    at_recording_id: BodyRowId


class PlatePatch(BaseModel):
    flagged: bool | None = None
    notes: str | None = None
    dismissed: bool | None = None


class PlateCorrectRequest(BaseModel):
    text: str = Field(min_length=1, max_length=32)


class PlateMergeRequest(BaseModel):
    target_plate_id: BodyRowId


class RecordingEventPatch(BaseModel):
    protected: bool | None = None
    event_type: str | None = Field(default=None, max_length=64)
    event_notes: str | None = Field(default=None, max_length=4000)


class TelemetryQualityRecordingOut(BaseModel):
    review_state: str | None = None
    revision: str | None = None
    recording_id: int
    filename: str
    started_at: datetime | None = None
    points: int = 0
    fixes: int = 0
    gaps: int = 0
    longest_gap_s: float = 0.0
    recovered: int = 0
    real_gps_loss: int = 0
    ocr_unreadable: int = 0
    rejected: int = 0
    problems: int = 0
    status: str
    reasons: list[str] = Field(default_factory=list)


class TelemetryGpsCoverageOut(BaseModel):
    """Stored sample coverage for current, finished analyses that contain samples."""

    recordings: int = 0
    total_points: int = 0
    accepted_points: int = 0
    no_fix_points: int = 0
    ocr_unreadable_points: int = 0
    rejected_points: int = 0
    full_coverage_recordings: int = 0
    gap_recordings: int = 0
    warning_recordings: int = 0
    warning_only_recordings: int = 0
    problem_samples: int = 0


class TelemetryQualityOut(BaseModel):
    recordings: int = 0
    healthy: int = 0
    degraded: int = 0
    no_fix: int = 0
    pending: int = 0
    total_gaps: int = 0
    paired_recoveries: int = 0
    reviewed_legacy_recordings: int = 0
    repair_needed_recordings: int = 0
    outdated_recordings: int = 0
    empty_recordings: int = 0
    gps_coverage: TelemetryGpsCoverageOut = Field(default_factory=TelemetryGpsCoverageOut)
    issue_total: int = 0
    issue_limit: int = 250
    issue_page: int = 1
    issue_pages: int = 1
    issues: list[TelemetryQualityRecordingOut] = Field(default_factory=list)


class SafetyCheckOut(BaseModel):
    name: str
    passed: bool
    reason: str | None = None


class SafetyReportOut(BaseModel):
    ok: bool
    checks: list[SafetyCheckOut] = Field(default_factory=list)
    blocked_reason: str | None = None
    footage_dir: str | None = None
    file_count: int = 0
    total_bytes: int = 0
    writable: bool = False


class RetentionCandidateOut(BaseModel):
    recording_id: int
    filename: str
    started_at: datetime | None = None
    size_bytes: int
    reason: str


class RetentionPassOut(BaseModel):
    rule: Literal["size", "idle", "parked"]
    enabled: bool
    candidate_count: int
    candidate_bytes: int
    deleted_count: int = 0
    deleted_bytes: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    dry_run: bool
    blocked: bool
    blocked_reason: str | None = None


class RetentionPlanOut(BaseModel):
    preview_id: str
    passes: list[RetentionPassOut]
    bytes_before: int
    bytes_limit: int
    bytes_to_free: int
    would_delete_count: int
    would_free_bytes: int
    over_limit: bool
    blocked: bool
    blocked_reason: str | None = None
    #: False in the recommended read-only deployment: the plan is a report, not an action.
    deletion_enabled: bool
    candidates: list[RetentionCandidateOut] = Field(default_factory=list)
    skipped: dict[str, int] = Field(default_factory=dict)
    safety: SafetyReportOut | None = None


class IngestRadioDeviceStateOut(BaseModel):
    """Bounded evidence for one radio; never contains commands or recovery material."""

    baseline: Literal["on", "off", "transport", "unknown"]
    disable_attempted: bool
    disable_verified: bool
    restore_attempted: bool
    restore_verified: bool


class IngestRadioLoggerStateOut(BaseModel):
    quiesce_capable: bool
    quiesce_attempted: bool
    quiesce_verified: bool
    resume_attempted: bool
    resume_verified: bool


class IngestRadioTransitionOut(BaseModel):
    phase: str = Field(max_length=32)
    active: bool
    recovery_required: bool
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    bluetooth: IngestRadioDeviceStateOut
    hotspot: IngestRadioDeviceStateOut
    obd_logger: IngestRadioLoggerStateOut
    #: Which side actually proved the baseline: ``server`` over ADB, ``unit`` from the
    #: head unit's own pre-sleep watchdog, or ``None`` when nothing has proved it yet.
    restore_evidence_source: str | None = None
    unit_reported_at: datetime | None = None
    unit_sleep_reported_at: datetime | None = None


class IngestRadioStatusOut(BaseModel):
    """Credential-free current/latest transition state rendered by the Backup page."""

    quieting_enabled: bool
    transition: IngestRadioTransitionOut | None = None


class IngestRadioRecoveryRequest(BaseModel):
    """One pre-sleep radio report from the head unit's detached watchdog.

    Posted by a hand-rolled HTTP request over ``nc``, not by a browser and not by anything
    holding this application's API key -- the token here is minted per transition and
    authorises exactly this one report. Every field is bounded because the sender is a
    shell script on a device this app does not own.
    """

    transition_id: str = Field(max_length=36)
    token: str = Field(max_length=64)
    reason: str = Field(default="", max_length=32)
    bluetooth: str = Field(default="skip", max_length=8)
    hotspot: str = Field(default="skip", max_length=8)
    interface: str = Field(default="", max_length=32)


class IngestRadioRecoveryResponse(BaseModel):
    #: The watchdog greps for this exact field before it stops retrying.
    accepted: bool


class IngestWebhookRequest(BaseModel):
    trigger: str = "webhook"
    vehicle_id: str | None = None
    timestamp: str | None = None


class IngestWebhookResponse(BaseModel):
    started: bool
    already_running: bool = False
    state: str


class StatusTotals(BaseModel):
    recordings: int = 0
    journeys: int = 0
    telemetry_points: int = 0
    tracked_objects: int = 0
    plates: int = 0
    footage_bytes: int = 0
    footage_files: int = 0
    duration_s: float = 0.0


class StatusProcessing(BaseModel):
    completed: int = 0
    pending: int = 0
    processing: int = 0
    failed: int = 0
    #: Files that can never be processed -- empty, or carrying no video stream. Counted
    #: separately from `failed` and shown separately, because they used to be counted as
    #: failures and were then removed from the retry population: without a home of their
    #: own they would simply disappear from the dashboard, which is the one place an
    #: operator would look to find out why three files never finish.
    invalid: int = 0
    #: On disk but still being written, so not yet work that is waiting.
    settling: int = 0
    recordings_today: int = 0
    throughput_per_hour: float | None = None


class StatusStorage(BaseModel):
    volume_free_bytes: int | None = None
    volume_total_bytes: int | None = None
    reserve_bytes: int = 0
    limit_bytes: int = 0
    used_bytes: int = 0
    deletion_enabled: bool = False
    cleanup_enabled: bool = False
    idle_delete_enabled: bool = False
    parked_delete_enabled: bool = False
    #: Unknown on read-only status queries; retention verifies this before deleting.
    footage_writable: bool | None = None


class FeatureStatus(BaseModel):
    """Whether an optional analysis feature can actually run, and whether it has.

    Exists so the UI can tell two very different zeroes apart. "0 vehicles seen" across
    674 recordings reads as a finding — nothing was out there — when the truth was that
    the detection models 404'd on every attempt and the stage never ran at all. A count
    is only meaningful once you know the thing producing it was working.
    """

    key: str
    label: str
    #: The user has this feature switched on in settings.
    enabled: bool
    #: Everything it needs is present: models downloaded, libraries importable.
    ready: bool
    #: Why it is not ready, in words a user can act on. None when it is.
    blocked_reason: str | None = None
    #: Results actually recorded so far, so "ready but never run" is distinguishable
    #: from "ran and genuinely found nothing".
    results: int = 0


class StatusOut(BaseModel):
    totals: StatusTotals
    processing: StatusProcessing
    storage: StatusStorage
    latest_journey: JourneyOut | None = None
    hardware: dict[str, Any]
    features: list[FeatureStatus] = Field(default_factory=list)
    version: str
    #: The configured display timezone, so the UI shows the camera's own clock.
    #:
    #: Every timestamp leaves here as UTC, and the browser was formatting them in whatever
    #: zone the machine looking at them happens to be in. For a dashcam library that is the
    #: wrong answer even when it is the same answer: the footage, the burned-in overlay and
    #: the filenames are all in the camera's local time, so a recording viewed from another
    #: zone should still read as the hour it was actually driven.
    timezone: str = "UTC"


class SearchResults(BaseModel):
    plates: list[PlateOut] = Field(default_factory=list)
    recordings: list[RecordingOut] = Field(default_factory=list)
    journeys: list[JourneyOut] = Field(default_factory=list)


class HealthOut(BaseModel):
    status: str
    database: str
    scanner: str
    worker: str
    version: str
    detail: dict[str, Any] = Field(default_factory=dict)


class HeatmapOut(BaseModel):
    """Grid cells with a visit count, ready to be drawn as a heat layer.

    ``points`` is deliberately a bare ``[lat, lon, weight]`` triple rather than an object
    per cell. There can be twenty thousand of them, and the field names would be most of
    the payload.
    """

    points: list[list[float]] = Field(default_factory=list)
    #: Decimal places the grid was rounded to: 2 is about 1.1 km, 3 about 110 m, 4 about 11 m.
    precision: int
    cells: int
    #: Visits in the busiest cell. The client normalises its colour ramp against this.
    max_weight: int
    #: Total fixes represented, which is also seconds of driving at the 1 Hz sample rate.
    total_points: int
    average_speed_kmh: float | None = None
    #: True when the cell cap was hit, so the map is showing the densest cells only.
    truncated: bool = False


class RoutesOut(BaseModel):
    """Every drive as drawable lines, to trace the roads under the heat map.

    ``lines`` is a list of polylines, each a list of ``[lat, lon]`` pairs. Bare pairs
    rather than objects because there are tens of thousands of them and field names would
    be most of the payload.

    A drive is several lines, not one. The camera loses its lock in tunnels, rejected
    readings leave holes, and a journey stitches together clips minutes apart — joining
    across any of those draws a road that does not exist.
    """

    lines: list[list[list[float]]] = Field(default_factory=list)
    journeys: int = 0
    segments: int = 0
    points: int = 0
    #: Simplification tolerance actually applied, in metres.
    simplify_m: float = 0.0
    #: True when the point cap was reached, so the network shown is incomplete.
    truncated: bool = False
