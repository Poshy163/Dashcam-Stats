"""Processing stages.

Each stage is independently re-runnable and owns exactly one ``StageState`` column, so
"reprocess telemetry only" never re-runs detection and reprocessing anything never
duplicates a row.

Cost discipline, which is what makes this viable over terabytes:

* telemetry decodes a thin overlay strip at 1 fps — the rate the overlay itself updates;
* detection samples a few frames a second and stores *tracks*, not frames;
* plate OCR runs on a handful of crops per tracked vehicle, never per frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import numpy as np
from sqlalchemy import delete, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.detector import Detection2D, ObjectDetector
from app.ai.normalise_au import normalise, patterns_for_region
from app.ai.plate_frames import (
    RECOGNITION_METHOD,
    VehicleView,
    sampling_rate,
    select_vehicle_views,
    temporal_vote,
)
from app.ai.plates import (
    PlateDetector,
    PlateOCR,
    PlateReading,
    crop_with_margin,
    plate_box_in_frame,
    select_ocr_candidates,
)
from app.ai.tracker import ByteTracker
from app.config import get_config
from app.core.logging import get_logger
from app.core.paths import (
    PathTraversalError,
    relative_to_media,
    resolve_footage_path,
    resolve_media_path,
)
from app.core.settings_service import get_settings_service
from app.db.models import (
    Camera,
    CameraRole,
    Detection,
    OsdProfile,
    Plate,
    PlateObservation,
    Recording,
    RecordingState,
    StageState,
    TelemetryPoint,
    TrackedObject,
    carry_probe_markers,
)
from app.db.retry import write_with_retry
from app.hardware.ffmpeg import (
    DecodeError,
    FFmpegError,
    ProbeError,
    extract_frame,
    intel_media_lock,
    is_empty_window,
    is_infrastructure_failure,
    iter_frames,
    probe,
)
from app.journeys.builder import JourneyBuilder
from app.osd import (
    FixTrack,
    GlyphTemplates,
    Located,
    OsdRegion,
    TelemetryExtractor,
    clock_is_plausible,
    expected_time_from_filename,
    is_valid_coordinate,
    missing_characters,
    select_training_set,
)
from app.osd.reasons import GpsQuality, GpsReason
from app.pipeline.plate_repair import stamp_validation, validation_key
from app.pipeline.revisions import INVALIDATED_REVISION
from app.pipeline.telemetry_quality import (
    mark_stale_paired_copies,
    quality_rollup,
    recover_from_paired_camera,
)
from app.pipeline.telemetry_repair import (
    COPY_PENDING,
    COPY_REQUESTED,
    SOURCE_PENDING,
    SOURCE_REQUESTED,
    finish_telemetry_review,
    review_request,
)


def _gps_quality_of(sample) -> str:
    """Which of the four states this sample's position is in.

    Derived from the statuses the extractor already sets rather than tracked separately,
    so there is one source of truth and no way for the column and the JSON to disagree.
    """
    if sample.has_fix:
        return str(
            GpsQuality.INTERPOLATED
            # `context_repaired` belongs here too, and its absence was the sharper of the
            # two mistakes: a latitude whose *sign* was guessed from the rest of the
            # recording was stored as fully valid -- more trusted than a straight line drawn
            # between two positions that were actually read -- and counted toward distance.
            # ``looks_like_sign_loss`` describes itself as "reported, never applied" for
            # exactly this reason.
            if sample.gps_source in {"interpolated", "paired_camera", "context_repaired"}
            else GpsQuality.VALID
        )
    if sample.gps_status == "no_fix":
        return str(GpsQuality.NO_FIX)
    return str(GpsQuality.REJECTED)


log = get_logger(__name__)

ProgressCallback = Callable[[str, float], None]

#: Learned overlay templates are shared across every recording and rarely change.
_templates_cache: GlyphTemplates | None = None

#: Serialises learning them. Declared here rather than beside ``_model_lock`` because the
#: cache it guards is declared here; the two locks are deliberately separate so a worker
#: waiting to compile a detection graph does not also block one waiting for templates.
_templates_lock = asyncio.Lock()

#: How far the overlay clock may sit from the filename before it is treated as a misread.
#: Generous enough to absorb a camera whose clock drifts by a few minutes, tight enough
#: that a mangled hour or day digit is caught.
_MAX_OSD_FILENAME_DRIFT_S = 15 * 60

#: Why no stage writes ``journey_id`` on the rows it inserts.
#:
#: It is a denormalised pointer, and ``JourneyBuilder._attach`` owns it: ``stage_summarise``
#: backfills it the moment the journey is known, and every ``refresh`` re-points it. Setting
#: it at insert time as well bought nothing and cost correctness, because the value came
#: from ``recording.journey_id`` -- a number read into memory when the job started and
#: **stale by the time the row is written**.
#:
#: A rebuild deletes every automatic journey and creates new ones. It runs on the
#: scheduler's thread while a worker is mid-recording, so the worker's in-memory
#: ``journey_id`` routinely names a journey that no longer exists. The insert then fails
#: with ``FOREIGN KEY constraint failed`` -- observed seven times on the live library, most
#: recently while this was being written, each one costing a full reprocess of the
#: recording.
#:
#: The general rule this is an instance of: a derived value should have exactly one writer.
#: Two writers means one of them is working from a copy, and the copy is always the one
#: that goes stale.
_JOURNEY_ID_IS_DERIVED = True


class StageError(RuntimeError):
    """A stage failed for this recording. Carries whether retrying could ever help.

    Three outcomes, not two. ``permanent`` means no attempt will ever succeed, so the
    recording leaves the queue. ``transient`` means the fault was contention rather than
    the recording -- a write lock held elsewhere -- so it is retried *without* spending an
    attempt, because four collisions with a busy database must not add up to a permanently
    failed recording. Neither set is the ordinary case: retry, and count it.
    """

    def __init__(self, message: str, *, permanent: bool = False, transient: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.transient = transient


@dataclass(slots=True)
class StageResult:
    name: str
    ok: bool
    detail: str | None = None
    stats: dict[str, object] | None = None
    #: The stage did not do its work, and the reason was a resource it could not reach
    #: rather than a decision the operator made.
    #:
    #: These are the same outcome to the stage -- it returns SKIPPED either way -- and the
    #: opposite thing to the *library*. A model that failed to compile, a set of overlay
    #: templates with no training footage: those are temporary, and the recording should be
    #: looked at again once they are fixed. Stamping the current revision on the way past
    #: put the recording beyond the reach of both `pending_stages` (which ignores SKIPPED)
    #: and "reprocess outdated" (which compares revisions), so an entire queue drained
    #: while a model was missing was permanently marked analysed-with-nothing-found.
    #:
    #: The orchestrator therefore leaves the revision alone when this is set. See
    #: ``run_stages``.
    retryable: bool = False


def _media_path(*parts: str) -> Path:
    path = get_config().media_dir.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _media_dir(*parts: str) -> Path:
    """A media directory, without creating it. See :func:`_remove_media_dirs`."""
    return get_config().media_dir.joinpath(*parts)


async def _remove_media_dirs(paths: list[Path]) -> None:
    """Delete derived-media directories, off the event loop and never fatally.

    Derived media is disposable by definition -- it is regenerated by the stage that wrote
    it -- so a failure here is worth a debug line and nothing more. Bounded to the media
    root by construction: every caller builds its path with :func:`_media_dir`.
    """
    if not paths:
        return

    def remove() -> None:
        import shutil

        root = get_config().media_dir.resolve()
        for path in paths:
            try:
                if path.resolve().is_relative_to(root):
                    shutil.rmtree(path, ignore_errors=True)
            except OSError as exc:
                log.debug("could not remove derived media", path=str(path), error=str(exc))

    await asyncio.to_thread(remove)


def _save_jpeg(image: np.ndarray, path: Path, quality: int = 85) -> str | None:
    """Write a BGR array as JPEG and return its media-relative path. **Blocking.**

    Every caller reaches this through :func:`_save_jpegs`, which is the async form. The
    synchronous body is kept separate so a batch of encodes costs one thread hop rather
    than one per image.
    """
    try:
        import cv2

        # The caller has already created the directory for every path this is given;
        # doing it again is one stat per crop for nothing.
        if cv2.imwrite(str(path), image, [int(cv2.IMWRITE_JPEG_QUALITY), quality]):
            return relative_to_media(path)
    except Exception as exc:
        log.debug("could not write crop", path=str(path), error=str(exc))
    return None


async def _save_jpegs(items: list[tuple[np.ndarray, Path]], quality: int = 85) -> list[str | None]:
    """Encode and write a batch of crops off the event loop.

    JPEG encoding is CPU work and writing is filesystem I/O, and both were being done
    inline from async code -- once per tracked object in the detection stage (up to 410 on
    a busy clip) and twice per plate observation, the latter inside the write transaction.
    Its immediate neighbour ``_load_jpeg`` already says why that is wrong: "without
    blocking the application loop on local filesystem I/O". One hop per batch rather than
    per image keeps the executor churn down as well.
    """
    if not items:
        return []

    def write_all() -> list[str | None]:
        return [_save_jpeg(image, path, quality) for image, path in items]

    return await asyncio.to_thread(write_all)


async def _load_jpeg(rel_path: str | None) -> np.ndarray | None:
    """Read a media crop without blocking the application loop on local filesystem I/O."""
    if not rel_path:
        return None

    def load() -> np.ndarray | None:
        import cv2

        path = resolve_media_path(rel_path, must_exist=True)
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        return image if image is not None and image.size else None

    try:
        return await asyncio.to_thread(load)
    except Exception as exc:
        log.debug("could not read stored crop", path=rel_path, error=str(exc))
        return None


#: A frame this flat carries no picture. Decoders emit a solid fill -- classically green
#: in YUV, where a zeroed chroma plane renders as green -- when reference frames are
#: missing, which is exactly what the damaged segments in this corpus produce.
_FLAT_FRAME_STDDEV = 12.0

#: How far the green channel may dominate before the frame is treated as decoder fill
#: rather than a genuinely green scene. Real foliage never comes close.
_GREEN_DOMINANCE = 1.6

#: Fraction of the frame the smear may occupy before the frame is rejected.
#:
#: Measured both ways. Over 185 thumbnails sampled across the library, legitimate content
#: peaks at 0.008 while the two broken frames score 0.88 and 0.57. But the synthetic test
#: fixtures -- hard-edged colour bars with no sensor noise, which is about as adversarial
#: as this measurement gets -- score 0.10 to 0.18 when every flat row in the frame is
#: counted, which is why the count below is anchored to the bottom edge instead. Anchored,
#: the same fixture frames score 0.0000 and the artefact still scores 0.879.
_SMEAR_ROW_FRACTION = 0.10

#: Non-smeared rows tolerated before the run is considered ended, walking up from the
#: bottom. A couple of rows at the very edge often survive with real content in them.
_SMEAR_MAX_GAP = 8

#: A row counts as smeared when it has horizontal detail, almost no vertical difference
#: from the row below it, and the second is small even relative to the first. All three
#: are needed: the first two alone would catch a genuinely flat sky.
_SMEAR_MIN_DX = 2.0
_SMEAR_MAX_DY = 1.0
_SMEAR_DY_DX_RATIO = 0.25

#: Columns to reduce to before measuring, so the score does not depend on resolution.
_SMEAR_SAMPLE_COLUMNS = 480

#: The burnt-in telemetry banner runs along the bottom and is legitimately low-contrast
#: vertically, so it is excluded rather than allowed to bias the measurement.
_SMEAR_IGNORE_BOTTOM = 0.08


def smear_fraction(frame: np.ndarray) -> float:
    """How much of the frame is a replicated row rather than a picture.

    When a transport stream is cut short, the decoder still emits frames for the missing
    tail: it takes the last macroblock row it managed to decode and repeats it downwards.
    The result is a field of vertical stripes, which is the single most common bad
    thumbnail in this library -- and it is invisible to a variance test, because it is not
    flat. It is the opposite of flat. Measured on the live server, one such frame scored
    80.01 on ``frame_quality`` while the clean frame from the same file scored 34.41, so
    the corruption was not merely tolerated, it was *preferred*.

    What separates it is direction. A real scene varies both across and down; a smear
    varies only across. Per row this compares the mean absolute difference to the row
    below against the mean absolute difference along the row itself.

    Only rows in an unbroken run reaching the bottom of the frame are counted, because
    that is what the artefact physically is: the decoder ran out of data and repeated
    downwards, so the smear always ends at the last row. Counting flat rows wherever they
    appeared caught the test fixtures instead -- synthetic colour bars with no sensor
    noise score 0.10 to 0.18 that way, above the threshold, so real frames were being
    thrown away. Anchored to the bottom the same frames score zero.
    """
    if frame is None or frame.size == 0:
        return 0.0

    grey = frame.mean(axis=2) if frame.ndim == 3 else frame.astype(np.float64)
    height, width = grey.shape[:2]
    if height < 8 or width < 8:
        return 0.0

    keep = max(4, int(height * (1.0 - _SMEAR_IGNORE_BOTTOM)))
    grey = grey[:keep]
    if width > _SMEAR_SAMPLE_COLUMNS:
        columns = np.linspace(0, width - 1, _SMEAR_SAMPLE_COLUMNS).astype(np.int32)
        grey = grey[:, columns]

    dx = np.abs(np.diff(grey, axis=1)).mean(axis=1)[:-1]
    dy = np.abs(np.diff(grey, axis=0)).mean(axis=1)
    if dx.size == 0:
        return 0.0

    smeared = (dx > _SMEAR_MIN_DX) & (dy < _SMEAR_MAX_DY) & (dy < _SMEAR_DY_DX_RATIO * dx)

    counted = gap = 0
    for flag in smeared[::-1]:
        if flag:
            counted += 1
            gap = 0
        else:
            gap += 1
            if gap > _SMEAR_MAX_GAP:
                break
    return counted / float(smeared.size)


def frame_quality(frame: np.ndarray) -> float:
    """Score how much of a real picture a frame contains. Higher is better, 0 is unusable.

    Damaged footage does not fail to decode; it decodes into something. A missing
    reference frame yields a flat fill, and the resulting thumbnail looks like an
    application bug rather than a broken file. Scoring the frame lets a bad one be
    rejected in favour of another offset, and lets "no thumbnail" be an honest answer.
    """
    if frame is None or frame.size == 0:
        return 0.0

    # Detail. A real scene has structure at every scale; a fill has none.
    detail = float(frame.std())
    if detail < _FLAT_FRAME_STDDEV:
        return 0.0

    # Checked before the variance tests below, because a smear passes all of them with a
    # high score. This is the failure the user actually sees in the recordings list.
    if smear_fraction(frame) > _SMEAR_ROW_FRACTION:
        return 0.0

    if frame.ndim == 3 and frame.shape[2] >= 3:
        blue, green, red = (float(frame[..., i].mean()) for i in range(3))
        others = max(1.0, (blue + red) / 2.0)
        if green / others > _GREEN_DOMINANCE:
            # Overwhelmingly green with little else: decoder fill, not a scene.
            return 0.0

        # A frame that is largely one flat region -- half picture, half fill, which is how
        # partially-damaged segments decode -- scores below a clean one.
        halves = [frame[: frame.shape[0] // 2], frame[frame.shape[0] // 2 :]]
        detail = min(float(h.std()) for h in halves if h.size) or detail

    return detail


async def _choose_thumbnail(
    source: Path,
    target: Path,
    *,
    duration_s: float | None,
    codec: str | None,
    width: int,
    quality: int,
) -> tuple[bool, bool]:
    """Write the best thumbnail the file can offer, or none at all.

    Several offsets are tried rather than one. A single fixed seek lands on a broken
    frame often enough in damaged footage, and the first few seconds of any clip are the
    most likely to be mid-GOP after a truncated write.

    Returns ``(written, conclusive)``. ``conclusive`` is False when the decodes were
    defeated by the machine rather than by the file -- an aborted FFmpeg, a busy or
    unhealthy media device -- and it is the difference between "this recording is damaged"
    and "this host was". Recording 801 on the live library was a perfectly good sixty
    seconds of footage that got the first answer during an iGPU crash loop, was hidden, and
    then became invisible to the queue that would otherwise have retried it.
    """
    span = duration_s or 4.0
    # Spread across the clip, with the start second rather than last.
    #
    # The old order put 0.0 at the end, on the reasoning that damage concentrates in the
    # first seconds. On this corpus the opposite is true: the files that produce a bad
    # thumbnail are truncated at the *end*, so every offset derived from the span lands in
    # the missing tail and only 0.0 has a picture. Combined with the early break below,
    # 0.0 was then never reached -- the smear scored 80 and stopped the search on the first
    # candidate, while the frame that would have worked sat unused at the end of the list.
    candidates = [t for t in (span * 0.5, 0.0, span * 0.25, span * 0.75, 1.0) if t < span]

    best_frame: np.ndarray | None = None
    best_score = 0.0
    machine_failed = False

    def note_failure(exc: FFmpegError) -> None:
        nonlocal machine_failed
        if is_infrastructure_failure(exc):
            machine_failed = True

    for offset in candidates:
        try:
            frame = await extract_frame(source, offset, codec=codec, on_error=note_failure)
        except FFmpegError as exc:
            note_failure(exc)
            continue
        if frame is None:
            continue
        score = frame_quality(frame)
        if score > best_score:
            best_frame, best_score = frame, score
        # Good enough; no point decoding further.
        if best_score > 40.0:
            break

    if best_frame is None or best_score <= 0.0:
        return False, not machine_failed

    scale = width / best_frame.shape[1]
    if 0 < scale < 1:
        height = max(1, int(best_frame.shape[0] * scale))
        ys = (np.arange(height) / scale).astype(np.int32).clip(0, best_frame.shape[0] - 1)
        xs = (np.arange(width) / scale).astype(np.int32).clip(0, best_frame.shape[1] - 1)
        best_frame = best_frame[ys][:, xs]

    written = await _save_jpegs([(best_frame, target)], quality)
    return written[0] is not None, True


def thumbnail_file(recording_id: int) -> Path:
    """Where a recording's thumbnail lives. One definition, because two would diverge.

    The metadata stage and the thumbnail-first pass both write here, and a disagreement
    between them would be invisible: each would decode the file, write a picture, and leave
    the other still convinced there was not one.
    """
    return _media_path("thumbnails", f"{recording_id:08d}.jpg")


def thumbnail_is_usable(rel_path: str | None) -> bool:
    """Whether the stored path actually leads to a thumbnail. Blocking; call off the loop.

    A recorded path is not a picture. Media lives on the data volume rather than in the
    database, so a restored backup, a pruned volume or a half-written file leaves rows
    pointing at nothing -- and the only check there used to be was whether the column was
    set, so those recordings could never get a thumbnail again.
    """
    if not rel_path:
        return False
    try:
        path = resolve_media_path(rel_path)
    except (PathTraversalError, OSError):
        return False
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


@dataclass(slots=True)
class ThumbnailOutcome:
    """What one pass over a recording's thumbnail achieved."""

    #: A thumbnail was decoded and written by this call.
    written: bool = False
    #: The recording already had a usable one, so nothing was decoded.
    present: bool = False


async def ensure_thumbnail(recording: Recording) -> ThumbnailOutcome:
    """Give a recording a thumbnail, without running the rest of the pipeline.

    This is the thumbnail-first pass: the fast half of ``stage_inspect`` on its own, so a
    library-wide reprocess can put a picture against every recording in minutes instead of
    the days the full analysis takes. It deliberately writes nothing else -- no probe
    results, no stage states, no revisions, no ``processed_at`` -- because a recording that
    has been given a thumbnail has not been analysed, and any of those would say it had.

    An existing usable thumbnail is left exactly as it is. Regenerating one costs several
    decodes and cannot improve on a picture that is already there.

    Raises :class:`StageError` for the two situations that are about the machine rather than
    the footage -- an absent file, which is very often an absent share, and decodes killed
    by a failing media stack. Both are retryable, and neither is evidence about the
    recording. A file that genuinely holds no decodable frame returns ``written=False``
    instead: that is a verdict, and reaching it properly belongs to the analysis pass, which
    probes the file first.
    """
    if await asyncio.to_thread(thumbnail_is_usable, recording.thumbnail_path):
        return ThumbnailOutcome(present=True)

    path = await asyncio.to_thread(resolve_footage_path, recording.rel_path)
    if not await asyncio.to_thread(path.exists):
        raise StageError(f"{recording.filename} is no longer on disk")

    settings = get_settings_service()
    target = thumbnail_file(recording.id)
    written, conclusive = await _choose_thumbnail(
        path,
        target,
        # Whatever the last probe established. An unprobed recording has neither, and
        # `_choose_thumbnail` falls back to sampling the opening seconds -- which is the
        # right trade here, because probing would be doing the metadata stage's work
        # without its bookkeeping.
        duration_s=recording.duration_s,
        codec=recording.video_codec,
        width=int(settings.get_nowait("general.thumbnail_width")),
        quality=int(settings.get_nowait("general.thumbnail_quality")),
    )
    if written:
        recording.thumbnail_path = relative_to_media(target)
        return ThumbnailOutcome(written=True)
    if not conclusive:
        raise StageError(
            f"could not decode a thumbnail for {recording.filename}: the media stack "
            "is failing, so the recording has not been judged"
        )
    return ThumbnailOutcome()


# --------------------------------------------------------------------------------------
# Stage 1 - inspection
# --------------------------------------------------------------------------------------


def _probe_failure_is_permanent(exc: FFmpegError) -> bool:
    """True only when the source itself is proven to be unprocessable.

    A negative return code means ffprobe was killed by a signal. In particular, ``-6`` is
    SIGABRT, seen when the deployed Intel media stack races during process startup. Empty
    output from a crashed tool says nothing about the bytes it was meant to inspect.
    """
    if exc.returncode is not None and exc.returncode < 0:
        return False

    message = str(exc).lower()
    if " is empty (0 bytes)" in message or " contains no video stream" in message:
        return True

    # A normal ffprobe failure accompanied by one of its conclusive demuxer errors is
    # evidence about the file. Other failures (timeouts, missing mounts, malformed tool
    # output, or empty stderr) remain retryable because infrastructure can recover.
    if isinstance(exc, ProbeError) and (exc.returncode or 0) > 0:
        stderr = exc.stderr.lower()
        return any(
            marker in stderr
            for marker in (
                "invalid data found when processing input",
                "moov atom not found",
                "could not find codec parameters",
            )
        )
    return False


async def stage_inspect(
    session: AsyncSession, recording: Recording, *, progress: ProgressCallback | None = None
) -> StageResult:
    """Read container metadata and generate a thumbnail."""
    # Path resolution and existence checks can enter a hard NFS mount. Keep both away from
    # the API/worker event loop so storage latency cannot freeze health and the whole UI.
    path = await asyncio.to_thread(resolve_footage_path, recording.rel_path)
    if not await asyncio.to_thread(path.exists):
        recording.file_missing = True
        # Retryable, not permanent. An absent file is very often an absent *share* -- the
        # same event the scanner refuses to read as deletion -- and the file itself may be
        # perfectly good. Condemning it here would take it out of the retry population and
        # out of every bulk requeue, so a mount that came back a minute later would leave
        # the recording unprocessed for good.
        raise StageError(f"{recording.filename} is no longer on disk")

    try:
        info = await probe(path)
    except FFmpegError as exc:
        # Only a verdict about the source is permanent. A killed/aborted probe, timeout,
        # inaccessible share or broken tool invocation may work on the next attempt and
        # must never blacklist the recording it happened to be looking at.
        permanent = _probe_failure_is_permanent(exc)
        if permanent:
            # Preserve the evidence separately from the display message. Older releases
            # stored only "ffprobe produced no output", which made a conclusive demuxer
            # rejection indistinguishable from SIGABRT during later reconciliation.
            prior = dict(recording.probe_json) if isinstance(recording.probe_json, dict) else {}
            prior["probe_failure"] = {
                "permanent": True,
                "returncode": exc.returncode,
                "stderr": exc.stderr[-2000:],
            }
            recording.probe_json = prior
        detail = str(exc)
        if exc.returncode is not None:
            detail += f" (ffprobe return code {exc.returncode})"
        raise StageError(detail, permanent=permanent) from exc

    recording.container = info.container
    recording.video_codec = info.video_codec
    recording.video_profile = info.video_profile
    recording.width = info.width
    recording.height = info.height
    recording.fps = info.fps
    recording.fps_container = info.fps_container
    recording.bitrate = info.bitrate
    recording.pix_fmt = info.pix_fmt
    recording.has_audio = info.has_audio
    recording.audio_codec = info.audio_codec
    recording.audio_sample_rate = info.audio_sample_rate
    recording.audio_channels = info.audio_channels
    recording.duration_s = info.duration_s
    recording.size_bytes = info.size_bytes
    recording.probe_json = carry_probe_markers(
        recording.probe_json, {"warnings": info.warnings, "pts_wrapped": info.pts_wrapped}
    )

    settings = get_settings_service()

    if recording.started_at is None:
        parsed = expected_time_from_filename(recording.filename)
        if parsed is not None:
            # Through the configured zone, exactly as the scanner does it. Stamping UTC on
            # a filename that carries local wall-clock time put the recording nine and a
            # half hours from where it belonged here, which tore its journey in half and
            # moved every detection in it to the wrong day. Two places parsed the same
            # filename and only one of them knew what timezone it was in.
            recording.started_at = parsed.replace(tzinfo=await settings.timezone()).astimezone(UTC)
    if recording.started_at and info.duration_s:
        recording.ended_at = recording.started_at + timedelta(seconds=info.duration_s)

    if progress:
        progress("metadata", 0.6)
    source_unusable = False
    # Asked of the filesystem, not of the column. A recording whose thumbnail file has gone
    # -- a pruned media volume, a restored backup, a write that never landed -- kept a path
    # that satisfied the old check, so this stage skipped it on every run and the recording
    # could never get a picture back.
    if not await asyncio.to_thread(thumbnail_is_usable, recording.thumbnail_path):
        thumb = thumbnail_file(recording.id)
        chosen, conclusive = await _choose_thumbnail(
            path,
            thumb,
            duration_s=info.duration_s,
            codec=info.video_codec,
            width=int(settings.get_nowait("general.thumbnail_width")),
            quality=int(settings.get_nowait("general.thumbnail_quality")),
        )
        if chosen:
            recording.thumbnail_path = relative_to_media(thumb)
        elif conclusive:
            # No frame in the file decoded to a usable picture. Saying so is more useful
            # than a green rectangle that looks like the application misbehaved.
            info.warnings.append(
                "no usable frame could be decoded; the source file appears to be damaged"
            )
            source_unusable = True
        else:
            # The decodes were killed by the media stack, not refused by the file. This is
            # retryable and must never reach `source_unusable`, which the damaged-footage
            # policy turns into a permanent hide -- and a hidden recording is skipped by
            # `claim_next`, so it would never be looked at again.
            raise StageError(
                f"could not decode a thumbnail for {recording.filename}: the media stack "
                "is failing, so the recording has not been judged"
            )

    # Merged rather than assigned, so a marker that says "this recording's hide has already
    # been reconsidered once" survives the re-probe that reconsidering it caused. See
    # ``DURABLE_PROBE_KEYS``.
    recording.probe_json = carry_probe_markers(
        recording.probe_json,
        {
            "warnings": info.warnings,
            "pts_wrapped": info.pts_wrapped,
            "truncated": info.truncated,
            "source_damaged": bool(info.warnings),
            "source_unusable": source_unusable,
        },
    )

    recording.metadata_state = StageState.DONE
    if recording.state is RecordingState.DISCOVERED:
        recording.state = RecordingState.METADATA_EXTRACTED

    return StageResult(
        "metadata",
        True,
        stats={
            "duration_s": info.duration_s,
            "resolution": info.resolution,
            "fps": info.fps,
            "warnings": info.warnings,
        },
    )


# --------------------------------------------------------------------------------------
# Stage 2 - telemetry
# --------------------------------------------------------------------------------------


async def _active_profile(session: AsyncSession) -> OsdRegion:
    profile = (
        await session.execute(select(OsdProfile).where(OsdProfile.active.is_(True)).limit(1))
    ).scalar_one_or_none()
    if profile is None:
        return OsdRegion()
    return OsdRegion(x=profile.region_x, y=profile.region_y, w=profile.region_w, h=profile.region_h)


async def _get_templates(
    session: AsyncSession, extractor: TelemetryExtractor, region: OsdRegion
) -> GlyphTemplates | None:
    """Load learned overlay templates, learning them from the library on first use.

    Serialised, like the model cache below and for the same reason: learning is fifteen-odd
    ffmpeg launches over ten recordings, each preceded by a probe, all contending for the
    shared Intel media slot. Two workers starting on a fresh library both found the cache
    empty and both did the whole thing.
    """
    async with _templates_lock:
        return await _load_templates(session, extractor, region)


async def _load_templates(
    session: AsyncSession, extractor: TelemetryExtractor, region: OsdRegion
) -> GlyphTemplates | None:
    global _templates_cache
    # Re-checked inside the lock: the worker that was waiting is normally waiting for the
    # answer it is about to be handed.
    if _templates_cache is not None:
        extractor._templates = _templates_cache
        return _templates_cache

    path = get_config().data_dir / "osd_templates.npz"
    if extractor.load_templates(path):
        _templates_cache = extractor.templates
        return _templates_cache

    # Choose training footage that actually contains every digit. Sampling the first few
    # files is not enough: a week of recordings can easily contain no 9 in any stable
    # timestamp field, and an unlearned digit decodes as its nearest lookalike at high
    # confidence, so no threshold would catch it.
    rows = (
        await session.execute(
            select(Recording.rel_path, Recording.filename)
            .where(Recording.file_missing.is_(False), Recording.ignored.is_(False))
            .order_by(Recording.started_at.asc())
            .limit(500)
        )
    ).all()

    candidates: list[tuple[str, datetime]] = []
    by_name: dict[str, str] = {}
    for rel_path, filename in rows:
        when = expected_time_from_filename(filename)
        if when is not None:
            candidates.append((filename, when))
            by_name[filename] = rel_path

    if not candidates:
        return None

    chosen = select_training_set(candidates, limit=10)

    def available_training_paths() -> list[Path]:
        resolved = [resolve_footage_path(by_name[name]) for name, _ in chosen]
        return [candidate for candidate in resolved if candidate.exists()]

    paths = await asyncio.to_thread(available_training_paths)
    if not paths:
        return None

    extractor._template_path = path
    templates = await extractor.learn_templates(paths, region=region)
    missing = missing_characters(templates)
    if missing:
        log.warning(
            "overlay templates are incomplete; telemetry accuracy will suffer",
            missing=sorted(missing),
        )
    _templates_cache = templates
    return templates


# Loaded models, kept for the life of the process and shared by every worker.
#
# Building an inference session is not cheap: OpenVINO parses the ONNX graph and compiles
# it for the target device, which takes seconds on the iGPU.
# Constructing the detector per recording paid that on all 678 of them, twice over with two
# workers -- most of the wall-clock cost of a short clip, and a large allocation churned
# each time, which is the shape of the container being OOM-killed mid-run.
#
# Keyed by model name *and* confidence threshold, so changing either setting rebuilds
# rather than silently keeping the old network. The lock stops two workers compiling the
# same graph at once.
#
# The threshold is part of the key because it is baked into the compiled detector at
# construction: `ObjectDetector.load` passes it as `conf_thresh` and the object is then
# held for the life of the process. Keyed on the name alone, moving the slider in the UI
# changed nothing at all until the container was restarted -- on a page whose header says
# changes take effect immediately, and against a module docstring that states it as a
# guarantee. Only one entry per model is kept, so a change replaces the compiled graph
# rather than holding both in memory.
_detector_cache: dict[tuple[str, float], ObjectDetector] = {}
_plate_models: tuple[float, PlateDetector, PlateOCR] | None = None
_model_lock = asyncio.Lock()


def _threshold_key(value: object) -> float:
    """Round to the precision the UI offers, so float noise cannot miss the cache."""
    return round(float(value), 3)


async def _shared_detector(name: str, confidence: float | None = None) -> ObjectDetector | None:
    settings = get_settings_service()
    if confidence is None:
        confidence = settings.get_nowait("processing.detection_confidence")
    key = (name, _threshold_key(confidence))
    async with _model_lock:
        cached = _detector_cache.get(key)
        if cached is not None:
            return cached if cached.available else None
        # Anything compiled for a different model or threshold is superseded. Dropped
        # before the replacement is built so the two graphs are never resident together.
        for stale in [k for k in _detector_cache if k != key]:
            _detector_cache.pop(stale, None)
        detector = ObjectDetector(name, confidence=key[1])
        # Compiling a GPU graph allocates the same Alder Lake resources as inference. On
        # an unpaused restart workers may already be opening VAAPI, so compilation also
        # participates in the common media slot rather than racing the first decode.
        async with intel_media_lock():
            loaded = await detector.load()
        if not loaded:
            # Cached even when unavailable, so a missing model is not re-attempted -- and
            # re-downloaded -- once per recording for the length of the queue.
            _detector_cache[key] = detector
            return None
        _detector_cache[key] = detector
        return detector


async def _shared_plate_models() -> tuple[PlateDetector, PlateOCR] | None:
    global _plate_models
    threshold = _threshold_key(get_settings_service().get_nowait("plates.detection_confidence"))
    async with _model_lock:
        if _plate_models is not None and _plate_models[0] != threshold:
            # Same reasoning as the detector above: the threshold is compiled in.
            _plate_models = None
        if _plate_models is None:
            detector, ocr = PlateDetector(confidence=threshold), PlateOCR()
            ok = await detector.load() and await ocr.load()
            _plate_models = (threshold, detector, ocr)
            if not ok:
                return None
        _, detector, ocr = _plate_models
        return (detector, ocr) if detector.available and ocr.available else None


async def warm_models() -> None:
    """Build the inference sessions before any job needs one.

    Compiling a network for the iGPU takes on the order of a minute the first time, and
    the OpenVINO cache only helps on subsequent starts. Doing it here means that cost lands
    once, in the background, on a process that has just started -- rather than inside the
    first recording's detection stage, where it looks exactly like a stalled job.

    Failures are deliberately swallowed. This is an optimisation: if a model cannot be
    built now, the stage that needs it will report itself unavailable in the normal way,
    and the container must still start.
    """
    settings = get_settings_service()
    try:
        if bool(settings.get_nowait("processing.detection_enabled")):
            await _shared_detector(str(settings.get_nowait("processing.detection_model")))
        if bool(settings.get_nowait("plates.enabled")):
            await _shared_plate_models()
    except Exception as exc:
        log.warning("could not warm inference models", error=f"{type(exc).__name__}: {exc}")


async def stage_telemetry(
    session: AsyncSession, recording: Recording, *, progress: ProgressCallback | None = None
) -> StageResult:
    """Decode the burned-in overlay into telemetry points."""
    settings = get_settings_service()
    review = await review_request(session, recording)
    if not bool(settings.get_nowait("telemetry.enabled")):
        if review == SOURCE_REQUESTED:
            recording.telemetry_review_state = SOURCE_PENDING
        elif review == COPY_REQUESTED:
            recording.telemetry_review_state = COPY_PENDING
        recording.telemetry_state = StageState.SKIPPED
        return StageResult("telemetry", True, "disabled")

    path = await asyncio.to_thread(resolve_footage_path, recording.rel_path)
    region = await _active_profile(session)
    extractor = TelemetryExtractor()

    if await _get_templates(session, extractor, region) is None:
        # PENDING, not SKIPPED. `pending_stages` treats SKIPPED as settled, so a stage
        # that could not run for want of a resource has to leave the marker that says it
        # still needs to. `retryable` additionally stops the orchestrator stamping a
        # revision, which is what "reprocess outdated" reads -- both readers, not one.
        recording.telemetry_state = StageState.PENDING
        if review in (SOURCE_REQUESTED, COPY_REQUESTED):
            raise StageError("historical OCR repair has no overlay templates available")
        return StageResult("telemetry", True, "no overlay templates available", retryable=True)

    if progress:
        progress("telemetry", 0.1)

    result = await extractor.extract(
        path,
        region=region,
        sample_fps=float(settings.get_nowait("telemetry.sample_fps")),
        min_confidence=float(settings.get_nowait("telemetry.min_confidence")),
        max_speed_kmh=float(settings.get_nowait("telemetry.max_speed_kmh")),
        min_move_m=float(settings.get_nowait("telemetry.min_move_metres")),
        max_recovery_gap_s=float(settings.get_nowait("telemetry.max_interpolation_gap_s")),
        hwaccel="auto" if await settings.hardware_acceleration() else "cpu",
    )

    # Refuse to replace stored telemetry with the output of a decode that fell over.
    #
    # The write phase below is a `DELETE` followed by an insert of whatever `result` holds,
    # so an empty result is not "this recording has no telemetry" -- it is "delete the
    # telemetry this recording has". The extractor swallows a decode failure on purpose, so
    # that a genuinely truncated file still contributes the seconds it did decode, and that
    # remains right. What is not right is treating *nothing at all* as an answer: a wedged
    # VAAPI slot, an ffmpeg killed by SIGABRT, a stalled decode or a share that went away
    # mid-read would each delete a perfectly good GPS track, mark the stage DONE at the
    # current revision, and thereby put the recording beyond the reach of both
    # `pending_stages` and "reprocess outdated" -- so nothing would ever ask again.
    #
    # Raised as an ordinary retryable StageError -- not `transient`, which means database
    # contention and carries its own refunded-attempt budget. The queue backs off across
    # 30s/5m/30m, the existing rows are untouched because the write phase never runs, and a
    # file that really is unreadable reaches a permanent verdict through the metadata stage
    # instead of quietly losing its history here.
    if result.decode_failed and (not result.samples or result.decode_infrastructure):
        detail = result.warnings[-1] if result.warnings else "the decode produced nothing"
        raise StageError(
            f"telemetry decode did not complete for {recording.filename} "
            f"({len(result.samples)} samples read): {detail}"
        )

    previous_start, previous_end = recording.started_at, recording.ended_at
    tz = await settings.timezone()

    # Establish one wall-clock origin for the recording before timestamping any sample.
    # The overlay candidates are reconciled back to video offset zero by the extractor;
    # the filename is the independent sanity check. Every row then uses origin + video
    # offset, while the exact OCR clock and its delta are retained in quality_json.
    filename_time = expected_time_from_filename(recording.filename)
    osd_origin_ok = False
    if result.osd_start_time is not None:
        drift = (
            abs((result.osd_start_time - filename_time).total_seconds())
            if filename_time is not None
            else 0.0
        )
        if filename_time is not None and drift > _MAX_OSD_FILENAME_DRIFT_S:
            log.warning(
                "ignoring overlay timestamp: it disagrees with the filename",
                file=recording.filename,
                osd=result.osd_start_time.isoformat(),
                filename_time=filename_time.isoformat(),
                drift_s=round(drift),
            )
        else:
            recording.started_at = result.osd_start_time.replace(tzinfo=tz).astimezone(UTC)
            recording.time_from_osd = True
            osd_origin_ok = True
    if not osd_origin_ok and filename_time is not None:
        recording.started_at = filename_time.replace(tzinfo=tz).astimezone(UTC)
        recording.time_from_osd = False
    if recording.started_at is not None and recording.duration_s:
        recording.ended_at = recording.started_at + timedelta(seconds=recording.duration_s)

    rows = []
    recovered_clocks = 0
    for sample in result.samples:
        overlay_captured = sample.overlay_captured_at or sample.captured_at
        if overlay_captured is not None and overlay_captured.tzinfo is None:
            overlay_captured = overlay_captured.replace(tzinfo=tz).astimezone(UTC)
        expected = (
            recording.started_at + timedelta(seconds=sample.t_offset_s)
            if recording.started_at
            else None
        )
        clock_delta = (
            (overlay_captured - expected).total_seconds()
            if overlay_captured is not None and expected is not None
            else None
        )
        overlay_clock_valid = clock_is_plausible(overlay_captured, expected) and (
            clock_delta is None or abs(clock_delta) <= 2.5
        )
        captured = expected or overlay_captured
        time_source = (
            "overlay" if overlay_captured is not None and overlay_clock_valid else "timeline"
        )
        time_status = sample.time_status
        problems = list(sample.problems)
        if overlay_captured is not None and not overlay_clock_valid:
            time_status = "rejected"
            problems.append(
                f"overlay clock differed from canonical timeline by {clock_delta:.3f}s"
                if clock_delta is not None
                else "overlay clock could not be reconciled"
            )
        if time_source == "timeline":
            recovered_clocks += 1

        quality = {
            "source": "overlay_ocr",
            "ocr_status": sample.ocr_status,
            "time_status": time_status,
            "time_source": time_source,
            "overlay_captured_at": overlay_captured.isoformat() if overlay_captured else None,
            "expected_at": expected.isoformat() if expected else None,
            "time_delta_s": round(clock_delta, 3) if clock_delta is not None else None,
            "gps_status": sample.gps_status,
            "gps_source": sample.gps_source,
            "gps_reason": sample.gps_reason,
            "interpolated": sample.gps_source == "interpolated",
            "candidate_count": sample.candidate_count,
            "problems": list(dict.fromkeys(problems)),
        }
        rows.append(
            {
                "recording_id": recording.id,
                # Deliberately not stamped here -- see _JOURNEY_ID_IS_DERIVED below.
                "journey_id": None,
                "t_offset_s": sample.t_offset_s,
                "captured_at": captured,
                "lat": sample.lat,
                "lon": sample.lon,
                "has_fix": sample.has_fix,
                "speed_kmh": sample.speed_kmh,
                "heading_deg": sample.heading_deg,
                "ocr_confidence": sample.ocr_confidence,
                "raw_text": sample.raw_text,
                "quality_json": quality,
                "gps_quality": _gps_quality_of(sample),
                "gps_reason": sample.gps_reason,
                "breaks_segment": sample.breaks_segment,
            }
        )

    # Last gate before the database. Everything upstream refuses a bad coordinate already,
    # but this is the only place that is true of *every* route into `telemetry_points`, and
    # a row carrying has_fix with a coordinate that is not a place is the shape of defect
    # that then propagates into tracks, observations, journey bounds and the heat map --
    # each of which had grown its own filter for it.
    dropped = 0
    for row in rows:
        if row["has_fix"] and not is_valid_coordinate(row["lat"], row["lon"]):
            row["has_fix"] = False
            row["lat"] = row["lon"] = row["heading_deg"] = None
            row["quality_json"]["gps_status"] = "rejected"
            row["quality_json"]["gps_source"] = "none"
            row["quality_json"]["interpolated"] = False
            row["quality_json"]["problems"].append("coordinate failed final database validation")
            row["gps_quality"] = str(GpsQuality.REJECTED)
            row["gps_reason"] = str(GpsReason.INVALID_LAT_LON)
            dropped += 1
    if dropped:
        log.warning(
            "refused to store coordinates that are not a place",
            recording=recording.filename,
            dropped=dropped,
            of=len(rows),
        )

    # Delete then insert, as one retryable unit.
    #
    # ``DELETE FROM telemetry_points WHERE recording_id = ?`` is the first write of this
    # stage, so it is where the transaction opens and where the write lock is taken -- and
    # it is verbatim the statement that failed four times running on a real recording while
    # a journey rebuild held the lock for longer than the busy timeout. Everything it needs
    # is already in ``rows``, so re-running it produces exactly the same result.
    recording_id = recording.id
    timeline = (recording.started_at, recording.ended_at, recording.time_from_osd)

    async def write() -> None:
        # Rollback expires even the primary key. Refresh explicitly through AsyncSession
        # before later ORM reads, and replay the newly inferred timeline that rollback
        # discarded together with the previous attempt's point replacement.
        if inspect(recording).expired:
            await session.refresh(recording)
        recording.started_at, recording.ended_at, recording.time_from_osd = timeline
        await session.execute(
            delete(TelemetryPoint).where(TelemetryPoint.recording_id == recording_id)
        )
        if rows:
            await session.execute(TelemetryPoint.__table__.insert(), rows)

        # Dependent locations describe the previous points. Invalidate them in
        # the very transaction replacing those points, even on a crash immediately
        # after write_with_retry returns.
        recording.detection_revision = recording.plate_revision = INVALIDATED_REVISION
        recording.detection_state = recording.plate_state = StageState.PENDING
        recording.vehicle_count = recording.plate_count = 0
        recording.telemetry_point_count = len(rows)
        stored_fixes = [row for row in rows if row["has_fix"]]
        recording.gps_point_count = len(stored_fixes)
        recording.has_gps = bool(stored_fixes)
        recording.distance_m = result.distance_m or None
        recording.avg_speed_kmh = result.avg_speed_kmh
        recording.max_speed_kmh = result.max_speed_kmh
        recording.start_lat = stored_fixes[0]["lat"] if stored_fixes else None
        recording.start_lon = stored_fixes[0]["lon"] if stored_fixes else None

        gaps, longest_gap, problem_count, no_fix_count, ocr_gap_count, rejected_count = (
            quality_rollup(rows)
        )
        recording.gps_gap_count = gaps
        recording.gps_longest_gap_s = longest_gap
        recording.telemetry_problem_count = problem_count
        recording.gps_no_fix_count = no_fix_count
        recording.gps_ocr_gap_count = ocr_gap_count
        recording.gps_rejected_count = rejected_count
        recording.gps_recovered_count = 0

    await write_with_retry(session, write, what=f"store telemetry for {recording.filename}")

    if bool(settings.get_nowait("events.detect_harsh_braking")):
        speeds = [
            (float(row["t_offset_s"]), float(row["speed_kmh"]))
            for row in rows
            if row["speed_kmh"] is not None
        ]
        threshold = float(settings.get_nowait("events.harsh_braking_kmh_s"))
        harshest = max(
            (
                (before_speed - after_speed) / max(0.1, after_t - before_t)
                for (before_t, before_speed), (after_t, after_speed) in itertools.pairwise(speeds)
                if after_t > before_t
            ),
            default=0.0,
        )
        if harshest >= threshold and not recording.event_type:
            recording.event_type = "harsh_braking"

    recording.telemetry_state = StageState.DONE
    paired_recoveries = await recover_from_paired_camera(session, recording)
    if review in (SOURCE_REQUESTED, COPY_REQUESTED):
        await mark_stale_paired_copies(session, recording, previous_start, previous_end)
    await finish_telemetry_review(session, recording, review)
    log.info(
        "read telemetry from the overlay",
        recording=recording.filename,
        recording_id=recording.id,
        points=len(rows),
        fixes=result.fix_count,
        # Both counts, because "few fixes" and "many rejected fixes" call for opposite
        # investigations -- the overlay region and the templates against the weather.
        rejected_positions=result.implausible_jumps + dropped,
        parse_failures=result.parse_failures,
        timeline_recoveries=recovered_clocks,
        first_fix_at=result.first_fix.captured_at.isoformat()
        if result.first_fix and result.first_fix.captured_at
        else None,
        clock_source="overlay" if recording.time_from_osd else "filename",
        started_at=recording.started_at.isoformat() if recording.started_at else None,
    )
    return StageResult(
        "telemetry",
        True,
        stats={
            "points": len(rows),
            "fixes": result.fix_count,
            "distance_m": result.distance_m,
            "parse_failures": result.parse_failures,
            "timeline_recoveries": recovered_clocks,
            "interpolated_fixes": sum(s.gps_source == "interpolated" for s in result.samples),
            "rejected_positions": result.implausible_jumps + dropped,
            "gps_gaps": recording.gps_gap_count,
            "longest_gps_gap_s": recording.gps_longest_gap_s,
            "paired_recoveries": paired_recoveries,
            "warnings": result.warnings,
            "decoder": result.decoder,
        },
    )


# --------------------------------------------------------------------------------------
# Stage 3 - object detection and tracking
# --------------------------------------------------------------------------------------


def _should_analyse(recording: Recording, camera: Camera | None) -> bool:
    if camera is None:
        return True
    if camera.role is CameraRole.REAR:
        return bool(get_settings_service().get_nowait("processing.process_rear_camera"))
    return True


async def _fix_track(session: AsyncSession, recording_id: int) -> FixTrack:
    """Every usable fix of one recording, indexed for lookup by frame offset.

    One query per recording, not one per track. The previous shape --
    ``ORDER BY abs(t_offset_s - ?) LIMIT 1``, run once per tracked vehicle -- was both 410
    round trips on a busy clip and unable to express the only rules that matter: that a
    fix too far from the detection in time is not a location for it, and that the point
    between two fixes is a better answer than either of them.

    Scoped to this recording's own id, so telemetry can never migrate between recordings
    or between the front and rear stream of the same moment. They are separate files with
    separate overlays, sampled at their own rates, and each detection is placed by the
    clip it was detected in.
    """
    settings = get_settings_service()
    rows = (
        await session.execute(
            select(
                TelemetryPoint.t_offset_s,
                TelemetryPoint.lat,
                TelemetryPoint.lon,
                TelemetryPoint.captured_at,
                TelemetryPoint.speed_kmh,
            )
            .where(
                TelemetryPoint.recording_id == recording_id,
                TelemetryPoint.has_fix.is_(True),
                TelemetryPoint.lat.is_not(None),
                TelemetryPoint.lon.is_not(None),
            )
            .order_by(TelemetryPoint.t_offset_s.asc())
        )
    ).all()
    return FixTrack.from_rows(
        rows,
        max_fix_age_s=float(settings.get_nowait("telemetry.max_fix_age_s")),
        max_bracket_s=float(settings.get_nowait("telemetry.max_interpolation_gap_s")),
    )


def _moment(recording: Recording, offset_s: float, located: Located | None) -> datetime | None:
    """Wall-clock time of a frame, preferring the overlay clock over the filename.

    Both are available and they answer slightly different questions. The overlay clock is
    the camera's own reading at that second and is what the telemetry carries; the
    recording's start time plus the offset works even where the overlay was unreadable or
    the GPS was not locked, which is exactly when a sighting would otherwise have no time
    at all. Before this a track in a recording with no fixes got ``first_seen_at = None``
    and vanished from every date filter in the UI.
    """
    if located is not None and located.captured_at is not None:
        return located.captured_at
    if recording.started_at is None:
        return None
    return recording.started_at + timedelta(seconds=offset_s)


#: Motion gating: the size of the downscaled grayscale fingerprint each frame is reduced
#: to before it is compared against the last one that was actually inferred.
_MOTION_W = 64
_MOTION_H = 64

#: How far one cell of that fingerprint must move, on the 0..255 grey scale, before it is
#: counted as having changed. Above sensor noise and H.264 quantisation on a still scene,
#: comfortably below anything a real object entering the frame produces.
_MOTION_PIXEL_DELTA = 12


def _motion_signature(frame: np.ndarray, osd_top: float) -> np.ndarray | None:
    """A small grayscale fingerprint of the frame *above* the overlay strip, or None.

    The burned-in OSD ticks its clock once a second, so at any sampling rate the bottom
    band is "motion" in the strict sense and nothing worth spending inference on. It is
    dropped before the fingerprint is taken; everything above it is what "did the scene
    change" is actually asked about. Reduced to a fixed 64x64 so the comparison is a few
    thousand integer subtractions regardless of the source resolution.
    """
    height, width = frame.shape[:2]
    if height < 4 or width < 4:
        return None
    cut = int(height * osd_top) if 0.0 < osd_top < 1.0 else height
    cut = max(2, min(height, cut))
    upper = frame[:cut]
    try:
        import cv2

        gray = cv2.cvtColor(upper, cv2.COLOR_BGR2GRAY) if upper.ndim == 3 else upper
        small = cv2.resize(gray, (_MOTION_W, _MOTION_H), interpolation=cv2.INTER_AREA)
        return small.astype(np.int16)
    except Exception:
        # Zero-dependency fallback: stride-subsample the green channel, which is the
        # nearest single plane to luma. Coarser than an area resize but the gate only ever
        # needs to tell "all but identical" from "something moved".
        chan = upper[..., 1] if upper.ndim == 3 else upper
        ys = np.linspace(0, chan.shape[0] - 1, _MOTION_H).astype(int)
        xs = np.linspace(0, chan.shape[1] - 1, _MOTION_W).astype(int)
        return chan[np.ix_(ys, xs)].astype(np.int16)


async def stage_detect(
    session: AsyncSession, recording: Recording, *, progress: ProgressCallback | None = None
) -> StageResult:
    """Detect and track road objects across sampled frames.

    Frames that are all but identical to the last one actually inferred are gated: instead
    of a second inference pass over an unchanged scene, the previous frame's detections are
    re-affirmed to the tracker. This is safety-preserving by construction -- anything that
    *enters* the frame (a pedestrian approaching a parked car) changes the pixels and is
    inferred normally, and a static clip's one detected car keeps an honest track for the
    whole duration -- while a dead or parked clip, which is ~30% of the corpus, collapses
    from hundreds of inferences to a handful. It is not the same as skipping detection on a
    static clip, which would blind the very footage worth keeping; every gated frame is
    still checked against the anchor, and any real change re-opens inference.
    """
    settings = get_settings_service()
    if not bool(settings.get_nowait("processing.detection_enabled")):
        recording.detection_state = StageState.SKIPPED
        return StageResult("detection", True, "disabled")

    camera = await session.get(Camera, recording.camera_id) if recording.camera_id else None
    if not _should_analyse(recording, camera):
        recording.detection_state = StageState.SKIPPED
        return StageResult("detection", True, "rear camera analysis disabled")

    detector = await _shared_detector(str(settings.get_nowait("processing.detection_model")))
    if detector is None:
        # PENDING, not SKIPPED -- see the note in `stage_telemetry`.
        recording.detection_state = StageState.PENDING
        return StageResult("detection", True, "detection model unavailable", retryable=True)

    path = await asyncio.to_thread(resolve_footage_path, recording.rel_path)
    sample_fps = float(settings.get_nowait("processing.frame_sample_fps"))
    gating_enabled = bool(settings.get_nowait("processing.motion_gating"))
    min_change = float(settings.get_nowait("advanced.motion_gate_min_change"))
    # The overlay strip is read from the active profile, the same one telemetry uses, so a
    # re-registered OSD region moves the motion mask with it rather than leaving a stale
    # band of ticking clock inside the compared area.
    osd_top = float((await _active_profile(session)).y)
    tracker = ByteTracker()
    duration = recording.duration_s or 0.0
    frames = 0
    inferred = 0
    inference_devices: dict[str, None] = {}
    gated = 0
    decoder_used: str | None = None
    #: The last frame actually run through the detector, and the detections it produced.
    #: Gated frames compare against this fixed anchor -- never against the immediately
    #: preceding frame -- so a scene that drifts a little each frame accumulates against
    #: one reference and trips the gate open before a slow approach could slip past one
    #: sub-threshold step at a time.
    anchor_signature: np.ndarray | None = None
    last_detections: list[Detection2D] = []

    def note_decoder(decoder: str) -> None:
        nonlocal decoder_used
        if decoder_used != "software":
            decoder_used = decoder

    async def read_sample(
        decoded: AsyncIterator[tuple[float, np.ndarray]],
    ) -> tuple[float, np.ndarray, bool, np.ndarray | None] | None:
        nonlocal anchor_signature
        sample = await anext(decoded, None)
        if sample is None:
            return None
        offset, frame = sample
        signature = _motion_signature(frame, osd_top) if gating_enabled else None
        gate = False
        if signature is not None and anchor_signature is not None:
            changed = float((np.abs(signature - anchor_signature) > _MOTION_PIXEL_DELTA).mean())
            gate = changed < min_change
        prepared = None
        if not gate:
            anchor_signature = signature
            if getattr(detector, "prepares_gpu_frames", False):
                prepared = await asyncio.to_thread(detector.prepare_frame, frame)
        return offset, frame, gate, prepared

    async def analyse_frame(
        offset: float, frame: np.ndarray, gate: bool, prepared: np.ndarray | None
    ) -> None:
        nonlocal frames, inferred, gated, last_detections
        if gate:
            # Unchanged scene: the same objects are still there, so re-affirm the previous
            # frame's detections to the tracker instead of paying for a second pass. This
            # keeps each track alive with an honest duration -- a track merely stopped
            # being fed would age out and a parked car would read as seen for one second
            # then gone -- and the crop is taken from this frame, which the gate has just
            # judged all but identical to the anchor.
            tracker.update(last_detections, offset, frame)
            gated += 1
        else:
            detections = (
                await detector.detect(frame, prepared=prepared)
                if prepared is not None
                else await detector.detect(frame)
            )
            if device := detector.device:
                inference_devices[device] = None
            tracker.update(detections, offset, frame)
            last_detections = detections
            inferred += 1
        frames += 1
        if progress and duration:
            progress("detection", min(0.95, offset / duration))

    try:
        decode_mode = "auto" if await settings.hardware_acceleration() else "cpu"
        geometry = (
            (recording.width, recording.height) if recording.width and recording.height else None
        )
        # Streamed, not buffered in chunks.
        #
        # This stage used to decode ten seconds at a time, close ffmpeg, then infer on the
        # buffered frames, because VAAPI and OpenVINO cannot both hold this iGPU. That
        # time-slicing is gone because the premise is: `select_hwaccel` now resolves every
        # decode in the process to software while inference owns the GPU, so there is no
        # VAAPI reader to keep away from. Chunking only bought seeks -- six ffmpeg launches
        # for a one-minute clip -- and it never covered the other stages that decode.
        # `aclosing` because this task is cancellable: the Cancel button and the heartbeat
        # both stop a running job by cancelling it, and an `async for` does not close its
        # iterator when an exception unwinds through it any more than when the body breaks.
        # Without this the decoder is abandoned with its ffmpeg child alive, and the Intel
        # media slot stays shut until the garbage collector gets to it.
        # Bound as `decoded`, emphatically not as `frames`: `frames` is the counter that
        # `analyse_frame` increments through `nonlocal`, and binding the generator to that
        # name replaced the counter with the generator for the whole scope.
        async with contextlib.aclosing(
            iter_frames(
                path,
                fps=sample_fps,
                frame_size=geometry,
                hwaccel=decode_mode,
                codec=recording.video_codec,
                on_decoder=note_decoder,
            )
        ) as decoded:
            sample = await read_sample(decoded)
            following = None
            try:
                while sample is not None:
                    # Only read and prepare the next frame. Inference, tracker updates
                    # and original-resolution crops stay strictly in decoded order.
                    if getattr(detector, "prepares_gpu_frames", False):
                        following = asyncio.create_task(read_sample(decoded))
                    await analyse_frame(*sample)
                    sample = await following if following else await read_sample(decoded)
                    following = None
            finally:
                if following is not None:
                    following.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await following  # finish the read before aclosing the decoder
    except DecodeError as exc:
        # Partial results from a damaged file are still worth keeping -- but "nothing at
        # all" is not a partial result, and a decoder that fell over is not evidence about
        # the file.
        #
        # The write phase below deletes every `tracked_objects` row for this recording
        # before inserting whatever the pass produced, so swallowing all three flavours of
        # DecodeError meant a wedged media stack silently emptied a recording's detections
        # and then marked the stage DONE at the current revision. Neither `pending_stages`
        # nor "reprocess outdated" looks at a stage in that state, so nothing would ever
        # revisit it -- a whole batch processed during one driver crash loop became
        # permanently vehicle-less with no error recorded anywhere.
        #
        # `_choose_thumbnail` already draws exactly this distinction a few hundred lines
        # above, using the same helper.
        # Three categories, not two. A decode that ended *cleanly* having produced
        # nothing is ffmpeg's verdict about the file -- it opened it, applied the filter
        # graph, reached the end of the range and found no frame -- and `is_empty_window`
        # exists to name exactly that. Treating it as a machine failure would keep a
        # genuinely empty clip failing and retrying forever instead of reaching COMPLETED
        # with the `source_unusable` verdict the metadata stage already gave it.
        if is_infrastructure_failure(exc) or (frames == 0 and not is_empty_window(exc)):
            raise StageError(
                f"detection decode produced no usable frames for {recording.filename} "
                f"({frames} frames read): {exc}"
            ) from exc
        log.warning(
            "detection ended early",
            file=recording.filename,
            frames=frames,
            error=str(exc),
        )
    except FFmpegError as exc:
        raise StageError(f"decode failed: {exc}") from exc

    tracks = tracker.finish(min_frames=int(settings.get_nowait("processing.track_min_frames")))

    keep_detections = bool(settings.get_nowait("advanced.keep_sparse_detections"))
    stride = max(1, int(settings.get_nowait("advanced.detection_store_stride")))
    quality = int(settings.get_nowait("general.thumbnail_quality"))

    # Position lookups and JPEG encoding first, both outside the write transaction. With
    # 410 tracks on a busy clip that is 410 encodes, and doing them after the delete meant
    # holding SQLite's write lock for all of it. See the longer note in stage_plates: the
    # same mistake there was costing whole recordings.
    # Cleared *before* the paths are built, not after.
    #
    # `_media_path` creates the parent directory as a side effect of naming a file, so
    # sweeping afterwards deleted the very directory the crops were about to be written
    # into -- and `_save_jpeg` no longer creates it, so `cv2.imwrite` returned False for
    # every one of them and every vehicle crop was silently lost. This run's crops replace
    # the last run's: the filenames are keyed on the tracker's `track_key`, which restarts
    # at 1 every run, so a rerun that finds fewer vehicles than the last one would
    # otherwise leave the tail files behind with no row referring to them.
    await _remove_media_dirs([_media_dir("vehicles", f"{recording.id:08d}")])

    fixes = await _fix_track(session, recording.id)
    unlocated = 0
    prepared: list[tuple[object, object, str | None]] = []
    pending_crops: list[tuple[int, np.ndarray, Path]] = []
    for track in tracks:
        # Located at the moment it was first seen, which is the offset the UI deep-links
        # to and the offset `first_seen_at` describes. Nothing here reuses one track's
        # answer for another: each is placed independently at its own time.
        located = fixes.at(track.first_offset_s)
        if located is None:
            unlocated += 1
        if track.best_crop is not None and track.best_crop.size:
            pending_crops.append(
                (
                    len(prepared),
                    track.best_crop,
                    _media_path("vehicles", f"{recording.id:08d}", f"{track.track_key:04d}.jpg"),
                )
            )
        prepared.append((track, located, None))
        log.debug(
            "located a tracked object",
            # Never persisted: one row per tracked vehicle would make log_entries the
            # largest table in the schema. It is here for a live trace at debug level.
            db_log=False,
            recording=recording.filename,
            camera=camera.key if camera else None,
            track_key=track.track_key,
            class_label=track.class_label,
            confidence=round(track.confidence_max, 3),
            first_offset_s=round(track.first_offset_s, 3),
            **(located.as_log() if located else {"gps_source": "none"}),
        )

    # One thread hop for every vehicle crop, rather than one per crop on the event loop.
    written = await _save_jpegs([(image, path) for _, image, path in pending_crops], quality)
    for (index, _image, _path), rel_path in zip(pending_crops, written):
        track, located, _ = prepared[index]
        prepared[index] = (track, located, rel_path)

    # Delete then insert, as one retryable unit. ``DELETE FROM tracked_objects WHERE
    # recording_id = ?`` opens this stage's transaction and is the other statement that
    # failed its way through all four attempts on a real recording. Everything it needs is
    # in ``prepared``, so a retry writes exactly the same rows.
    recording_id = recording.id

    async def write() -> None:
        # A rolled-back attempt expires the recording, including the clock used by
        # _moment below. An ordinary attribute read would try synchronous database I/O.
        if inspect(recording).expired:
            await session.refresh(recording)
        await session.execute(
            delete(TrackedObject).where(TrackedObject.recording_id == recording_id)
        )

        # Two passes, one flush. The flush used to sit inside this loop, purely to populate
        # `stored.id` for the detection rows below -- so a busy clip's 410 tracks became 410
        # separate single-row INSERTs, each a round trip through aiosqlite's connection
        # thread, all inside the one transaction that holds SQLite's write lock. Adding them
        # together lets SQLAlchemy batch the inserts and flush once. Same rows, same retry
        # semantics.
        objects: list[TrackedObject] = []
        for track, located, crop_path in prepared:
            stored = TrackedObject(
                recording_id=recording_id,
                # Deliberately not stamped here -- see _JOURNEY_ID_IS_DERIVED below.
                track_key=track.track_key,
                class_label=track.class_label,
                confidence_max=track.confidence_max,
                confidence_avg=track.confidence_avg,
                first_seen_offset_s=track.first_offset_s,
                last_seen_offset_s=track.last_offset_s,
                duration_s=track.duration_s,
                frame_count=track.frame_count,
                first_seen_at=_moment(recording, track.first_offset_s, located),
                # Its own offset, not a copy of the first. Both were stamped with the same
                # telemetry timestamp, so every track in the library claimed to have been
                # last seen at the instant it was first seen and every duration read as
                # zero in the timeline.
                last_seen_at=_moment(recording, track.last_offset_s, fixes.at(track.last_offset_s)),
                lat=located.lat if located else None,
                lon=located.lon if located else None,
                best_frame_offset_s=track.best_offset_s,
                best_bbox=list(track.best_box) if track.best_box else None,
                crop_path=crop_path,
            )
            objects.append(stored)

        session.add_all(objects)
        await session.flush()

        for (track, _located, _crop), stored in zip(prepared, objects):
            retained = set()
            if settings.get_nowait("plates.enabled"):
                retained = {
                    v.offset_s
                    for v in select_vehicle_views(
                        [
                            VehicleView(offset, (x, y, x + w, y + h), confidence)
                            for offset, confidence, x, y, w, h in track.samples
                        ],
                        int(settings.get_nowait("plates.max_ocr_per_track")),
                    )
                }
            for index, (offset, confidence, x, y, w, h) in enumerate(track.samples):
                if not ((keep_detections and index % stride == 0) or offset in retained):
                    continue
                session.add(
                    Detection(
                        tracked_object_id=stored.id,
                        recording_id=recording_id,
                        t_offset_s=offset,
                        class_label=track.class_label,
                        confidence=confidence,
                        x=x,
                        y=y,
                        w=w,
                        h=h,
                    )
                )

        recording.plate_revision = INVALIDATED_REVISION
        recording.plate_state = StageState.PENDING
        recording.plate_count = 0
        recording.vehicle_count = len(tracks)

    await write_with_retry(session, write, what=f"store detections for {recording.filename}")

    recording.detection_state = StageState.DONE
    if unlocated:
        log.info(
            "some sightings have no position",
            recording=recording.filename,
            unlocated=unlocated,
            of=len(tracks),
            fixes=len(fixes),
            reason=(
                "the recording has no GPS fix at all"
                if len(fixes) == 0
                else "no fix close enough in time to the detection"
            ),
        )
    return StageResult(
        "detection",
        True,
        stats={
            "frames_analysed": frames,
            # How the decode split between real inference and motion-gated re-affirmation.
            # `frames_inferred` is what actually cost model time; the gap between it and
            # `frames_analysed` is the saving. Both surfaced so the queue page can show the
            # gate working rather than leaving it an invisible behaviour.
            "frames_inferred": inferred,
            "frames_gated": gated,
            "tracks": len(tracks),
            # Surfaced rather than inferred from a null: "no location" and "we never
            # looked" are different answers and the recording page shows them differently.
            "gps_fixes": len(fixes),
            "tracks_without_position": unlocated,
            "device": " + ".join(inference_devices) or None,
            "decoder": decoder_used,
        },
    )


# --------------------------------------------------------------------------------------
# Stage 4 - licence plates
# --------------------------------------------------------------------------------------


# A close contest between different registrations is not reliable orientation evidence.
_ORIENTATION_MIN_MARGIN = 0.05
_ORIENTATION_MIN_CONFIDENCE = 0.80


class _PlateOrientation:
    """Compare both orientations per crop; never lock a recording from early guesses.

    A backwards read can fit a named format too. Counting two such reads as equal votes
    discarded a 0.999 correct read in favour of a 0.89 backwards one. The final recording
    vote then flipped previews independently of the text. Selection now belongs to each
    reading; the recording totals are diagnostics only.
    """

    def __init__(self) -> None:
        self.mirrored: bool | None = None
        self.last_read_mirrored = False
        self.last_margin = 0.0
        self._as_is = 0
        self._flipped = 0
        self._sampled = 0
        self._ambiguous = 0

    @staticmethod
    def _is_named_hit(text: str, confidence: float, region: str) -> bool:
        result = normalise(text, region=region)
        return (
            confidence >= _ORIENTATION_MIN_CONFIDENCE
            and result.matched
            and bool(result.plausible_states)
        )

    async def read(self, ocr, crop: np.ndarray, *, region: str) -> tuple[str, float]:
        as_is = await ocr.read(crop)
        flipped = await ocr.read(_flip(crop))
        self._sampled += 1
        candidates = [as_is, flipped]
        # SA preference is a soft prior, not an interstate exclusion. Use the full
        # catalogue to recognise strong interstate evidence, then prefer local formats
        # in close contests. A clearer interstate read must still be able to win.
        evidence_region = "AU" if region.upper() == "AU-SA" else region
        normalised = [normalise(text, region=evidence_region) for text, _ in candidates]
        named = [self._is_named_hit(*reading, evidence_region) for reading in candidates]
        # Regional shape is evidence, not proof. Penalise substitutions instead of giving
        # repaired text the same standing as an exact read. Keep OCR confidence itself raw.
        scores = [
            confidence
            - 0.02 * result.substitutions
            + (0.06 if region.upper() == "AU-SA" and "SA" in result.plausible_states else 0.0)
            for (_, confidence), result in zip(candidates, normalised, strict=True)
        ]
        winner = int(named[1]) if named[0] != named[1] else int(scores[1] > scores[0])
        self.last_margin = round(abs(scores[1] - scores[0]), 4)
        self.last_read_mirrored = bool(winner)
        different = normalised[0].normalised != normalised[1].normalised
        if named[0] == named[1] and different and self.last_margin < _ORIENTATION_MIN_MARGIN:
            self._ambiguous += 1
            self.resolve()
            return "", 0.0
        if named[winner]:
            if winner:
                self._flipped += 1
            else:
                self._as_is += 1
        self.resolve()
        return candidates[winner]

    def resolve(self) -> bool:
        """Describe the majority of clear reads, without changing any individual result."""
        self.mirrored = self._flipped > self._as_is
        return self.mirrored

    def describe(self) -> dict[str, object]:
        return {
            "mirrored": self.mirrored,
            "orientation_method": "per-crop-dual-ocr-v1",
            "votes_as_is": self._as_is,
            "votes_mirrored": self._flipped,
            "orientation_samples": self._sampled,
            "rejected_ambiguous_orientation": self._ambiguous,
        }


def _flip(crop: np.ndarray) -> np.ndarray:
    """Horizontally mirrored, contiguous because the recogniser wants a real array."""
    return np.ascontiguousarray(crop[:, ::-1])


def _readable(crop: np.ndarray | None, mirrored: bool) -> np.ndarray | None:
    """A crop the right way round for a human to look at.

    The orientation decision was applied to what the recogniser saw and to nothing else,
    so on a mirrored rear channel the OCR read ``S192DKX`` from a flipped copy while the
    preview beside it on the plate page was still the mirror image -- the plate backwards,
    with the text under it reading correctly, which looks like the *text* is wrong.

    Applied to the saved image only, and deliberately not to the frame. Detection,
    tracking and every stored bounding box stay in the source video's coordinate space,
    which is the space the player draws in; flipping the frame would put every box on the
    wrong side of it. A crop is a standalone picture with no coordinates in it, so turning
    it round costs nothing and changes nothing else.
    """
    if crop is None or not mirrored:
        return crop
    return _flip(crop)


@dataclass(slots=True)
class _PlateHit:
    """A confirmed read, held until the stage's single write phase at the end."""

    track: TrackedObject
    result: object
    vote: object
    #: Kept only when crops are being saved, since it is the one large field here.
    vehicle_crop: np.ndarray | None
    frames_checked: int = 1


# A stalled source read must release the decoder and remain a visible failed repair.
# This is a per-frame pipe timeout, not a deadline for the entire chronological pass.
_PLATE_FRAME_SEEK_TIMEOUT_S = 15.0


async def stage_plates(
    session: AsyncSession, recording: Recording, *, progress: ProgressCallback | None = None
) -> StageResult:
    """Read plates from tracked vehicles and upsert the plate database."""
    settings = get_settings_service()
    profile_key = validation_key()
    if not bool(settings.get_nowait("plates.enabled")):
        recording.plate_state = StageState.SKIPPED
        return StageResult("plates", True, "disabled")

    camera = await session.get(Camera, recording.camera_id) if recording.camera_id else None
    if not _should_analyse(recording, camera):
        recording.plate_state = StageState.SKIPPED
        return StageResult("plates", True, "rear camera analysis disabled")

    models = await _shared_plate_models()
    if models is None:
        # PENDING, not SKIPPED -- see the note in `stage_telemetry`.
        recording.plate_state = StageState.PENDING
        return StageResult("plates", True, "plate models unavailable", retryable=True)
    detector, ocr = models

    tracks = list(
        (
            await session.execute(
                select(TrackedObject).where(
                    TrackedObject.recording_id == recording.id,
                    TrackedObject.class_label.in_(["car", "truck", "bus", "motorcycle"]),
                )
            )
        ).scalars()
    )
    if not tracks:
        # No vehicles now does not mean no observations *stored*. This used to return here,
        # skipping the delete and the rollup refresh below, so a reprocess whose detection
        # pass found nothing left the previous run's plate observations in place -- with
        # `tracked_object_id` nulled by the foreign key, still carrying the coordinates and
        # offsets of tracks that no longer exist. `stage_summarise` then recounted them and
        # restored `plate_count`, so the recording went on advertising plates the current
        # analysis had never confirmed. That is precisely the stale-position defect
        # ``_STAGE_DEPENDENTS`` was introduced to end, reached through the one path that
        # bypassed the write phase.
        await _clear_plate_observations(session, recording)
        stamp_validation(recording, profile_key)
        recording.plate_state = StageState.DONE
        return StageResult("plates", True, "no vehicles to inspect")

    min_width = int(settings.get_nowait("plates.min_plate_width"))
    max_reads = int(settings.get_nowait("plates.max_ocr_per_track"))
    min_store = float(settings.get_nowait("plates.min_store_confidence"))
    save_crops = bool(settings.get_nowait("plates.save_crops"))
    region_setting = str(settings.get_nowait("plates.region"))

    # Read every plate first, write them all at the end.
    #
    # The delete used to sit here, at the top. It opens SQLite's write transaction, and
    # nothing commits until the stage returns, so the loop below -- an ffmpeg seek, a
    # detector pass and an OCR pass per tracked vehicle, up to 410 of them, about 150
    # seconds -- ran with the write lock held the entire time. Everything else that writes
    # queued behind it: the other worker's detection stage lost 150 seconds of finished GPU
    # work on its first write, the scheduler's reclaim task failed a third of the time, the
    # log sink stalled so the Logs page went quiet exactly when it was needed, and two
    # recordings burned all four attempts and were marked permanently failed for a reason
    # that had nothing to do with the footage. Two workers behaved as one.
    #
    # Holding results in memory costs little: only readings that beat min_store are kept,
    # which is around one track in a hundred.
    hits: list[_PlateHit] = []
    orientation = _PlateOrientation()
    store_unmatched = bool(settings.get_nowait("plates.store_unmatched"))
    # With no pattern catalogue there is nothing for a reading to fail to match, so the
    # gate below has to stand down.
    #
    # `plates.region` offers "No regional normalisation", described as "Raw OCR is always
    # kept regardless" -- and choosing it made `patterns_for_region` return no patterns, so
    # `normalise` reported `matched=False` for every reading and the unmatched gate (off by
    # default) discarded all of them. The setting that reads as "store what the model read"
    # silently turned plate storage off, and the stage reported success with every read
    # counted as `rejected_unmatched`. Refusing a reading for "matched no format" is
    # meaningless when no format exists to match.
    has_plate_patterns = bool(patterns_for_region(region_setting))
    rejected = 0
    decoders_used: set[str] = set()
    stored_crops = 0
    decoded_fallbacks = 0
    missing_frames = 0
    missing_reasons: dict[str, int] = {}
    missing_samples: list[dict[str, str | int | float | None]] = []
    decoded_frames = 0
    last_decoded_offset: float | None = None
    fps: float | None = None

    def missing_view(reason: str, track: TrackedObject, view: VehicleView | None = None) -> None:
        nonlocal missing_frames
        missing_frames += 1
        missing_reasons[reason] = missing_reasons.get(reason, 0) + 1
        # Keep diagnostics bounded on crowded clips, without plate text or GPS data.
        if len(missing_samples) < 20:
            missing_samples.append(
                {
                    "track_id": track.id,
                    "offset_s": view.offset_s if view else None,
                    "reason": reason,
                }
            )

    checked: dict[int, int] = {track.id: 0 for track in tracks}
    readings_by_track: dict[int, list[PlateReading]] = {track.id: [] for track in tracks}
    views_by_track: dict[int, list[VehicleView]] = {track.id: [] for track in tracks}
    rows = (
        await session.execute(
            select(
                Detection.tracked_object_id,
                Detection.t_offset_s,
                Detection.x,
                Detection.y,
                Detection.w,
                Detection.h,
                Detection.confidence,
            ).where(Detection.recording_id == recording.id)
        )
    ).all()
    for tid, offset, x, y, width, height, confidence in rows:
        if tid in views_by_track:
            views_by_track[tid].append(
                VehicleView(offset, (x, y, x + width, y + height), confidence)
            )

    async def read_view(track: TrackedObject, view: VehicleView, vehicle_crop: np.ndarray) -> None:
        nonlocal rejected
        checked[track.id] += 1
        boxes = await detector.detect(vehicle_crop, min_width_px=min_width)
        candidates: list[PlateReading] = []
        vehicle = _as_detection(*view.bbox, track.class_label, view.confidence)
        for plate_box, confidence in boxes:
            # A plate cut by the vehicle crop cannot supply all its characters. The
            # reported Jeep passed the old width gate while losing its leading glyphs.
            if plate_box[0] <= 0.001 or plate_box[2] >= 0.999:
                continue
            crop = crop_with_margin(vehicle_crop, plate_box)
            if crop is not None:
                candidates.append(
                    PlateReading(
                        raw_text="",
                        ocr_confidence=0.0,
                        detection_confidence=confidence,
                        bbox=plate_box_in_frame(vehicle, plate_box),
                        crop=crop,
                        offset_s=view.offset_s,
                    )
                )
        # At most two physical plate boxes per view. Neither box nor orientation
        # attempts count as additional independent frames.
        for reading in select_ocr_candidates(candidates, 2):
            text, confidence = await orientation.read(ocr, reading.crop, region=region_setting)
            reading.raw_text, reading.ocr_confidence = text, confidence
            reading.mirrored = orientation.last_read_mirrored
            reading.orientation_margin = orientation.last_margin
            if (
                has_plate_patterns
                and not normalise(text, region=region_setting).matched
                and not store_unmatched
            ):
                rejected += 1
                continue
            if confidence < max(min_store, 0.8):
                continue
            # Keep previews bounded; OCR and plate previews retain source pixels.
            if save_crops:
                import cv2

                h, w = vehicle_crop.shape[:2]
                scale = min(1.0, 640 / max(h, w))
                reading.vehicle_crop = (
                    cv2.resize(vehicle_crop, (max(1, round(w * scale)), max(1, round(h * scale))))
                    if scale < 1
                    else vehicle_crop
                )
            readings_by_track[track.id].append(reading)

    pending: list[tuple[VehicleView, TrackedObject]] = []
    for track in tracks:
        baseline = None
        if track.best_frame_offset_s is not None and track.best_bbox:
            baseline = VehicleView(
                track.best_frame_offset_s, tuple(track.best_bbox), track.confidence_max
            )
            views_by_track[track.id].append(baseline)
        views = select_vehicle_views(views_by_track[track.id], max_reads, baseline=baseline)
        if not views:
            missing_view("no_candidate_views", track)
            continue
        for view in views:
            if (
                view.offset_s == track.best_frame_offset_s
                and tuple(track.best_bbox or ()) == view.bbox
            ):
                image = await _load_jpeg(track.crop_path)
                if image is not None:
                    stored_crops += 1
                    await read_view(track, view, image)
                    continue
            pending.append((view, track))

    if pending:
        # One chronological decode per recording, not five random NFS/VAAPI seeks per
        # track. Only selected views enter the plate models; other frames are discarded.
        pending.sort(key=lambda item: item[0].offset_s)
        fps = sampling_rate([view for view, _ in pending])
        tolerance = 0.5 / fps + 1e-6
        path = await asyncio.to_thread(resolve_footage_path, recording.rel_path)
        cursor = 0
        try:
            async with contextlib.aclosing(
                iter_frames(
                    path,
                    fps=fps,
                    preserve_final_frame=True,
                    # Stored offsets use the decoded frame counter. FFmpeg's output
                    # timestamp cutoff can end earlier on damaged transport streams.
                    # Stop at the selected frame below, using the same counter instead.
                    frame_size=(recording.width, recording.height)
                    if recording.width and recording.height
                    else None,
                    hwaccel="auto" if await settings.hardware_acceleration() else "cpu",
                    codec=recording.video_codec,
                    timeout=_PLATE_FRAME_SEEK_TIMEOUT_S,
                    on_decoder=decoders_used.add,
                )
            ) as frames:
                async for offset, frame in frames:
                    decoded_frames += 1
                    last_decoded_offset = offset
                    while (
                        cursor < len(pending) and pending[cursor][0].offset_s <= offset + tolerance
                    ):
                        view, track = pending[cursor]
                        cursor += 1
                        if abs(view.offset_s - offset) > tolerance:
                            missing_view("outside_tolerance", track, view)
                            continue
                        image = crop_with_margin(frame, view.bbox, 0.0)
                        if image is None:
                            missing_view("empty_crop", track, view)
                            continue
                        decoded_fallbacks += 1
                        # Record the actual sampled frame time, including unusual old
                        # clocks that cannot be represented exactly at <=30 FPS.
                        await read_view(
                            track, VehicleView(offset, view.bbox, view.confidence), image
                        )
                    if progress:
                        progress("plates", cursor / len(pending))
                    if cursor == len(pending):
                        break
        except FFmpegError as exc:
            raise StageError(f"plate source-frame decode failed: {exc}") from exc
        for view, track in pending[cursor:]:
            missing_view("unread_tail", track, view)
    if missing_frames:
        # Never delete good historical observations or stamp a completed revision after
        # an incomplete source read. Normal worker retries/failure reporting own recovery.
        log.warning(
            "plate source frames incomplete",
            recording_id=recording.id,
            sample_fps=fps,
            decoded_frames=decoded_frames,
            last_decoded_offset_s=last_decoded_offset,
            selected_source_views=len(pending),
            last_requested_offset_s=pending[-1][0].offset_s if pending else None,
            missing_vehicle_frames=missing_frames,
            missing_reasons=missing_reasons,
            missing_samples=missing_samples,
        )
        reasons = ", ".join(f"{reason}={count}" for reason, count in missing_reasons.items())
        raise StageError(
            f"plate revalidation could not read {missing_frames} selected vehicle frames "
            f"({reasons}; last decoded offset={last_decoded_offset}, sample fps={fps})"
        )

    for track in tracks:
        readings = readings_by_track[track.id]
        vote = temporal_vote(
            readings,
            region=region_setting,
            min_confidence=min_store,
            store_unmatched=store_unmatched,
        )
        if vote is None:
            continue
        result = normalise(vote.best.raw_text, region=region_setting)
        hits.append(_PlateHit(track, result, vote, vote.best.vehicle_crop, checked[track.id]))

    # Recording-wide orientation is diagnostic only; previews follow each OCR reading.
    orientation.resolve()

    # Positions are resolved here, at the offset each plate was actually read from, rather
    # than copied off the track. The track's coordinate belongs to its *first* frame,
    # which on a vehicle followed for twenty seconds is up to twenty seconds and several
    # hundred metres from the frame the plate was legible in -- and the observation then
    # carried that as the place the plate was seen.
    fixes = await _fix_track(session, recording.id)
    placed = [(hit, fixes.at(float(hit.vote.best.offset_s))) for hit in hits]

    await _write_observations(session, recording, placed, set(), camera)

    stored = len(hits)
    recording.plate_count = stored
    stamp_validation(recording, profile_key)
    recording.plate_state = StageState.DONE
    return StageResult(
        "plates",
        True,
        stats={
            "observations": stored,
            "recognition_method": RECOGNITION_METHOD,
            "vehicle_frames_checked": sum(checked.values()),
            "multi_frame_observations": sum(hit.vote.vote_count > 1 for hit in hits),
            "single_frame_observations": sum(hit.vote.vote_count == 1 for hit in hits),
            "tracks": len(tracks),
            # All surfaced deliberately: "0 plates" is otherwise indistinguishable from
            # "read plenty and refused them all", the orientation vote is the kind of
            # automatic decision that must be visible when it goes wrong, and a sighting
            # with no location is a result rather than a gap.
            "rejected_unmatched": rejected,
            "stored_vehicle_crops": stored_crops,
            "decoded_vehicle_frames": decoded_fallbacks,
            "missing_vehicle_frames": missing_frames,
            "without_position": sum(1 for _, located in placed if located is None),
            "decoder": (
                "software"
                if "software" in decoders_used
                else "vaapi"
                if "vaapi" in decoders_used
                else None
            ),
            "device": "CPU" if any(checked.values()) else None,
            **orientation.describe(),
        },
    )


async def _settle_plate_io(operation):
    """Join filesystem work even if the stage is cancelled repeatedly."""
    task = asyncio.create_task(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


def _plate_generation_dirs(recording_id: int, paths: list[str | None]) -> list[Path]:
    """Recognise only this recording's new, uniquely owned crop directories."""
    generations: set[str] = set()
    for path in paths:
        if not path:
            continue
        parts = PurePosixPath(path).parts
        if (
            len(parts) == 4
            and parts[:2] == ("plates", f"recording_{recording_id:08d}")
            and len(parts[2]) == 32
            and all(char in "0123456789abcdef" for char in parts[2])
        ):
            generations.add(parts[2])
    return [
        _media_dir("plates", f"recording_{recording_id:08d}", generation)
        for generation in sorted(generations)
    ]


async def _prepare_plate_crops(
    placed: list, directory: Path
) -> list[tuple[str | None, str | None]]:
    settings = get_settings_service()
    paths: list[list[str | None]] = [[None, None] for _ in placed]
    if not bool(settings.get_nowait("plates.save_crops")):
        return [tuple(pair) for pair in paths]
    batch: list[tuple[np.ndarray, Path]] = []
    destinations: list[tuple[int, int]] = []
    for index, (hit, _located) in enumerate(placed):
        for slot, image in enumerate((hit.vote.best.crop, hit.vehicle_crop)):
            preview = _readable(image, hit.vote.best.mirrored)
            if preview is not None:
                batch.append((preview, directory / f"{index:04d}_{slot}.jpg"))
                destinations.append((index, slot))
    if batch:
        # No Plate ID is needed: both directory creation and all encoding/writes finish
        # before DELETE/upsert takes SQLite's writer lock. Unique names preserve old
        # previews until the replacement transaction has actually committed.
        await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
        written = await _save_jpegs(batch, int(settings.get_nowait("general.thumbnail_quality")))
        for (index, slot), path in zip(destinations, written, strict=True):
            paths[index][slot] = path
        if not any(path for pair in paths for path in pair):
            await _remove_media_dirs([directory])
    return [tuple(pair) for pair in paths]


async def _write_observations(
    session: AsyncSession,
    recording: Recording,
    placed: list,
    touched_plate_ids: set[int],
    camera: Camera | None,
) -> None:
    """Prepare images, then atomically replace the observations without filesystem I/O."""
    recording_id = recording.id
    directory = _media_dir("plates", f"recording_{recording_id:08d}", uuid.uuid4().hex)
    committed = False
    database_started = False
    orphaned_media: list[Path] = []
    retired_media: list[Path] = []
    crop_paths: list[tuple[str | None, str | None]] = []
    try:
        crop_paths = await _settle_plate_io(_prepare_plate_crops(placed, directory))

        async def write() -> None:
            # A database retry rolls back and expires ORM attributes. Reload them through
            # async queries before using them again; crop files are already complete.
            for row in [recording, camera, *(hit.track for hit, _ in placed)]:
                if row is not None and inspect(row).expired:
                    await session.refresh(row)
            # Refresh this list on retry; never delete an old generation before commit.
            old = (
                await session.execute(
                    select(
                        PlateObservation.plate_id,
                        PlateObservation.plate_crop_path,
                        PlateObservation.vehicle_crop_path,
                    ).where(PlateObservation.recording_id == recording_id)
                )
            ).all()
            touched_plate_ids.update(row[0] for row in old)
            retired_media[:] = _plate_generation_dirs(
                recording_id, [path for row in old for path in row[1:]]
            )
            orphaned_media.clear()
            await session.execute(
                delete(PlateObservation).where(PlateObservation.recording_id == recording_id)
            )
            await _insert_observations(
                session, recording, placed, touched_plate_ids, camera, crop_paths
            )
            await session.flush()
            await _refresh_plate_rollups(session, touched_plate_ids, orphaned_media)

        database_started = True
        await write_with_retry(session, write, what=f"store plates for {recording.filename}")
        committed = True
        await _settle_plate_io(_remove_media_dirs(orphaned_media + retired_media))
    finally:
        if not committed:
            safe_to_remove = not database_started
            if database_started:
                # A cancellation/connection error around commit has an uncertain outcome.
                # Settle rollback, then positively check the DB before deleting new files.
                # A failed verification preserves them for any rows that may have committed.
                try:
                    await _settle_plate_io(session.rollback())
                    prefix = relative_to_media(directory) + "/%"
                    referenced = await session.scalar(
                        select(PlateObservation.id)
                        .where(
                            PlateObservation.plate_crop_path.like(prefix)
                            | PlateObservation.vehicle_crop_path.like(prefix)
                        )
                        .limit(1)
                    )
                    safe_to_remove = referenced is None
                except BaseException:
                    safe_to_remove = False
            if safe_to_remove:
                await _settle_plate_io(_remove_media_dirs([directory]))


async def _insert_observations(
    session: AsyncSession,
    recording: Recording,
    placed: list,
    touched_plate_ids: set[int],
    camera: Camera | None,
    crop_paths: list[tuple[str | None, str | None]],
) -> None:
    """The database-only portion of the retryable observation replacement."""
    for (hit, located), (plate_crop_path, vehicle_crop_path) in zip(
        placed, crop_paths, strict=True
    ):
        track, vote, result = hit.track, hit.vote, hit.result
        mirrored = vote.best.mirrored
        plate = await _upsert_plate(session, result, vote.ocr_confidence)
        touched_plate_ids.add(plate.id)

        offset = float(vote.best.offset_s)
        session.add(
            PlateObservation(
                plate_id=plate.id,
                recording_id=recording.id,
                # Deliberately not stamped here -- see _JOURNEY_ID_IS_DERIVED below.
                camera_id=recording.camera_id,
                tracked_object_id=track.id,
                t_offset_s=offset,
                # The moment the plate was read, not the moment the vehicle first appeared.
                captured_at=_moment(recording, offset, located),
                first_seen_offset_s=track.first_seen_offset_s,
                last_seen_offset_s=track.last_seen_offset_s,
                raw_text=vote.best.raw_text,
                normalised_text=result.normalised,
                ocr_confidence=vote.ocr_confidence,
                detection_confidence=vote.detection_confidence,
                vote_count=vote.vote_count,
                lat=located.lat if located else None,
                lon=located.lon if located else None,
                plate_crop_path=plate_crop_path,
                vehicle_crop_path=vehicle_crop_path,
                # `mirrored` records that the saved crop was turned round relative to the
                # frame, so the box and the picture can never be read as being in the same
                # coordinate space by mistake.
                bbox={
                    "recognition_method": RECOGNITION_METHOD,
                    "supporting_frame_offsets_s": vote.supporting_offsets or [offset],
                    "frames_checked": hit.frames_checked,
                    "confirmation": "multi_frame" if vote.vote_count > 1 else "single_frame",
                    "box": list(vote.best.bbox),
                    "mirrored": mirrored,
                    "orientation_method": "per-crop-dual-ocr-v1",
                    "orientation_margin": vote.best.orientation_margin,
                    "normalisation_substitutions": result.substitutions,
                },
            )
        )

        log.info(
            "plate sighting recorded",
            recording=recording.filename,
            recording_id=recording.id,
            camera=camera.key if camera else None,
            plate=result.normalised,
            raw_text=vote.best.raw_text,
            ocr_confidence=round(vote.ocr_confidence, 3),
            detection_confidence=round(vote.detection_confidence, 3),
            votes=vote.vote_count,
            track_key=track.track_key,
            frame_offset_s=round(offset, 3),
            mirrored_preview=mirrored,
            **(located.as_log() if located else {"gps_source": "none"}),
        )


def _as_detection(x1, y1, x2, y2, label, confidence):
    from app.ai.detector import Detection2D  # local import keeps the module import graph flat

    return Detection2D(
        class_label=label,
        confidence=confidence,
        x=float(x1),
        y=float(y1),
        w=float(x2 - x1),
        h=float(y2 - y1),
    )


async def _upsert_plate(session: AsyncSession, result, confidence: float) -> Plate:
    """Find or create the plate identity for a normalised reading."""
    key = result.normalised or result.raw.upper()
    plate = (
        await session.execute(select(Plate).where(Plate.normalised_text == key))
    ).scalar_one_or_none()

    if plate is None:
        plate = Plate(
            normalised_text=key,
            display_text=result.display_text,
            region=result.state_hint,
            # Null pattern means the reading matched no known format. The UI shows that
            # as unverified rather than presenting a guess as a confirmed plate.
            pattern_name=result.pattern_name,
            best_confidence=confidence,
        )
        session.add(plate)
        await session.flush()
    elif confidence > plate.best_confidence:
        plate.best_confidence = confidence
        if result.pattern_name and not plate.pattern_name:
            plate.pattern_name = result.pattern_name
            plate.region = result.state_hint
    return plate


async def _clear_plate_observations(session: AsyncSession, recording: Recording) -> None:
    """Drop this recording's plate observations and refresh what they counted towards.

    The same three statements the normal write phase runs, for the paths that have nothing
    to put back. Kept together so "reprocessing replaces rather than accumulates" is true
    of every exit from the stage rather than only the busy one.
    """
    await _write_observations(session, recording, [], set(), None)
    recording.plate_count = 0


async def _refresh_plate_rollups(
    session: AsyncSession, plate_ids: set[int], orphaned_media: list[Path] | None = None
) -> None:
    """Recompute the stored counts for every plate this run touched.

    The caller passes the plates whose observations were *removed* as well as those
    written, which is the whole point: a plate that this recording no longer sees is
    exactly the one whose count is now wrong, and it is the one a "refresh what is here
    now" query cannot find.

    ``orphaned_media`` collects the media directories of plates this deleted, for the
    caller to remove once the transaction has committed. See the note at the collection
    site: this runs inside a retryable write phase, and an ``rmtree`` is not retryable.
    """
    if orphaned_media is None:
        orphaned_media = []
    orphaned: list[int] = []
    for plate_id in plate_ids:
        row = (
            await session.execute(
                select(
                    func.count(PlateObservation.id),
                    func.min(PlateObservation.captured_at),
                    func.max(PlateObservation.captured_at),
                    func.count(func.distinct(PlateObservation.journey_id)),
                    func.max(PlateObservation.ocr_confidence),
                ).where(PlateObservation.plate_id == plate_id)
            )
        ).one()
        plate = await session.get(Plate, plate_id)
        if plate is None:
            continue
        count = int(row[0] or 0)
        if count == 0 and not plate.flagged and not plate.dismissed and not plate.notes:
            # No observation anywhere refers to this plate any more, so it is a reading
            # that a reprocess corrected. Kept only if a user has invested something in it
            # -- a flag, dismissal, or note -- because deleting that is not ours to do.
            # A dismissal is an exclusion that must survive an analysis correction: if the
            # same false positive is seen again after reprocessing, it has to resolve to
            # this still-dismissed identity rather than silently returning to the Plates
            # page as a new record.
            orphaned.append(plate_id)
            continue
        plate.observation_count = count
        plate.first_seen_at = row[1]
        plate.last_seen_at = row[2]
        plate.journey_count = int(row[3] or 0)
        plate.best_confidence = float(row[4] or 0.0)

    if orphaned:
        await session.execute(delete(Plate).where(Plate.id.in_(orphaned)))
        # The directories are *named* here and removed by the caller, after the transaction
        # has committed. `_refresh_plate_rollups` runs inside `write_with_retry`, which
        # rolls back and re-runs its whole write phase on a database lock -- and an
        # `rmtree` cannot be rolled back. Deleting here would take the crops of a plate the
        # retry then decides to keep.
        orphaned_media.extend(_media_dir("plates", f"{plate_id:08d}") for plate_id in orphaned)
        log.info("removed plates left with no observations", count=len(orphaned))


# --------------------------------------------------------------------------------------
# Stage 5 - summarise
# --------------------------------------------------------------------------------------


async def stage_summarise(
    session: AsyncSession, recording: Recording, *, progress: ProgressCallback | None = None
) -> StageResult:
    """Roll up counts, attach a journey, and mark the recording finished."""
    vehicle_count = int(
        (
            await session.execute(
                select(func.count(TrackedObject.id)).where(
                    TrackedObject.recording_id == recording.id
                )
            )
        ).scalar()
        or 0
    )
    plate_count = int(
        (
            await session.execute(
                select(func.count(PlateObservation.id)).where(
                    PlateObservation.recording_id == recording.id
                )
            )
        ).scalar()
        or 0
    )

    # Completion is part of the same transaction as the journey refresh. Public derived
    # views deliberately exclude queued/processing recordings, while JourneyBuilder
    # excludes invalidated retained memberships. Mark this recording complete before
    # refreshing so the rebuilt rollup and its visibility become true atomically. A later
    # failure rolls this transaction back and the orchestrator records the failure instead.
    recording.processed_at = datetime.now(UTC)
    recording.state = RecordingState.COMPLETED
    recording.error_message = None
    recording.vehicle_count = vehicle_count
    recording.plate_count = plate_count

    # Detections and telemetry are written before the journey is known, and the pointer is
    # backfilled here -- by `assign_recording`, which calls `JourneyBuilder._attach` for
    # this recording and then `refresh`, which attaches the whole journey again. This stage
    # used to repeat the same three UPDATE statements a third time afterwards, on the
    # premise that the rows would otherwise be "orphaned from journey-scoped queries";
    # `_attach` has owned that pointer since it was introduced, and the test that guards
    # the behaviour asserts the outcome rather than this loop.
    journey = await JourneyBuilder().assign_recording(session, recording)

    return StageResult("summarise", True, stats={"journey_id": journey.id if journey else None})


STAGES: dict[str, Callable] = {
    "metadata": stage_inspect,
    "telemetry": stage_telemetry,
    "detection": stage_detect,
    "plates": stage_plates,
    "summarise": stage_summarise,
}

STAGE_ORDER: tuple[str, ...] = ("metadata", "telemetry", "detection", "plates", "summarise")
