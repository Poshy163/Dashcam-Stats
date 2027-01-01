# Rehearse recovery without changing the running analyser

Use **Settings → Advanced → Backup and recovery** to inventory completed local snapshots. The inventory reads file metadata only. The latest date is a modification time. It provides no evidence of remote retention or restorability.

## Establish coverage

Record the schedule, destination, owner, last successful transfer and earliest usable recovery point for each item. Count a retention period as guaranteed only when the destination enforces it and a restore test supports the claim. An unscheduled copy is one recovery point with no guaranteed retention window.

| Item | What to preserve and check |
| --- | --- |
| Database | Choose **Create database backup** in Advanced settings, then **Download database backup** for that snapshot. Repeat a download with the same link. Store the standalone file outside the application host and compare its SHA-256 with the source. Never copy an active database without its WAL. PostgreSQL requires its own native backup and isolated restore procedure. |
| Settings and access | The database contains settings and private credential records. Restrict access to snapshots. Store the deployed revision, Compose configuration, secret references, mount layout and access recovery material separately. Do not attach them to support logs. |
| Footage | Back up the library including hidden files, original names, timestamps, protection markers and H.265 receipts. Preserve protected originals independently. Receipts do not contain the original video bytes. |
| Derived images | Include the media directory with plate and vehicle crops. Recreating crops may depend on a recording which has since been removed. |
| OBD records | Keep the verified logger bundles alongside the database. Database and bundle retention can differ. |

## Exercise a trusted SQLite snapshot

Run the script in a separate process with the matching image or backend environment. Use a private scratch filesystem with at least three times the snapshot size plus 512 MiB free. For an off-host rehearsal, mount copies of the assets read-only. For a database-only rehearsal omit all three media options.

```sh
python backend/scripts/check_recovery.py /backups/snapshot.db \
  --footage /library --media /derived --bundles /obd/verified --samples 3
```

The script copies the backup into a new private temporary directory and uses the real restore validator, cache reset and migration code there. It checks schema, integrity and relationships. It starts no web server, scanner, ingest, deletion or archive worker. The optional sample locations are inputs for read-only comparisons. The scratch directory is removed on normal exit. Never use **Stage restore for next restart** for a drill. That control replaces the live database on restart.

The report gives the copied file hash, schema versions, counts and sample results. Archive checks compare the receipt, file size, modification time and output hash. Protected or event samples check the recorded size and timestamp and absence of a replacement receipt. This does not prove byte identity of camera originals. OBD bundles are checked against their stored hash and size. Plate images must decode. Sample checks cover only the most recent matching rows. Exit 1 means the drill failed. Exit 2 indicates an asset mismatch. Exit 0 can still include **no_candidates** or **not_requested**. Record these as gaps. Save the report and snapshot identity outside the host, including the retention commitment or its absence.

## Reconcile an older database with a newer share

1. Preserve both states first. Record their times, application versions and hashes. Keep the production database, newer footage and outstanding archive sidecars intact.
2. Restore to separate storage with network access to the camera disabled. Keep the original share read-only. Use a clone for any scanning or repairs. Disable ingest, cleanup, all deletion rules and H.265 replacement in the clone before starting services.
3. Compare recording paths, sizes, timestamps, protection markers and receipt evidence. A row describing H.264 alongside a newer H.265 file needs reconciliation. Never discard the newer file to match the older row. Preserve pinned originals and incomplete swaps for review. Missing files can be historical. Keep their analysis.
4. Compare journey links, OBD hashes, protected samples and crops. Review new files in a read-only inventory before indexing a writable clone. Rebuild only missing derived data with retained inputs. Do not treat an archive receipt as authority to delete anything on the camera.
5. Take a second snapshot of the reconciled clone. Plan a controlled cutover with the previous database available for rollback. Verify counts, playback, worker health and backup behaviour before enabling any destructive policy again.

## Resumable SQLite exports

Authenticated `POST /api/system/database/backup` creates and verifies one local snapshot. Concurrent requests to the web process share that job. After a disconnect, refresh Advanced settings or check the `downloads` list in `GET /api/system/database` before starting another. The most recent five prepared downloads are listed. Existing snapshots are retained. The SQLite copy holds a consistent read transaction in WAL mode so concurrent writes can continue without restarting the copy. It releases the reader before validation. Keep spare space for WAL growth during the copy. Each prepared export has a companion `.download` file binding the recorded file identity to the published checksum.

Use `GET /api/system/database/backup/{id}` with the returned ID for subsequent downloads. The previous unversioned GET has been retired. Download clients can request a byte range with the original ETag in If-Range. Verify the final file against the displayed SHA-256. Copying or changing an export may invalidate the link. A server-side snapshot alone provides no protection against losing the host.
