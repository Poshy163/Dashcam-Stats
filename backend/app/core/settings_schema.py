"""Declarative definition of every UI-editable setting.

This module is the single source of truth: it drives defaults, validation, the
``/api/settings`` payload, and the rendering of the Settings page. Adding a setting
here is all that is required to make it appear in the UI.

Deployment configuration (paths, port) lives in environment variables and is
deliberately *not* here -- see ``app.config``. Everything else is editable at runtime
and takes effect without a restart.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Literal
from zoneinfo import ZoneInfo

SettingType = Literal["bool", "int", "float", "string", "select", "path", "bytes"]

# The Android OBD companion and the server jointly own one sleep policy. These values are
# evidence-contract constants, not tuning knobs: accepting a different WebUI value would let
# the puller fight the app over the persistent vendor property during radio recovery.
INGEST_SLEEP_WINDOW_ACTIVE_SECONDS = 1200
INGEST_SLEEP_WINDOW_IDLE_SECONDS = 300
INGEST_STREAM_FILES_DEFAULT = 12
FIXED_SETTING_VALUES: dict[str, object] = {
    "ingest.manage_sleep_window": True,
}

#: The zone the deployment says it is in, if it says anything.
#:
#: ``TZ`` is shipped in docker-compose.yml and documented in the README as the timezone
#: knob, and until this existed nothing in the application read it. The zone that actually
#: decides how every filename timestamp is interpreted is ``general.timezone``, whose
#: default was the author's own -- so a first-time user outside Adelaide who followed the
#: quick start had every recording's ``started_at`` shifted by their real offset, up to
#: thirteen and a half hours, which tears journeys apart and moves every date filter. It
#: failed silently, and the one thing they would reach for to fix it did nothing.
#:
#: The fallback is unchanged on purpose. An existing deployment that has neither set the
#: setting nor exported ``TZ`` keeps interpreting its library exactly as it did yesterday;
#: this only gives ``TZ`` the meaning it was already documented to have.
#: The zone every library indexed before ``TZ`` was honoured was read through, whatever
#: the environment said. ``seed_timezone`` pins this for a database that already holds
#: recordings, so an upgrade cannot retroactively reinterpret them.
HISTORICAL_TIMEZONE = "Australia/Adelaide"

_FALLBACK_TIMEZONE = HISTORICAL_TIMEZONE


def default_timezone() -> str:
    name = (os.environ.get("TZ") or "").strip()
    if not name:
        return _FALLBACK_TIMEZONE
    try:
        ZoneInfo(name)
    except Exception:
        # A TZ nobody can resolve is worse than none: it would make every timestamp in the
        # library depend on a name the tz database has never heard of.
        return _FALLBACK_TIMEZONE
    return name


@dataclass(frozen=True)
class SettingDef:
    key: str
    label: str
    type: SettingType
    default: Any
    category: str
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[tuple[str, str], ...] = ()
    unit: str | None = None
    # Settings that can destroy data are flagged so the UI can confirm them.
    dangerous: bool = False
    # Shown but not editable (derived/detected values).
    read_only: bool = False
    # Internal state edited through a purpose-built action, rather than a raw input.
    hidden: bool = False
    requires: str | None = None  # key of a bool setting that gates this one


CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("general", "General", "Timezone, footage location and thumbnails"),
    ("scanner", "Scanner", "How often new footage is discovered"),
    ("processing", "Processing", "Workers, hardware acceleration and detection models"),
    ("telemetry", "Telemetry", "Reading the burned-in GPS/speed overlay"),
    ("plates", "Licence Plates", "Plate detection, OCR and deduplication"),
    ("journeys", "Journeys", "How recordings are grouped into drives"),
    ("events", "Events", "Protection and automatic driving-event rules"),
    ("storage", "Storage", "Retention limits and cleanup behaviour"),
    ("ingest", "Backup / Ingest", "Pulling footage off the dashcam head unit"),
    ("maps", "Maps", "Map tiles and rendering"),
    ("security", "Access", "Whether this deployment asks for a password"),
    ("advanced", "Advanced", "Logging, database and diagnostics"),
)


#: Five entries were removed from this tuple rather than left inert, and the reasoning is
#: worth keeping: ``telemetry.engine`` offered a general-OCR engine that does not exist
#: anywhere in the codebase (there is no PaddleOCR code, dependency or model);
#: ``telemetry.auto_calibrate`` gated a calibration path with no callers;
#: ``plates.ocr_confidence`` promised to mark readings uncertain, and nothing anywhere
#: marks a reading uncertain; ``plates.save_frame_thumb`` promised a full-frame image that
#: is never written; ``plates.dedupe_window_s`` promised a time-window collapse that does
#: not exist. Every one of them rendered as a working control on the Settings page.
#:
#: A setting nobody reads is worse than a missing feature: it tells the operator they have
#: tried something. Rows already stored against these keys are reported as unknown by
#: ``_build_cache`` and left in place, so nothing breaks on downgrade.
SETTINGS: tuple[SettingDef, ...] = (
    # ---------------------------------------------------------------- general
    SettingDef(
        "general.timezone",
        "Timezone",
        "string",
        default_timezone(),
        "general",
        "IANA timezone used to interpret filename timestamps and display times. The "
        "dashcam's on-screen clock is local time with no zone information, so this must "
        "match the camera's configured zone. Defaults to the container's TZ variable when "
        "one is set.",
    ),
    SettingDef(
        "general.footage_dir",
        "Dashcam directory",
        "path",
        "/dashcam",
        "general",
        "Where raw footage is mounted. Must be inside the container's allowed roots.",
    ),
    SettingDef(
        "general.media_extensions",
        "Footage file extensions",
        "string",
        ".ts,.mp4,.mov,.avi,.mkv",
        "general",
        "Comma-separated list of extensions treated as footage.",
    ),
    SettingDef(
        "general.thumbnail_width",
        "Thumbnail width",
        "int",
        480,
        "general",
        "Width of generated recording thumbnails.",
        minimum=160,
        maximum=1920,
        unit="px",
    ),
    SettingDef(
        "general.thumbnail_quality",
        "Thumbnail quality",
        "int",
        80,
        "general",
        "JPEG quality for thumbnails and crops.",
        minimum=40,
        maximum=100,
    ),
    SettingDef(
        "general.stream_cache_gb",
        "Playback cache size",
        "float",
        5.0,
        "general",
        "Browsers cannot play the camera's MPEG-TS files, so clips are remuxed to MP4 the "
        "first time they are viewed and cached here. The copies are disposable and live "
        "in /data; the least recently watched are evicted once this limit is reached.",
        minimum=0.5,
        maximum=500.0,
        unit="GB",
    ),
    # ---------------------------------------------------------------- scanner
    SettingDef(
        "scanner.enabled",
        "Scan automatically",
        "bool",
        True,
        "scanner",
        "Periodically look for new footage.",
    ),
    SettingDef(
        "scanner.interval_minutes",
        "Scan interval",
        "int",
        60,
        "scanner",
        "Minutes between automatic scans.",
        minimum=1,
        maximum=10080,
        unit="minutes",
        requires="scanner.enabled",
    ),
    SettingDef(
        "scanner.auto_process",
        "Process new recordings automatically",
        "bool",
        True,
        "scanner",
        "Queue newly discovered recordings for analysis as soon as they are found.",
    ),
    SettingDef(
        "scanner.damaged_footage_action",
        "Damaged footage",
        "select",
        "hide",
        "scanner",
        "What to do after a stable file is positively classified as permanently unusable "
        "(empty, no video stream, or no decodable frame). Recoverable container warnings "
        "do not trigger this policy. Hide keeps the source and analysis history but removes "
        "it from normal library views. Delete removes only the source footage, retains "
        "derived history, and is blocked unless "
        "the footage mount passes all deletion safety checks and is writable. Existing "
        "damaged files are reconciled on the next scan.",
        choices=(
            ("keep", "Keep and show"),
            ("hide", "Hide / blacklist (recommended)"),
            ("delete", "Permanently delete source footage"),
        ),
        dangerous=True,
    ),
    SettingDef(
        "scanner.settle_seconds",
        "File settle time",
        "int",
        90,
        "scanner",
        "A file must be unchanged for this long before it is processed. The dashcam writes "
        "directly to the share, so a segment may still be growing when it is first seen.",
        minimum=0,
        maximum=3600,
        unit="seconds",
    ),
    SettingDef(
        "scanner.follow_symlinks",
        "Follow symlinks",
        "bool",
        False,
        "scanner",
        "Leave off unless you deliberately use symlinked footage directories.",
    ),
    SettingDef(
        "scanner.fingerprint_bytes",
        "Fingerprint sample size",
        "int",
        1048576,
        "scanner",
        "Bytes read from the head, middle and tail of a file to fingerprint it. Full-file "
        "hashing of a multi-terabyte library every scan is never done.",
        minimum=65536,
        maximum=16777216,
        unit="bytes",
    ),
    # ------------------------------------------------------------- processing
    SettingDef(
        "processing.max_workers",
        "Maximum concurrent processing jobs",
        "int",
        2,
        "processing",
        "How many recordings are analysed at once.",
        minimum=1,
        maximum=16,
    ),
    SettingDef(
        "processing.cpu_assist_workers",
        "CPU assist workers",
        "int",
        0,
        "processing",
        "Also analyse this many recordings at once on the CPU, in a worker process of its "
        "own beside the iGPU's, using the same detection model. 0 turns it off. Detection "
        "waits on the iGPU's single inference lane, so this can nearly double throughput "
        "while the CPU is otherwise idle; it also draws more power and heat, and the CPU "
        "shares its power budget with the iGPU. Compare the Queue page's speeds with it on "
        "and off. Applies to the default process layout (DASHCAM_ROLE=web).",
        minimum=0,
        maximum=4,
    ),
    SettingDef(
        "processing.prioritize_footage_backup",
        "Prioritise footage backup",
        "bool",
        True,
        "processing",
        "Let active analysis jobs finish and wait to start new jobs while footage is copying. "
        "Processing resumes automatically after the transfer.",
    ),
    SettingDef(
        "processing.hardware_acceleration",
        "Use hardware video decoding",
        "bool",
        True,
        "processing",
        "Allow GPU video decoding when available. Falls back to software decoding when "
        "unavailable or when GPU inference needs exclusive access. AI inference is "
        "configured separately using the AI inference device setting.",
    ),
    SettingDef(
        "processing.decoder_preference",
        "Decoder",
        "select",
        "auto",
        "processing",
        "Which decode path to prefer.",
        choices=(
            ("auto", "Auto-detect"),
            ("vaapi", "VAAPI (iGPU)"),
            ("qsv", "Intel QuickSync"),
            ("cpu", "CPU (software)"),
        ),
    ),
    SettingDef(
        "processing.inference_device",
        "AI inference device",
        "select",
        "auto",
        "processing",
        "OpenVINO device for detection and OCR.",
        choices=(("auto", "Auto-detect"), ("GPU", "iGPU"), ("CPU", "CPU"), ("NPU", "NPU")),
    ),
    SettingDef(
        "processing.detection_enabled",
        "Detect objects",
        "bool",
        True,
        "processing",
        "Detect vehicles, pedestrians and cyclists.",
    ),
    SettingDef(
        "processing.detection_model",
        "Detection model",
        "select",
        "rfdetr-nano",
        "processing",
        "Model used for road-object detection.",
        choices=(
            ("rfdetr-nano", "RF-DETR nano (fast)"),
            ("rfdetr-small", "RF-DETR small (balanced)"),
            ("rfdetr-medium", "RF-DETR medium (accurate)"),
        ),
        requires="processing.detection_enabled",
    ),
    SettingDef(
        "processing.detection_confidence",
        "Detection confidence threshold",
        "float",
        0.35,
        "processing",
        "Detections below this score are discarded.",
        minimum=0.05,
        maximum=0.95,
        requires="processing.detection_enabled",
    ),
    SettingDef(
        "processing.frame_sample_fps",
        "Detection sampling rate",
        "float",
        4.0,
        "processing",
        "Frames per second analysed for object detection. Tracking fills the gaps, so this "
        "does not need to match the source frame rate.",
        minimum=0.5,
        maximum=30.0,
        unit="fps",
        requires="processing.detection_enabled",
    ),
    SettingDef(
        "processing.motion_gating",
        "Skip inference on unchanged frames",
        "bool",
        True,
        "processing",
        "When a sampled frame is all but identical to the last one actually analysed, "
        "re-use that frame's detections instead of running the model again. A parked or "
        "empty clip -- around a third of the footage -- then costs a handful of inferences "
        "instead of hundreds. Safety is preserved: anything that enters the frame changes "
        "the picture and is detected normally, and a car already in view keeps its track "
        "for the whole clip. The overlay clock is excluded from the comparison so its "
        "once-a-second tick never counts as movement.",
        requires="processing.detection_enabled",
    ),
    SettingDef(
        "processing.detection_classes",
        "Detected classes",
        "string",
        "car,truck,bus,motorcycle,bicycle,person",
        "processing",
        "Comma-separated COCO class names to keep.",
        requires="processing.detection_enabled",
    ),
    SettingDef(
        "processing.track_min_frames",
        "Minimum frames per track",
        "int",
        2,
        "processing",
        "Tracks seen in fewer frames than this are discarded as noise.",
        minimum=1,
        maximum=30,
    ),
    SettingDef(
        "processing.process_rear_camera",
        "Analyse rear camera",
        "bool",
        True,
        "processing",
        "Run object and plate detection on rear-facing recordings as well as front.",
    ),
    SettingDef(
        "processing.retry_max_attempts",
        "Retry attempts",
        "int",
        3,
        "processing",
        "How many times a transiently failing recording is retried before giving up.",
        minimum=0,
        maximum=10,
    ),
    # --------------------------------------------------------------- events
    SettingDef(
        "events.detect_harsh_braking",
        "Detect harsh braking",
        "bool",
        False,
        "events",
        "Mark clips where decoded speed drops unusually quickly. Marked events are kept "
        "when the retention setting to keep events is enabled.",
    ),
    SettingDef(
        "events.harsh_braking_kmh_s",
        "Harsh braking threshold",
        "float",
        10.0,
        "events",
        "Speed reduction per second that marks a harsh-braking event.",
        minimum=3.0,
        maximum=30.0,
        unit="km/h/s",
        requires="events.detect_harsh_braking",
    ),
    # -------------------------------------------------------------- telemetry
    SettingDef(
        "telemetry.enabled",
        "Extract telemetry",
        "bool",
        True,
        "telemetry",
        "Read the burned-in date, GPS and speed overlay. This footage carries no telemetry "
        "metadata, so this OCR pass is the only source of GPS.",
    ),
    SettingDef(
        "telemetry.sample_fps",
        "Telemetry sampling rate",
        "float",
        1.0,
        "telemetry",
        "Stored telemetry points per second. The reader checks multiple candidate frames "
        "inside each interval and keeps the best independently parsed fields.",
        minimum=0.1,
        maximum=5.0,
        unit="fps",
        requires="telemetry.enabled",
    ),
    SettingDef(
        "telemetry.min_confidence",
        "Minimum OCR confidence",
        "float",
        0.6,
        "telemetry",
        "Values below this confidence are retained for diagnostics but are not trusted as "
        "direct telemetry.",
        minimum=0.0,
        maximum=1.0,
        requires="telemetry.enabled",
    ),
    SettingDef(
        "telemetry.max_speed_kmh",
        "Implausible speed cutoff",
        "float",
        300.0,
        "telemetry",
        "Readings above this are treated as OCR errors and dropped.",
        minimum=50.0,
        maximum=999.0,
        unit="km/h",
    ),
    SettingDef(
        "telemetry.min_move_metres",
        "Movement threshold",
        "float",
        12.0,
        "telemetry",
        "GPS is quantised to about 11 m, so movement below this is treated as jitter and "
        "excluded from distance totals.",
        minimum=0.0,
        maximum=100.0,
        unit="m",
    ),
    SettingDef(
        "telemetry.max_fix_age_s",
        "Maximum GPS age for a sighting",
        "float",
        3.0,
        "telemetry",
        "How far in time a GPS reading may sit from a detection and still be used as its "
        "location. The overlay updates every second, so this only ever bites when the "
        "camera had lost its lock — and then the last known position is not where the "
        "vehicle was. Sightings beyond this are recorded with no location rather than a "
        "wrong one.",
        minimum=0.5,
        maximum=120.0,
        unit="seconds",
    ),
    SettingDef(
        "telemetry.max_interpolation_gap_s",
        "Maximum gap to interpolate across",
        "float",
        15.0,
        "telemetry",
        "When overlay OCR misses positions between two trustworthy GPS readings closer "
        "together than this, route samples and detections are interpolated between them. "
        "Explicit camera no-fix readings are never filled, and wider gaps stay unlocated.",
        minimum=0.0,
        maximum=300.0,
        unit="seconds",
    ),
    # ----------------------------------------------------------------- plates
    SettingDef(
        "plates.enabled",
        "Detect licence plates",
        "bool",
        True,
        "plates",
        "Find and read licence plates on detected vehicles.",
    ),
    SettingDef(
        "plates.auto_revalidate",
        "Automatically revalidate outdated plates",
        "bool",
        True,
        "plates",
        "After updates or plate-profile changes, check saved results and queue affected "
        "footage for plate reprocessing in the background. Failed attempts remain visible.",
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.detection_confidence",
        "Plate detection threshold",
        "float",
        0.4,
        "plates",
        "Minimum score for a plate bounding box.",
        minimum=0.05,
        maximum=0.95,
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.min_store_confidence",
        "Minimum confidence to store",
        "float",
        0.3,
        "plates",
        "Readings below this are never stored. Additional evidence gates apply: named "
        "single-frame reads need 0.92, named repeated reads 0.80, and generic formats "
        "need two distinct frames at 0.90 or above.",
        minimum=0.0,
        maximum=1.0,
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.store_unmatched",
        "Keep readings that match no plate format",
        "bool",
        False,
        "plates",
        "Off by default. Confidence says how sure the recogniser is that it read the "
        "characters correctly, not that what it read is a registration -- so a door "
        "decal, a tailgate badge and a road sign all became plates at high confidence. "
        "Turn this on to keep them anyway, for example if your plates are personalised "
        "and fit none of the known Australian formats.",
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.region",
        "Plate region",
        "select",
        "AU",
        "plates",
        "Normalisation rules applied to OCR output. Raw OCR is always kept regardless.",
        choices=(
            ("AU", "Australia (all states)"),
            ("AU-SA", "Prefer South Australia (keep interstate plates)"),
            ("none", "No regional normalisation"),
        ),
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.max_ocr_per_track",
        "Maximum distinct frames per vehicle",
        "int",
        5,
        "plates",
        "Inspect this many different source frames per vehicle, at least half a second "
        "apart. Up to two plate boxes per frame are read in both orientations; only "
        "different timestamps count towards confirmation.",
        minimum=1,
        maximum=30,
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.save_crops",
        "Save plate crops",
        "bool",
        True,
        "plates",
        "Store a tight plate crop and a wider vehicle crop for each observation.",
        requires="plates.enabled",
    ),
    SettingDef(
        "plates.min_plate_width",
        "Minimum plate width",
        "int",
        48,
        "plates",
        "Plates narrower than this in pixels are too small to read reliably.",
        minimum=16,
        maximum=400,
        unit="px",
        requires="plates.enabled",
    ),
    # --------------------------------------------------------------- journeys
    SettingDef(
        "journeys.enabled",
        "Group recordings into journeys",
        "bool",
        True,
        "journeys",
        "Cluster consecutive recordings into drives.",
    ),
    SettingDef(
        "journeys.gap_minutes",
        "Journey gap threshold",
        "float",
        1.0,
        "journeys",
        "A gap longer than this with neither camera recording starts a new journey. "
        "The default is one minute; a gap of exactly one minute stays in the same journey.",
        minimum=0.5,
        maximum=180.0,
        unit="minutes",
        requires="journeys.enabled",
    ),
    SettingDef(
        "journeys.min_recordings",
        "Minimum recordings per journey",
        "int",
        1,
        "journeys",
        "Journeys with fewer recordings than this are not created.",
        minimum=1,
        maximum=50,
        requires="journeys.enabled",
    ),
    SettingDef(
        "journeys.use_gps_continuity",
        "Use GPS continuity",
        "bool",
        True,
        "journeys",
        "Also split a journey when consecutive recordings are implausibly far apart.",
        requires="journeys.enabled",
    ),
    SettingDef(
        "journeys.max_jump_km",
        "Maximum positional jump",
        "float",
        5.0,
        "journeys",
        "A larger gap between the end of one recording and the start of the next splits "
        "the journey.",
        minimum=0.1,
        maximum=500.0,
        unit="km",
        requires="journeys.use_gps_continuity",
    ),
    SettingDef(
        "journeys.min_avg_speed_kmh",
        "Minimum average speed for a drive",
        "float",
        5.0,
        "journeys",
        "A journey whose average speed never reached this was a parked session rather "
        "than a drive, and is hidden from the journeys list and the dashboard. Clustering "
        "groups recordings by time and place, and a parked car goes on recording, so "
        "leaving the car anywhere for an afternoon produces one of these: hours of "
        "footage and a few tens of metres of travel. Set to 0 to stop testing the average.",
        minimum=0.0,
        maximum=100.0,
        unit="km/h",
        requires="journeys.enabled",
    ),
    SettingDef(
        "journeys.min_top_speed_kmh",
        "Minimum top speed for a drive",
        "float",
        10.0,
        "journeys",
        "The second half of the same test, and both have to be met. The average alone "
        "would keep a slow crawl around a car park; the top speed alone would keep an hour "
        "of idling broken by one reversing manoeuvre. A journey whose speed was never "
        "established at all fails the test and is hidden, but is never deleted for it -- "
        "see the storage rule. Set to 0 to stop testing the top speed.",
        minimum=0.0,
        maximum=200.0,
        unit="km/h",
        requires="journeys.enabled",
    ),
    # ---------------------------------------------------------------- storage
    SettingDef(
        "storage.hevc_enabled",
        "Replace analysed H.264 footage with verified H.265",
        "bool",
        False,
        "storage",
        "Applies to existing and future completed MPEG-TS clips while analysis and backup are idle. "
        "Compression is lossy. After verification the original is permanently replaced, even if "
        "retention deletion is off. Protected and event clips are excluded. Turn off to stop.",
        dangerous=True,
    ),
    SettingDef(
        "storage.hevc_intel",
        "Use the idle Intel GPU for H.265 encoding",
        "bool",
        True,
        "storage",
        "Use Intel VAAPI while analysis is idle. Turn off to use CPU x265. "
        "The archive always decodes the camera video on the CPU. "
        "This option does not change analysis or playback settings.",
        requires="storage.hevc_enabled",
    ),
    SettingDef(
        "storage.hevc_parallel",
        "Convert two clips at a time with Intel",
        "bool",
        True,
        "storage",
        "While analysis and backups are idle, try up to two clips at once with Intel’s "
        "low-power encoder. Clips that miss the quality or size target get a second try "
        "with the standard encoder. Turn off to process one clip at a time.",
        requires="storage.hevc_intel",
    ),
    SettingDef(
        "storage.hevc_cpu_retry",
        "Retry skipped front clips with CPU x265",
        "bool",
        False,
        "storage",
        "Give unchanged front-camera clips that missed the 10% savings target one more "
        "try while analysis and backups are idle. One CPU worker runs alongside Intel. "
        "It pauses at 87°C and resumes at 82°C or cooler. A CPU package sensor is required. "
        "Passing the same size and quality checks permanently replaces the original "
        "with a lossy H.265 copy. Protected and event clips remain excluded.",
        requires="storage.hevc_enabled",
    ),
    SettingDef(
        "storage.max_footage_gb",
        "Maximum dashcam footage",
        "int",
        150,
        "storage",
        "Total size allowed in the footage directory before cleanup applies.",
        minimum=1,
        maximum=1048576,
        unit="GB",
    ),
    SettingDef(
        "storage.delete_oldest",
        "Delete oldest footage when limit exceeded",
        "bool",
        True,
        "storage",
        "Whether the retention plan proposes deleting the oldest eligible footage. Nothing "
        "is deleted unless deletion is separately enabled below.",
    ),
    SettingDef(
        "storage.enable_deletion",
        "Actually delete files",
        "bool",
        False,
        "storage",
        "Off by default: retention reports what it would remove without touching anything. "
        "Turning this on still requires the footage directory to be mounted writable.",
        dangerous=True,
    ),
    SettingDef(
        "storage.min_age_days",
        "Minimum footage age before deletion",
        "int",
        0,
        "storage",
        "Recordings younger than this are never eligible.",
        minimum=0,
        maximum=3650,
        unit="days",
    ),
    SettingDef(
        "storage.keep_with_detections",
        "Keep recordings containing detections",
        "bool",
        False,
        "storage",
        "Exempt any recording with a detected vehicle or plate.",
    ),
    SettingDef(
        "storage.keep_events",
        "Keep event/emergency recordings",
        "bool",
        True,
        "storage",
        "Exempt recordings flagged as events. This dashcam does not mark events itself, so "
        "this applies only to recordings flagged by the harsh-braking heuristic or by hand.",
    ),
    SettingDef(
        "storage.delete_idle",
        "Automatically delete static, empty clips",
        "bool",
        True,
        "storage",
        "The 'sitting on the desk' footage: a clip where, the whole way through, the car "
        "did not move, went nowhere, and nothing was detected. It holds no information, so "
        "it is removed. Speed is read off the overlay, so this works even with no GPS. "
        "Unlike the size-based cleanup this does not wait on 'Actually delete files' — it "
        "acts on its own, because it only ever touches a clip it has proven worthless: "
        "analysed (both telemetry and detection done), top speed below the threshold below, "
        "no distance covered, no vehicle or plate seen, and not protected or an event. The "
        "footage folder must still be writable, and a run that would suddenly remove more "
        "than the single-run safety fraction blocks instead. Turn this off to keep every "
        "clip regardless.",
        requires="storage.cleanup_enabled",
        dangerous=True,
    ),
    SettingDef(
        "storage.idle_speed_kmh",
        "Speed below which a clip counts as not moving",
        "float",
        3.0,
        "storage",
        "A clip counts as static only if its top speed, read from the overlay, never "
        "reached this. A few km/h of slack absorbs the odd misread digit and GPS creep, so "
        "only genuinely-still footage qualifies.",
        minimum=0.0,
        maximum=30.0,
        unit="km/h",
        requires="storage.delete_idle",
    ),
    SettingDef(
        "storage.delete_parked_journeys",
        "Automatically delete footage from parked sessions",
        "bool",
        True,
        "storage",
        "Removes the footage behind journeys that never became drives -- the same ones "
        "the two speed thresholds under Journeys hide. This goes further than the "
        "static-clip rule above, and deliberately: it deletes clips that *did* see cars, "
        "because a car parked on a street watches traffic all day and the static rule "
        "spares every second of it. That is the footage that fills the disk. "
        "It reuses those thresholds rather than having its own, so the list and the disk "
        "agree about what a drive is -- which does mean raising them to hide more also "
        "deletes more. Positive evidence is required either way: a journey has to have "
        "recorded a speed and had it come out too low, so one whose speed was never read "
        "is hidden but kept. Every other guard still applies -- protected and event clips "
        "are never touched, every recording in the journey must be fully analysed with "
        "nothing queued against it, the footage folder must be writable, and a run that "
        "would remove more than the single-run safety fraction blocks instead.",
        requires="storage.cleanup_enabled",
        dangerous=True,
    ),
    SettingDef(
        "storage.cleanup_enabled",
        "Run cleanup automatically",
        "bool",
        True,
        "storage",
        "Evaluate retention on a schedule. In report-only mode this just refreshes the plan.",
    ),
    SettingDef(
        "storage.cleanup_interval_minutes",
        "Cleanup interval",
        "int",
        360,
        "storage",
        "Minutes between automatic retention evaluations.",
        minimum=5,
        maximum=10080,
        unit="minutes",
        requires="storage.cleanup_enabled",
    ),
    SettingDef(
        "storage.min_expected_files",
        "Safety: minimum expected files",
        "int",
        5,
        "storage",
        "If the footage directory contains fewer files than this, retention refuses to run. "
        "This is what stops an unmounted or empty share from being read as permission to "
        "delete everything.",
        minimum=1,
        maximum=100000,
    ),
    SettingDef(
        "storage.require_mountpoint",
        "Safety: require a real mount",
        "bool",
        True,
        "storage",
        "Refuse retention unless the footage directory is a mount point distinct from its "
        "parent filesystem.",
    ),
    SettingDef(
        "storage.max_delete_fraction",
        "Safety: maximum deleted per run",
        "float",
        0.25,
        "storage",
        "Refuse any plan that would remove more than this fraction of indexed footage in a "
        "single run.",
        minimum=0.01,
        maximum=1.0,
    ),
    # ------------------------------------------------------------------- maps
    SettingDef(
        "maps.tile_url",
        "Map tile URL",
        "string",
        "https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
        "maps",
        "Leaflet tile template. Defaults to OpenStreetMap, which needs no API key.",
    ),
    SettingDef(
        "maps.attribution",
        "Map attribution",
        "string",
        "&copy; OpenStreetMap contributors",
        "maps",
        "Attribution text shown on the map. Keep this accurate for your tile provider.",
    ),
    SettingDef(
        "maps.max_zoom",
        "Maximum zoom",
        "int",
        19,
        "maps",
        "",
        minimum=1,
        maximum=22,
    ),
    SettingDef(
        "maps.route_simplify_m",
        "Route simplification",
        "float",
        5.0,
        "maps",
        "Douglas-Peucker tolerance when sending routes to the browser. Keeps long journeys "
        "responsive without visibly changing the line.",
        minimum=0.0,
        maximum=100.0,
        unit="m",
    ),
    # --------------------------------------------------------------- security
    SettingDef(
        "security.require_login",
        "Require sign-in",
        "bool",
        False,
        "security",
        "Ask for a username and password before anything is shown. Off by default, which "
        "is right for the trusted LAN this was built for and wrong the moment the app has "
        "a public hostname. Set the account below first — this cannot be switched on "
        "without one, because a deployment that demands a password nobody holds is one "
        "nobody can open.",
    ),
    SettingDef(
        "security.remember_days",
        "Stay signed in for",
        "int",
        30,
        "security",
        "How long a browser that ticked “Stay signed in” keeps its session. Sessions "
        "without it last twelve hours and end when the browser closes. Changing this "
        "affects sessions created afterwards; sign the existing ones out below to apply "
        "it now.",
        minimum=1,
        maximum=365,
        unit="days",
        requires="security.require_login",
    ),
    SettingDef(
        "security.api_key",
        "API key",
        "string",
        "",
        "security",
        "A standing key that stands in for the username and password, for callers that "
        "cannot be asked to type them. The dashcam's own screen is the reason it exists: "
        "when a transfer starts the car is sent to this app's Backup page, and there is "
        "nobody in the driver's seat to sign in — the key rides along in that address and "
        "is swapped for a cookie the moment it arrives, so it does not stay in the car's "
        "browser history. Scripts can send it as an X-API-Key header instead. "
        "Blank switches it off, and blanking it is how you revoke one. "
        "Treat it as the password: it reaches everything the account reaches, so anyone "
        "holding it can read your footage and change these settings. At least 24 "
        "characters; use the Generate button rather than inventing one.",
        requires="security.require_login",
    ),
    # --------------------------------------------------------------- advanced
    SettingDef(
        "advanced.log_level",
        "Log level",
        "select",
        "INFO",
        "advanced",
        "How much detail reaches the container log and the Activity logs page. Debug is "
        "verbose — per-frame decisions and every stage's timings — and is meant for working "
        "out why one recording behaved oddly, not for leaving on.",
        choices=(("DEBUG", "Debug"), ("INFO", "Info"), ("WARNING", "Warning"), ("ERROR", "Error")),
    ),
    SettingDef(
        "advanced.log_retention_days",
        "Log retention",
        "int",
        30,
        "advanced",
        "Application log entries older than this are pruned.",
        minimum=1,
        maximum=365,
        unit="days",
    ),
    SettingDef(
        "advanced.job_history_days",
        "Job history retention",
        "int",
        90,
        "advanced",
        "Finished, failed and cancelled processing jobs older than this are removed "
        "from the database together with their log lines.",
        minimum=7,
        maximum=3650,
        unit="days",
    ),
    SettingDef(
        "advanced.keep_sparse_detections",
        "Store per-frame detections",
        "bool",
        True,
        "advanced",
        "Keep sampled per-frame detection rows to drive the recording timeline. Tracks are "
        "always kept regardless. Plate analysis also retains a bounded set of source "
        "coordinates when this is off, so later plate repair remains possible.",
    ),
    SettingDef(
        "advanced.detection_store_stride",
        "Detection storage stride",
        "int",
        4,
        "advanced",
        "Store one in N sampled detections per track. Higher values save space.",
        minimum=1,
        maximum=100,
        requires="advanced.keep_sparse_detections",
    ),
    SettingDef(
        "advanced.motion_gate_min_change",
        "Motion gate sensitivity",
        "float",
        0.02,
        "advanced",
        "How much of the frame must change before it is re-inferred rather than gated. A "
        "frame is gated when fewer than this fraction of its (downscaled, overlay-masked) "
        "cells moved since the last analysed frame. Lower is more cautious -- more frames "
        "reach the model; 0 disables gating as surely as the switch does. The default of "
        "0.02 sits well above sensor noise and compression on a still scene and far below "
        "anything a real object entering the frame produces.",
        minimum=0.0,
        maximum=0.5,
        requires="processing.motion_gating",
    ),
    SettingDef(
        "advanced.ffmpeg_threads",
        "FFmpeg threads",
        "int",
        0,
        "advanced",
        "Threads available to each processing job for FFmpeg, OpenCV and CPU inference. "
        "0 automatically shares CPU capacity between workers, capped at four threads per job.",
        minimum=0,
        maximum=64,
    ),
    SettingDef(
        "advanced.job_heartbeat_timeout_s",
        "Job heartbeat timeout",
        "int",
        300,
        "advanced",
        "A running job whose worker stops reporting for this long is reclaimed.",
        minimum=30,
        maximum=7200,
        unit="seconds",
    ),
    # ---------------------------------------------------------------- ingest
    SettingDef(
        "ingest.enabled",
        "Pull footage from the head unit",
        "bool",
        False,
        "ingest",
        "Watch for the dashcam's head unit on the network and copy new recordings into the "
        "footage directory automatically. The footage directory must be mounted "
        "read-write for this.",
    ),
    SettingDef(
        "ingest.unit_adb_address",
        "Head unit address",
        "string",
        "192.168.1.122:5555",
        "ingest",
        "host:port of the head unit's ADB service. Used only as a control channel — to ask "
        "what is on the card and to start the transfer. The recordings themselves travel "
        "over their own socket, which is roughly three times faster.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.data_port",
        "Transfer port",
        "int",
        9000,
        "ingest",
        "Port the head unit listens on for the bulk transfer. The app connects out to it; "
        "nothing needs to be opened on this side.",
        minimum=1024,
        maximum=65535,
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.source_path_override",
        "Card path override",
        "string",
        "",
        "ingest",
        "Leave blank to find the card automatically. The TF card's volume id changes every "
        "time it is reformatted, so /storage/Tfcard/DCIM/Video is tried first because the "
        "platform recreates that symlink at every mount.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.poll_interval_s",
        "Presence check interval",
        "int",
        2,
        "ingest",
        "How often to look for the head unit. The unit has no battery, so it is only on the "
        "network while the engine is running — often only a minute or two, and seconds spent "
        "not noticing it are footage left on the card. A check costs one connection attempt "
        "that fails immediately when the car is out, so checking often is cheap.",
        minimum=1,
        maximum=300,
        unit="seconds",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.listen_timeout_s",
        "Transfer timeout",
        "int",
        180,
        "ingest",
        "How long the head unit keeps serving before giving up, so a window that closes "
        "mid-transfer cannot leave a listener holding the port.",
        minimum=30,
        maximum=3600,
        unit="seconds",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.skip_active_seconds",
        "Ignore recordings newer than",
        "int",
        15,
        "ingest",
        "Both cameras write continuously while the car runs. The newest segment of each is "
        "open in the recorder, and copying it would produce a truncated file that looks "
        "complete.",
        minimum=5,
        maximum=600,
        unit="seconds",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.camera_filter",
        "Cameras to copy",
        "select",
        "both",
        "ingest",
        "Copying only the road-facing lens halves the data if the interior camera is not wanted.",
        choices=(("both", "Both cameras"), ("camera_0", "Front only"), ("camera_1", "Rear only")),
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.transfer_order",
        "Copy order",
        "select",
        "oldest_first",
        "ingest",
        "Oldest first keeps the library contiguous. Newest first favours today's recordings "
        "when the backlog exceeds one backup window. Choose Incidents and recent clips to "
        "copy locked recordings first. Within each directory, this option keeps front and "
        "rear clips together and takes the oldest pair or single clip after three recent ones.",
        choices=(
            ("oldest_first", "Oldest first"),
            ("newest_first", "Newest first"),
            ("incidents_recent", "Incidents and recent clips"),
        ),
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.show_on_unit",
        "Show the backup page on the dashcam screen",
        "bool",
        False,
        "ingest",
        "Opens this app's Backup page on the head unit's own screen when a transfer starts, "
        "so the car shows what is being copied. Nothing is installed for it. The address is "
        "worked out on its own — whatever you open this dashboard on is what the car is sent "
        "to — so there is normally nothing to configure. It only fires when there is "
        "something to copy, and the screen is handed back to CarPlay when the copy finishes "
        "unless you turn that off below. Worth knowing that a transfer can begin while you "
        "are still manoeuvring, so this can take the screen over mid-park.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.hold_page_foreground",
        "Keep the backup page in front while copying",
        "bool",
        True,
        "ingest",
        "The head unit's own CarPlay app raises its dashboard over the backup page part-way "
        "through a transfer, and nothing else puts ours back while the copy runs — observed "
        "live. With this on, the page is checked every few seconds for as long as the copy "
        "runs and raised back in front if something covered it, without reloading it. It "
        "stops the instant the transfer ends, and CarPlay is then given the screen back, so "
        "it never competes with you while driving.",
        requires="ingest.show_on_unit",
    ),
    SettingDef(
        "ingest.carplay_timing",
        "Sample CarPlay frame timing on the unit",
        "bool",
        True,
        "ingest",
        "Runs a small sampler on the head unit that, while a phone is attached to CarPlay, "
        "reads the timing of the CarPlay video surface every few seconds along with load, "
        "temperature, Zlink's CPU and the hotspot's bitrate. The lines come home with the "
        "unit log and show under Logs → CarPlay timing. Passive observations stay enabled "
        "independently of heavy codec tracing, which is off unless explicitly requested "
        "for a short diagnostic window on the Logs page. GPS context can continue while "
        "the sampler is alive even without an attached phone.",
        requires="ingest.unit_logs",
    ),
    SettingDef(
        "ingest.carplay_timing_interval_s",
        "Seconds between CarPlay timing samples",
        "int",
        15,
        "ingest",
        "Shorter catches brief stalls; longer costs the unit less. Fifteen seconds resolves "
        "a drive minute by minute.",
        minimum=5,
        maximum=120,
        unit="s",
        requires="ingest.carplay_timing",
    ),
    SettingDef(
        "telemetry.camera_gps_warned",
        "Drives already reported for a frozen camera GPS stamp",
        "string",
        "",
        "telemetry",
        "Managed by the camera GPS check, so each frozen drive is logged once rather than "
        "again after every restart. Holds only the last week's drives.",
        read_only=True,
        hidden=True,
    ),
    SettingDef(
        "ingest.carplay_codec_trace_until_unix_s",
        "CarPlay codec trace deadline",
        "int",
        0,
        "ingest",
        "Managed by the time-limited codec diagnostics control on Logs → CarPlay timing.",
        minimum=0,
        maximum=253402300799,
        read_only=True,
        hidden=True,
    ),
    SettingDef(
        "ingest.unit_display_url",
        "Dashcam screen address",
        "string",
        "",
        "ingest",
        "Leave blank. The address is normally learned from however you open this dashboard, "
        "which is by definition one that works on this network. Fill it in only if the car "
        "needs a different one — behind a reverse proxy whose hostname the head unit cannot "
        "resolve, for instance. Example: http://192.168.1.16:8199/backup.",
        requires="ingest.show_on_unit",
    ),
    SettingDef(
        "ingest.learned_origin",
        "Address the car will be sent to",
        "string",
        "",
        "ingest",
        "Worked out on its own from however this dashboard was last opened, and kept so it "
        "survives a restart — the car usually arrives long before anybody next opens the "
        "app, and before this was stored those transfers ran with nothing on the screen. "
        "Shown here so you can see where the car is actually being pointed. Overridden by "
        "the address above if you set one.",
        read_only=True,
        requires="ingest.show_on_unit",
    ),
    SettingDef(
        "ingest.include_locked",
        "Also copy protected recordings",
        "bool",
        True,
        "ingest",
        "The camera moves a clip you protect into its own folder on the card, out of the "
        "ordinary listing — so without this, the one recording you deliberately marked as "
        "worth keeping is the one recording that never gets backed up. On by default. "
        "Turn it off only if you want protected clips left on the card.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.skip_parked_footage",
        "Leave verified quiet parked recordings on the camera",
        "bool",
        False,
        "ingest",
        "Requires the camera's matching visual-quiet policy to be enabled too. Only closed, "
        "stable, unprotected clips with complete ignition-off and visual-quiet evidence "
        "outside drive buffers are excluded from wireless backup. Detected scene activity, "
        "unknown evidence and protected recordings are still copied. This experimental "
        "scene-change check can miss small or distant activity. Excluded clips remain "
        "on the camera and are recorded separately from backed-up or processed footage.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.sweep_passes",
        "Re-check the card before finishing a backup",
        "int",
        2,
        "ingest",
        "The list of what to copy is drawn up the moment the car arrives, and the clip the "
        "camera is still writing at that moment — the last minute of the drive, the bit "
        "where you actually park — is skipped because it is not finished. By the time the "
        "transfer ends it has been closed for a while. This re-lists the card before the "
        "backup is called done and copies anything newly finished in the same run, while "
        "the radios are still quiet and the link is still good, up to this many times. It "
        "stops the first time it finds nothing new. 0 turns it off.",
        minimum=0,
        maximum=10,
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.rescue_partials",
        "Rescue recordings cut short by the engine stopping",
        "bool",
        True,
        "ingest",
        "When the engine stops mid-recording, the camera races the unit's three-second "
        "shutdown to finish the segment it is writing — and when it loses, the partial "
        "recording is stranded in a folder the camera never shows again, holding the most "
        "valuable footage there is: the last moments before the car shut off. It is still "
        "perfectly playable up to the cut. This finds those stranded partials, copies them "
        "over with the rest of the backup, and files them under the name the camera would "
        "have used. Only files provably abandoned are touched — non-empty, and minutes "
        "old — never the one being written right now.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.redrain_cooldown_s",
        "Pause between backups while the car stays parked",
        "int",
        60,
        "ingest",
        "After a backup that copied something, how long to wait before looking for more "
        "with the car still here. Each backup turns the unit's Bluetooth and hotspot off "
        "and back on, and going again the instant one finished had them flicking on and "
        "off, and the screen reloading, for as long as the card kept yielding footage. This "
        "leaves the radios on and the screen alone in between. 0 goes again immediately.",
        minimum=0,
        maximum=600,
        unit="s",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.max_backups_per_visit",
        "Backups per visit",
        "int",
        2,
        "ingest",
        "The poller normally makes up to two passes per visit so it can collect clips "
        "that finished recording during the first pass. With a limit of two or more, "
        "an interrupted copy can get one extra recovery attempt if files remain and "
        "at least three minutes of confirmed parked time are left before sleep. "
        "Set to 1 for one normal pass or 0 for no limit. Manual and ignition-off "
        "requests can start independently.",
        minimum=0,
        maximum=50,
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.min_uptime_s",
        "Only start a backup after the unit has been running for",
        "int",
        120,
        "ingest",
        "Waits until the head unit has been powered on for this long before an automatic "
        "backup begins, so footage is pulled when you arrive home rather than as you leave. "
        "The unit has no battery — it boots when the engine starts — so its running time is "
        "the length of the current drive: a car pulling back onto the driveway has been "
        "going for the whole trip, while one pulling off it has only just booted. A backup "
        "held for this reason shows on the Backup page and is re-checked every few seconds "
        "while the car is here, so a genuine arrival starts the moment the threshold is "
        "crossed. Set it above the longest your car idles on the driveway before setting "
        "off, and below your shortest trip; 0 turns the wait off. Manual backups ignore it.",
        minimum=0,
        maximum=3600,
        unit="s",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.only_when_parked",
        "Back up only after the ignition is off",
        "bool",
        True,
        "ingest",
        "A backup turns the unit's Bluetooth off and drops its hotspot to keep the radio "
        "clear — and wireless CarPlay runs over exactly that Bluetooth and that hotspot. "
        "Backing up while the car is in use disconnects CarPlay, and a run that starts as "
        "you arrive can tear the link down mid-handshake, so it never reconnects on its own. "
        "With this on, a backup starts on one condition only: the unit reports the "
        "ignition off. It then uses the unit's awake window. If the ignition state cannot "
        "be read, the backup holds and the Backup page says so, rather than guessing.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.quiet_radios",
        "Turn off Bluetooth and the hotspot while copying",
        "bool",
        False,
        "ingest",
        "Requires Bluetooth and the hotspot to be confirmed off before footage is copied, "
        "then restores each one to its previous state. If shutdown or safe recovery cannot "
        "be verified, footage waits and retries; it does not copy with the hotspot left on. "
        "The WiFi connection to your home network stays on. New shutdown attempts require "
        "more than one minute of verified sleep headroom. It also waits until "
        "the unit has been on the network for ten seconds, so a car that is only turning "
        "around keeps its phone connection. If the engine stops mid-transfer, a watchdog "
        "left on the unit turns Bluetooth back on by itself, and anything still off is "
        "restored the moment the unit is next seen. Bluetooth is turned off first on "
        "purpose: some units re-arm their hotspot within seconds while Bluetooth is on. "
        "If the unit refuses to stop its hotspot, the Backup page explains why copying "
        "is waiting.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.zlink_hotspot_rearm",
        "Restore the head unit hotspot after copying",
        "bool",
        False,
        "ingest",
        "For the cryptographically approved production Zlink and head-unit controller "
        "builds only. It lets a backup force the separate hotspot off when Android hides "
        "its password, then asks Android to restart the already-saved tethering profile; "
        "the password is never read, copied or reconstructed. Before either radio changes, "
        "the app protects this recovery choice on the unit and arms an independent deadline "
        "watchdog. Recovery stays pending until the same hotspot interface remains "
        "continuously visible through the final stability window. Other builds leave an "
        "unreadable hotspot on.",
        requires="ingest.quiet_radios",
    ),
    SettingDef(
        "ingest.unit_health_watch",
        "Watch the recorder while the car is away",
        "bool",
        True,
        "ingest",
        "Leaves a tiny watcher (a one-kilobyte shell script, not an app) running on the "
        "head unit that checks every twenty seconds that recordings are still being "
        "written, the card is still writable and not nearly full — the silent failures "
        "that otherwise show up as missing or glitchy footage days later. It keeps "
        "watching after the car drives off, and whatever it saw is collected the next "
        "time the car appears: problems go to the log, the summary below, and the "
        "webhook if one is set. Nothing is installed — deleting two files from the "
        "unit's temp directory removes every trace.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.unit_health_fix",
        "Let the watcher remount a broken card by itself",
        "bool",
        True,
        "ingest",
        "When the watcher finds the card has flipped read-only or dropped its mount — the "
        "failures that silently stop recording — it remounts it in place (unmount, then "
        "mount, which makes Android run a filesystem check on the way back up) and the "
        "camera resumes on its own. It only ever acts on a card that is already broken, so "
        "a working recording is never disturbed, and it gives up after a few tries a drive "
        "because a card that will not come back is failing and wants replacing, not "
        "remounting in a loop. Every repair it makes is reported with the rest of the "
        "recorder health. Turn this off to have it only report the fault, not fix it.",
        requires="ingest.unit_health_watch",
    ),
    SettingDef(
        "ingest.unit_health",
        "What the recorder watcher last saw",
        "string",
        "",
        "ingest",
        "The verdict from the most recent collection: how much running time was watched, "
        "across how many trips, and anything that went wrong — the recorder stalling, the "
        "card flipping read-only, the recording folder disappearing, space running out. "
        "'The recorder looked healthy throughout' is the answer this should always give.",
        read_only=True,
        requires="ingest.unit_health_watch",
    ),
    SettingDef(
        "ingest.unit_logs",
        "Collect the head unit's own system log",
        "bool",
        True,
        "ingest",
        "The unit ships with Android logging switched off entirely, which is why the "
        "built-in recorder can fail without leaving anything to read. This turns it back "
        "on and carries home a filtered slice: the recorder's own per-camera frame rate, "
        "the watchdog, thermal warnings, and card errors from the kernel. The noisy "
        "camera-tuning tags are silenced on the unit before a line is written, so this "
        "costs about a megabyte an hour rather than the eighty an unfiltered capture "
        "would. Nothing is installed — deleting the log files from the unit's temp "
        "directory removes every trace.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.unit_log_silenced_tags",
        "Log tags to silence on the unit",
        "string",
        "",
        "ingest",
        "Comma-separated tags silenced at the log producer as well as the reader, so noise "
        "never crosses the link. Leave empty for the measured defaults, which silence "
        "the camera ISP tuning spam (ParamSet, isp_alg_fw) that is otherwise about "
        "four fifths of everything the unit logs. Add a tag here if your firmware is "
        "chatty somewhere else; entries with shell metacharacters are ignored.",
        requires="ingest.unit_logs",
    ),
    SettingDef(
        "ingest.unit_log_allowed_tags",
        "Log tags allowed to write on the unit",
        "string",
        "",
        "ingest",
        "Comma-separated tags raised to error level under the unit's own blanket log "
        "silence; every other tag is never written. Leave empty for the curated defaults "
        "(crash reporters, process killers, the thermal service, the recorder's liveness "
        "line, the CarPlay timing sampler). Measured on the unit: letting everything write "
        "cost the logger a quarter of a core that CarPlay needed.",
        requires="ingest.unit_logs",
    ),
    SettingDef(
        "ingest.unit_log_windowmanager_errors",
        "Collect verbose Android window errors",
        "bool",
        False,
        "ingest",
        "Diagnostic use only. This firmware can produce hundreds of repeated window "
        "errors per second, adding CPU and logging work. Leave off for normal driving; "
        "fatal window errors and essential crash, recorder and thermal logs remain enabled.",
        requires="ingest.unit_logs",
    ),
    SettingDef(
        "ingest.unit_log_status",
        "What the last unit log collection read",
        "string",
        "",
        "ingest",
        "How many lines came back from the unit the last time its log was read, and how "
        "many of those were new. Repeated reads while the car is parked are expected to "
        "be mostly duplicates — the capture is only cleared when the car arrives.",
        read_only=True,
        requires="ingest.unit_logs",
    ),
    SettingDef(
        "ingest.radios_pending_restore",
        "Radios awaiting restore",
        "string",
        "",
        "ingest",
        "Set while something the transfer turned off has not yet been confirmed back on, "
        "so a silent phone is never a mystery. Cleared the moment a restore succeeds — "
        "normally at the end of the same transfer, otherwise the next time the unit "
        "appears on the network.",
        read_only=True,
        requires="ingest.quiet_radios",
    ),
    SettingDef(
        "ingest.adb_root",
        "Let the app restart the dashcam's ADB as root",
        "bool",
        False,
        "ingest",
        "The app first asks Android's tethering service to stop the hotspot through the "
        "unrooted shell binder and verifies that the serving interface disappeared. That "
        "works on some production units. If the hotspot remains up, Android's WiFi "
        "fallback normally needs root; this runs 'adb root' once per transfer so that "
        "fallback can be tried. It works only on a debuggable build — most production "
        "builds refuse, and after a permanent refusal the app stops asking. Two things "
        "worth knowing before turning it on: the unit's ADB stays root until the engine "
        "stops (it reverts on its own at the next start, and nothing here puts it back "
        "sooner), and restarting ADB briefly drops the control channel. If it does not "
        "come back, that transfer window is lost and the next engine start fixes it. "
        "Whether your unit allows it is reported below.",
        dangerous=True,
        requires="ingest.quiet_radios",
    ),
    SettingDef(
        "ingest.adb_root_state",
        "Whether this unit allows ADB root",
        "string",
        "",
        "ingest",
        "What the head unit answered the last time it was asked to restart its ADB as "
        "root. A production build refuses permanently, and the app stops asking; that "
        "is a property of the unit's firmware and nothing here can change it.",
        read_only=True,
        requires="ingest.adb_root",
    ),
    SettingDef(
        "ingest.hotspot_refusal",
        "Why the hotspot could not be stopped",
        "string",
        "",
        "ingest",
        "The head unit's own words from the last time both supported stop paths left its "
        "hotspot serving. The app tries Android's unrooted tethering binder first, then "
        "the WiFi command as a fallback; that fallback commonly reports a "
        "SecurityException unless ADB is running as root. Turn the hotspot off on the "
        "unit itself if both paths are refused and the throughput matters. Cleared "
        "automatically if a verified stop succeeds.",
        read_only=True,
        requires="ingest.quiet_radios",
    ),
    SettingDef(
        "ingest.wifi_band",
        "WiFi band for transfers",
        "select",
        "any",
        "ingest",
        "The head unit's single-stream WiFi moves ~32 MB/s on 5 GHz and ~5 MB/s on "
        "2.4 GHz — and once it joins 2.4 it stays there, because Android does not roam "
        "off a link that still works. 'Prefer' notes the slow band in the log and copies "
        "anyway; 'Require' holds the transfer while the unit is on 2.4 GHz and re-checks "
        "every half minute for as long as the car is here, telling you on the Backup page "
        "whether 5 GHz is even in range from where you park. Under either 5 GHz setting the "
        "app also nudges the unit to re-evaluate its band (see the nudge setting below); it "
        "never switches WiFi off and on, because on a battery-less unit an engine stopping "
        "at the wrong instant would leave it disabled and unreachable for good. A 5 GHz-only "
        "SSID for the car is still the most certain fix.",
        choices=(
            ("any", "Copy on any band"),
            ("prefer_5ghz", "Prefer 5 GHz (warn, but copy)"),
            ("require_5ghz", "Require 5 GHz (hold until it connects on 5 GHz)"),
        ),
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.unifi_enabled",
        "Bounce the unit onto 5 GHz from the access point",
        "bool",
        False,
        "ingest",
        "Nothing on the head unit can change its Wi-Fi band — its firmware owns that choice "
        "and will not leave a working 2.4 GHz link even when the 5 GHz radio of the same "
        "access point is far stronger. The access point can: disconnecting the unit makes it "
        "re-associate from scratch and pick the strongest radio. With this on, a backup that "
        "finds the unit on 2.4 GHz asks your UniFi console to reconnect it once, waits a few "
        "seconds, and copies on whichever band returns. Some head units fail to reconnect; "
        "if that happens, this option is automatically switched off and the backup waits "
        "for the unit to rejoin Wi-Fi. Leave this off to preserve an existing connection. "
        "Needs the console address below and an API key saved from the Backup page.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.unifi_url",
        "UniFi console address",
        "string",
        "",
        "ingest",
        "Base address of the UniFi console, for example https://192.168.1.1 — the same one "
        "you open to manage the network. Leave the path off.",
        requires="ingest.unifi_enabled",
    ),
    SettingDef(
        "ingest.unifi_site",
        "UniFi site",
        "string",
        "default",
        "ingest",
        "The site the access point belongs to. Almost always 'default'.",
        requires="ingest.unifi_enabled",
    ),
    SettingDef(
        "ingest.unifi_verify_tls",
        "Verify the console's certificate",
        "bool",
        False,
        "ingest",
        "Off by default because a UniFi console presents a self-signed certificate for its "
        "LAN address. Turn it on only if you have installed a real certificate on it.",
        requires="ingest.unifi_enabled",
    ),
    SettingDef(
        "ingest.wifi_selection_nudge",
        "Nudge the unit toward 5 GHz",
        "bool",
        True,
        "ingest",
        "While a 5 GHz band setting is active, ask the unit each visit to stop treating a "
        "working 2.4 GHz link as reason not to look for something better. This turns off "
        "Android's network-selection 'sufficiency check' and keeps selection running while "
        "associated, so the throughput scorer can move the link to 5 GHz — and hold it "
        "there — on its own. It is a non-privileged command that never touches the WiFi "
        "on/off state, and it is re-applied every visit because the unit forgets it on each "
        "reboot. Turn it off to leave the unit's roaming behaviour exactly as the firmware "
        "ships it.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.manage_sleep_window",
        "Adaptive sleep policy (always on)",
        "bool",
        True,
        "ingest",
        "The head unit stays awake for a fixed countdown after the ignition goes off, and "
        "the WiFi stays up for all of it — so that countdown is the whole backup window. "
        "The OBD companion always widens it during backup or recovery and narrows it after "
        "completion. This safety contract cannot be disabled: Android's normal countdown "
        "remains the only path into sleep, so recording is never interrupted by a forced "
        "suspend. A unit parked away from home keeps the short value and sleeps promptly.",
        read_only=True,
    ),
    SettingDef(
        "ingest.sleep_window_s",
        "Backup awake time (fixed)",
        "int",
        INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
        "ingest",
        "Fixed at 1200 seconds (20 minutes) while WiFi backup or recovery is active. This "
        "must match the OBD companion's app-owned policy, so it is shown for audit but "
        "cannot be edited.",
        minimum=INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
        maximum=INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
        unit="seconds",
        read_only=True,
    ),
    SettingDef(
        "ingest.sleep_window_idle_s",
        "Idle awake time (fixed)",
        "int",
        INGEST_SLEEP_WINDOW_IDLE_SECONDS,
        "ingest",
        "Fixed at 300 seconds (5 minutes) after backup and radio recovery complete, or "
        "when the unit is away from home. This must match the OBD companion's app-owned "
        "policy, so it is shown for audit but cannot be edited.",
        minimum=INGEST_SLEEP_WINDOW_IDLE_SECONDS,
        maximum=INGEST_SLEEP_WINDOW_IDLE_SECONDS,
        unit="seconds",
        read_only=True,
    ),
    SettingDef(
        "ingest.sleep_after_backup",
        "Put the unit to sleep once the backup is done",
        "bool",
        True,
        "ingest",
        "The unit's sleep countdown is fixed when the ignition goes off, so after a backup "
        "that took five minutes it used to stay awake, and hot, for the rest of its twenty. "
        "With this on, once this visit's backups have copied everything, the ignition is "
        "off and Bluetooth and the hotspot are back on, the unit is sent to sleep through its "
        "own countdown-end path, never sooner than two and a half minutes after the ignition "
        "goes off so the drive's last minute is collected. Both radios have to be on first "
        "because the unit restores whatever they were at that moment when you next start "
        "the car. The camera stops recording the parked car then, as it does when the "
        "countdown ends. If the unit does not go to sleep, its own countdown carries on.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.repair_sleep_settings",
        "Repair the unit's sleep settings",
        "bool",
        True,
        "ingest",
        "Two settings on the unit decide whether switching the ignition off starts its "
        "20-minute sleep countdown or a 3-second shutdown. A restart with the ignition off "
        "has switched both off before, and the unit then showed a 3-second countdown at "
        "every key-off. With this on, whenever the unit is home, either one found switched "
        "off is switched back on. Nothing else on the unit is changed.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.delete_after_verify",
        "Delete from the card after copying",
        "bool",
        False,
        "ingest",
        "Off by default. New files are removed only after a complete, durable server copy. "
        "Older duplicates require a full content match first. Cleanup is bounded and "
        "defers when verification fails or the camera's remaining awake window is too short.",
        dangerous=True,
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.min_free_gb",
        "Keep this much free on the footage disk",
        "float",
        5.0,
        "ingest",
        "A run only copies as many recordings as fit above this reserve; the rest stay on "
        "the card as backlog until retention or an operator frees space. Filling the share "
        "to the last byte stalls the database, the playback cache and any other service on "
        "the same volume, and a copy that fails for space is a copy that gets retried on "
        "the next visit anyway. Zero disables the check.",
        minimum=0.0,
        maximum=2000.0,
        unit="GB",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.chunk_size",
        "Files per transfer connection",
        "int",
        INGEST_STREAM_FILES_DEFAULT,
        "ingest",
        "How many recordings to request on one connection. Larger groups avoid reconnecting "
        "as often. The server checks and files completed recordings while the stream continues.",
        minimum=1,
        maximum=50,
        unit="files",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.commit_queue_depth",
        "Finished batches that may await filing",
        "int",
        2,
        "ingest",
        "The server files completed recordings in the background. This limit makes the "
        "download wait if the footage disk falls behind. Card cleanup, when enabled, "
        "follows durable storage of each recording.",
        minimum=1,
        maximum=10,
        unit="chunks",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.hand_screen_back",
        "Return the dashcam screen to CarPlay afterwards",
        "bool",
        True,
        "ingest",
        "Puts the head unit's CarPlay app back in front when the copying is done. Closing the "
        "backup page was never the same as taking it off the screen, so the car was left "
        "showing a finished progress bar — and, the part that costs something, went to sleep "
        "that way. Observed live: while the browser holds the foreground the driver's phone "
        "does not pair, so the next drive starts without CarPlay even though Bluetooth and "
        "the hotspot were both restored correctly. Turn off only if you would rather the car "
        "kept showing the backup page.",
        requires="ingest.show_on_unit",
    ),
    SettingDef(
        "ingest.webhook_url",
        "Webhook URL",
        "string",
        "",
        "ingest",
        "Posted to when a transfer starts, finishes or fails. Blank disables it.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.mqtt_enabled",
        "Publish to MQTT",
        "bool",
        False,
        "ingest",
        "Publishes backup state to a standard MQTT broker.",
        requires="ingest.enabled",
    ),
    SettingDef(
        "ingest.mqtt_host",
        "MQTT host",
        "string",
        "",
        "ingest",
        "Broker hostname or address.",
        requires="ingest.mqtt_enabled",
    ),
    SettingDef(
        "ingest.mqtt_port",
        "MQTT port",
        "int",
        1883,
        "ingest",
        "Broker port.",
        minimum=1,
        maximum=65535,
        requires="ingest.mqtt_enabled",
    ),
    SettingDef(
        "ingest.mqtt_user",
        "MQTT username",
        "string",
        "",
        "ingest",
        "Leave blank for an anonymous broker.",
        requires="ingest.mqtt_enabled",
    ),
    SettingDef(
        "ingest.mqtt_pass",
        "MQTT password",
        "string",
        "",
        "ingest",
        "Leave blank for an anonymous broker.",
        requires="ingest.mqtt_enabled",
    ),
    SettingDef(
        "ingest.mqtt_base_topic",
        "MQTT base topic",
        "string",
        "dashcam/backup",
        "ingest",
        "State topics are published beneath this prefix.",
        requires="ingest.mqtt_enabled",
    ),
)


SETTINGS_BY_KEY: dict[str, SettingDef] = {s.key: s for s in SETTINGS}

DEFAULTS: dict[str, Any] = {s.key: s.default for s in SETTINGS}
