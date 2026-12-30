# H.265 storage after analysis

Use **Settings → Storage → Replace analysed H.264 footage with verified H.265**. This setting is off by default. Enabling it authorises irreversible, lossy replacement on the configured writable footage mount. It is separate from retention deletion. Disabling it stops new conversions and interrupts encoding. It cannot restore completed originals.

The primary worker runs one low-priority encode at a time. It automatically picks up both previously analysed and newly completed clips, newest first. The analyser reads the original pixels for telemetry, plates and detection. The worker checks for active or queued jobs before encoding and again before publication. An active footage backup, queue pause or disabled setting cancels encoding. The camera and Wi-Fi transfer are unchanged.

## Idle Intel GPU

After hardware discovery and model warm-up, the primary analysis worker can borrow the Intel VAAPI encoder while the analysis queue is idle. This uses the detected render device and the existing hardware acceleration setting. OpenVINO and the encoder share the same media lock. New analysis work interrupts the hardware attempt and leaves the original eligible for another try. The encoder releases the lock after the child exits, before the CPU verification pass. A stuck child remains tracked by the media gate.

Q30 decoding stays on the CPU. The encoder uploads NV12 at the original colour range and starts at constant QP 28. A size or quality miss triggers one higher-effort Intel attempt using deeper frame prediction. It keeps QP 28 for a size miss and uses QP 27 for a quality miss. The first candidate that passes every check replaces the source. If neither qualifies, the original stays. A disabled or unavailable accelerator uses libx265 at CRF 27. Driver encode failures or timeouts trigger a ten-minute CPU fallback before another hardware attempt. This does not change the OpenVINO failure state.

## Eligibility and checks

* Require completed, present, settled H.264 MPEG-TS recordings with matching scanner metadata and no active job. Ignore protected, event, ignored, deleted, pending and ambiguous clips. Newly seen LockVideo names are recorded before camera folders are combined. Older clips whose lock provenance was lost cannot be distinguished from ordinary footage without a retained flag.
* Verify the mount, free space, regular file and scanner fingerprint. Use a unique hidden temporary file on the same filesystem. Only a progressive or unknown-field-order 8-bit 4:2:0 video with optional AAC is supported. Additional streams cause a skip.
* Preserve timing, frame dimensions, stream order, colour range and original audio packets. Check video timestamps and AAC packet hashes. Decode the candidate fully alongside the source and require every frame to match the count. Require mean SSIM of at least 0.97, no frame below 0.88 and at least 10% fewer bytes. These are quality safeguards. They cannot guarantee that every small detail remains readable.
* Recheck the recording and current source. Pin the original using a hard link, atomically rename the verified file at the existing path, then update the scanner stat, fingerprint and codec in the database. Preserve the recording ID, analysis, original timing and journey links. Verify both hashes again before releasing the original. If the filesystem lacks hard links or atomic rename, the original stays in place.
* Keep the hidden receipt next to the converted clip. It matches the old camera size to the new local size and modification time. An archived derivative never authorises deleting the SD-card original. Conflicting names or receipts block overwrite and reclamation. Download and lossless export may contain HEVC. Browsers without HEVC support use the H.264 compatibility stream.

## Monitoring and recovery

After three timed clips the panel estimates processing time left and shows a local finish time while converting. It averages the current encoder's timings among the last 64 conversions and skips. Each timing includes the safety checks, any retry and verification. The estimate accounts for the normal gap between clips and the active clip's elapsed time. It excludes errors, interrupted attempts and older untimed work. Queued analysis, backups, new recordings and a changing mix of footage can move the finish time.

The Storage panel and authenticated `GET /api/retention/hevc` report the active encoder, completed counts by encoder and cumulative bytes saved. Earlier conversions count as CPU jobs. The existing processing pause stops conversion too. A skip means the original was kept. A different source fingerprint allows a fresh decision. Inspect the `hevc_archives` row and worker logs before retrying an error.

A restart removes an interrupted encoding candidate. An interrupted publication before the SQL commit rolls back to the pinned original. After that commit, verification resumes before the original is released. Inconsistent paths, hashes or protection can require manual review. Preserve hidden `.hevc-*.original` and `.hevc-*.receipt` files. If investigating, disable conversion, record the recording ID and inspect the original and replacement against the hashes in the row's evidence. Do not remove a marker to bypass a conflict. Before rolling back to a build without archive support, disable camera ingestion, since older versions interpret smaller replacements as incomplete backups.

Tests cover scanner continuity, compatibility playback and export, interrupted commits, protection changes, backup deduplication and retention. Run `pytest tests/test_hevc*.py tests/test_ingest_hevc.py tests/test_playback.py` from the repository root with the backend on the module path and FFmpeg with libx265 installed.
