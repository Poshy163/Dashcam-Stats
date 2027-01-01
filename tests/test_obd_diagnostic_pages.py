"""Diagnostic pagination should never rebuild a chart, even on a late page."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, event, select

from app.db.models import OBDDiagnostic, OBDDrive
from app.db.session import get_engine, session_scope
from app.ingest.obd_bundle import store_validated_bundle, validate_bundle


async def test_drive_diagnostics_skip_sample_work_and_use_stable_order(
    client, app_config, db_session
):
    from test_obd_server_import import make_bundle

    drive_id = "audit_diagnostics"
    path = make_bundle(app_config.obd_verified_dir, drive_id)
    base = datetime(2026, 8, 8, tzinfo=UTC)
    async with session_scope() as session:
        await store_validated_bundle(session, validate_bundle(path, config=app_config))
        drive = await session.scalar(select(OBDDrive).where(OBDDrive.drive_id == drive_id))
        await session.execute(delete(OBDDiagnostic).where(OBDDiagnostic.drive_db_id == drive.id))
        for idx, when in enumerate([None, base, base, None, base + timedelta(seconds=1), base]):
            session.add(
                OBDDiagnostic(
                    drive_db_id=drive.id,
                    event_hash=f"tie-{idx}",
                    observed_at=when,
                    kind="connection",
                    payload_json={"index": idx},
                )
            )
            await session.flush()

    root = f"/api/obd/drives/{drive_id}"
    statements = []

    def record(_conn, _cursor, sql, *_args):
        statements.append(sql.lower())

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        pages = []
        for page in [1, 2, 3]:
            params = {"diagnostic_page_size": 2, "diagnostic_page": page}
            response = await client.get(f"{root}/diagnostics", params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {
                "diagnostic_total",
                "diagnostic_page",
                "diagnostic_pages",
                "diagnostics",
            }
            assert body["diagnostic_total"] == 6
            assert body["diagnostic_page"] == page
            assert body["diagnostic_pages"] == 3
            pages.append(body)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert not any("obd_samples" in sql or "journeys" in sql for sql in statements)
    assert [d["payload"]["index"] for page in pages for d in page["diagnostics"]] == [
        1,
        2,
        5,
        4,
        0,
        3,
    ]

    # The original series endpoint and a standalone diagnostic page agree.
    legacy = (await client.get(f"{root}/series", params=params)).json()
    assert {key: legacy[key] for key in body} == body
    window = {"start": base.isoformat(), "end": base.isoformat()}
    result = (await client.get(f"{root}/diagnostics", params=window)).json()
    assert [d["payload"]["index"] for d in result["diagnostics"]] == [1, 2, 5]
    for invalid in [
        {"start": "2026-08-08T00:00:00"},
        {"start": (base + timedelta(seconds=1)).isoformat(), "end": base.isoformat()},
        {"diagnostic_page": 0},
        {"diagnostic_page_size": 1001},
    ]:
        assert (await client.get(f"{root}/diagnostics", params=invalid)).status_code == 422
    assert (await client.get("/api/obd/drives/unknown/diagnostics")).status_code == 404
