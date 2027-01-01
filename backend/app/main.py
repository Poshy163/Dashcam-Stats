"""Application entrypoint.

One process serves the API, the built SPA and the background workers. That is deliberate:
the whole point of the deployment story is a single container with one port and no
external services.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from app.api.errors import install_error_handlers
from app.api.routes import (
    auth,
    content,
    heatmap,
    ingest,
    ingest_carplay_trace,
    ingest_maintenance,
    ingest_movement,
    media,
    obd_import,
    osd_debug,
    system,
)
from app.api.schemas import HealthOut
from app.auth import service
from app.auth.gate import AuthGate, authenticate, request_is_https
from app.auth.service import ensure_credential_loaded, require_login_setting, reset_auth_state
from app.config import get_config
from app.core import roles
from app.core.log_level import follow_log_level
from app.core.logging import (
    configure_logging,
    get_logger,
    install_db_sink,
    shutdown_db_sink,
)
from app.core.metrics import RequestTimingMiddleware, install_sql_timing, watch_event_loop
from app.core.settings_service import get_settings_service, init_settings_service
from app.core.settings_sync import SettingsSync
from app.core.supervisor import CpuAssistController, WorkerSupervisor, set_supervisor
from app.db.session import dispose_engine, get_session_factory, init_db
from app.ingest import maintenance, origin
from app.ingest.obd_reconciliation import reconcile_all_drives
from app.ingest.obd_storage import reconcile_orphan_bundles, recover_interrupted_validations
from app.ingest.poller import get_poller
from app.ingest.puller import reconcile_startup_in_awake_window
from app.ingest.status import hydrate_last_success
from app.workers import remote
from app.workers.scheduler import get_scheduler

log = get_logger(__name__)

#: Where the Vite build lands in the image. Absent in a backend-only dev run, which is
#: fine — the dev server proxies to this process instead.
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

DESCRIPTION = """
Self-hosted dashcam footage analysis.

Indexes recordings, recovers GPS and speed from the camera's burned-in overlay, detects
and tracks vehicles, reads licence plates, and groups everything into journeys.

**Telemetry caveat:** this footage carries no GPS metadata. Position, speed and time are
read by OCR from an on-screen overlay that updates once per second, so coordinates carry
the precision the camera prints (about 11 m) and *heading and distance are derived* from
consecutive fixes rather than measured. G-force and event markers do not exist in this
footage and are never reported.
""".strip()


async def _reconcile_obd_storage_after_startup() -> None:
    try:
        await reconcile_orphan_bundles()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("OBD storage reconciliation failed", error=str(exc))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config = get_config()
    config.ensure_dirs()
    configure_logging(config.log_level)
    log.info(
        "starting dashcam analyser",
        version=config.version,
        data_dir=str(config.data_dir),
        footage_dir=str(config.footage_dir),
    )

    await maintenance.initialize()
    await init_db()
    await init_settings_service(get_session_factory())
    # Live transfer counters stay memory-only, but "Last copied" is historical truth and
    # must survive a process restart. Hydrate it once here rather than querying the database
    # on every status poll.
    try:
        await hydrate_last_success()
    except Exception as exc:
        # Presentation history is not a startup dependency. A later successful copy still
        # populates this value in memory and the ingest history endpoint remains available.
        log.warning("could not hydrate the last successful ingest", error=str(exc))

    # Whether an account exists is answered from process state on every gated request, so
    # it is read once here rather than faulted in by whoever happens to knock first. The
    # reset in front of it matters for the restore path: a staged database is swapped in
    # by init_db above, and it may carry a different account from the one this process
    # started with.
    reset_auth_state()
    await ensure_credential_loaded()

    settings = get_settings_service()
    # The database log sink starts after settings so it honours the configured level from
    # the first entry rather than defaulting and then correcting itself.
    install_db_sink(get_session_factory(), min_level=await settings.log_level())

    # ...and `advanced.log_level` reaches the stdlib chain too, now and on every change.
    # See app.core.log_level for why both levels need wiring.
    unsubscribe_log_level = follow_log_level(settings)

    # OBD bundle validations interrupted by the last shutdown. Independent of analysis, and
    # quick; it used to sit between the queue's restore and the pool's start.
    recovered_validations = await recover_interrupted_validations()
    if recovered_validations:
        log.warning(
            "recovered interrupted OBD bundle validations",
            count=recovered_validations,
        )

    async with contextlib.AsyncExitStack() as stack:
        if roles.runs_analysis():
            # The worker pool, the scheduler, the models and the hardware probe. In the
            # `all` role they run here, as they always did; see app.workers.runtime for the
            # order inside and why it matters (the pause and the iGPU verdict are restored
            # before anything can claim a job or compile a model).
            from app.workers.runtime import analysis_runtime

            await stack.enter_async_context(analysis_runtime())
        else:
            # The `web` role. Analysis runs in a worker process; this one keeps only the map
            # warm-up, whose cache is this process's memory, and follows settings changes
            # the worker makes. See app.core.roles.
            await get_scheduler().start()
            stack.push_async_callback(get_scheduler().stop)
            sync = SettingsSync(settings)
            sync_task = asyncio.create_task(sync.run(), name="settings-sync")
            stack.callback(sync.close)
            stack.callback(sync_task.cancel)
            if config.spawn_worker:
                supervisor = WorkerSupervisor()
                set_supervisor(supervisor)
                supervisor.start()
                stack.callback(set_supervisor, None)
                # The optional CPU assist worker follows its setting from here on.
                cpu_assist = CpuAssistController()
                await cpu_assist.apply(
                    int(settings.get_nowait("processing.cpu_assist_workers") or 0)
                )
                stack.callback(
                    settings.subscribe(
                        cpu_assist.on_setting,
                        keys=("processing.cpu_assist_workers",),
                        name="cpu-assist",
                    )
                )

                async def stop_workers() -> None:
                    # Both at once: each needs most of Docker's ten-second grace to hand
                    # its jobs back, and stopping them in turn could take twice that.
                    await asyncio.gather(supervisor.stop(), cpu_assist.close())

                # Registered last so it runs first on the way out.
                stack.push_async_callback(stop_workers)

        # Radio recovery is a safety invariant, not an ingest feature toggle.  Reconcile a
        # process that died between disable and restore before the poller can start another
        # visit, even when ingest.enabled is currently false.  An offline unit leaves the
        # durable row active; the poller retries it before the next pull when the unit
        # returns.
        if not await reconcile_startup_in_awake_window():
            log.warning("an interrupted ingest radio transition remains pending")
        # Its own ticker rather than a scheduler task: the shared scheduler floors every
        # interval at thirty seconds, and the head unit is only on the network for a minute
        # or two while the engine runs.
        await get_poller().start()

        # Derived OBD lifecycle and gap projections are rebuildable. Reconcile old bundles
        # after the API becomes startable rather than making health wait on full-resolution
        # history; every newly stored bundle is reconciled synchronously as well.
        obd_reconcile = asyncio.create_task(reconcile_all_drives(), name="obd-reconciliation")
        obd_storage_reconcile = asyncio.create_task(
            _reconcile_obd_storage_after_startup(), name="obd-storage-reconciliation"
        )
        loop_watch = asyncio.create_task(watch_event_loop(), name="event-loop-watch")

        try:
            yield
        finally:
            log.info("shutting down")
            for task in (loop_watch, obd_reconcile, obd_storage_reconcile):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            await system.stop_overview()
            await get_poller().stop()
            await maintenance.shutdown()
            # Leaving the stack stops analysis (`all`) or the worker and the map warm-up
            # (`web`).

    with contextlib.suppress(Exception):
        unsubscribe_log_level()
    await shutdown_db_sink()
    await dispose_engine()


def create_app() -> FastAPI:
    config = get_config()
    app = FastAPI(
        title="Dashcam Analyser",
        description=DESCRIPTION,
        version=config.version,
        lifespan=lifespan,
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        # FastAPI registers this at the *root* by default, which would have been the one
        # route outside the gate's `/api` prefix rule. Nothing here uses OAuth, so rather
        # than carve out an exception the route simply does not exist.
        swagger_ui_oauth2_redirect_url=None,
    )

    app.add_middleware(AuthGate)
    # Added after the gate so it wraps it: a refused request is timed too, and the
    # Server-Timing header reaches the browser on every response. See app.core.metrics.
    app.add_middleware(RequestTimingMiddleware)
    install_sql_timing()

    # There is no CORS middleware here any more, and its absence is the tightening its own
    # comment asked for -- "tighten this before exposing the app beyond a private network"
    # is exactly the change being made.
    #
    # `allow_origins=["*"]` bought this application nothing. The SPA is served from this
    # same origin, so its requests were never subject to CORS at all, and the clients the
    # permissiveness was written for -- curl, a script on
    # another host -- are not browsers and have never been bound by it either. What it did
    # buy was a real hole in the default configuration: with sign-in off, any page the
    # owner happened to visit could read `/api/map/routes` and `/api/plates` straight out
    # of their browser, which is to say the home address and the plate list.

    install_error_handlers(app)

    app.include_router(auth.router)
    app.include_router(system.router)
    app.include_router(content.router)
    app.include_router(media.router)
    app.include_router(heatmap.router)
    app.include_router(osd_debug.router)
    app.include_router(ingest.router)
    app.include_router(ingest_movement.router)
    app.include_router(ingest_maintenance.router)
    app.include_router(ingest_carplay_trace.router)
    app.include_router(obd_import.router)

    @app.get("/health", response_model=HealthOut, tags=["health"])
    async def health() -> Response:
        """Component health, used by the Docker HEALTHCHECK.

        Returns a non-200 when something is genuinely broken. A healthcheck that always
        says 200 is worse than none — it turns a dead container into a silently dead one.
        """
        detail: dict[str, object] = {}
        database = "healthy"
        try:
            from sqlalchemy import text

            factory = get_session_factory()
            async with factory() as session:
                await session.execute(text("SELECT 1"))
        except Exception as exc:
            database = "unhealthy"
            detail["database_error"] = f"{type(exc).__name__}: {exc}"

        # From this process or, in the `web` role, from the worker's heartbeat: a worker
        # that stops reporting reads as unhealthy here, and the supervisor restarts it.
        pool = remote.pool_status()
        worker = "healthy" if pool["healthy"] else "unhealthy"
        scanner = "healthy" if remote.scheduler_healthy() else "unhealthy"
        detail["active_jobs"] = len(pool["active"])
        detail["workers"] = pool["worker_count"]
        process = remote.worker_process()
        if process is not None:
            detail["worker_process"] = {k: v for k, v in process.items() if k != "metrics"}

        # Never stat the footage path here. It is a hard NFS mount in production, and one
        # delayed metadata call inside the health endpoint blocks Uvicorn's only event loop.
        # The scanner reports mount availability without making UI liveness depend on the
        # storage server answering this request.

        # The Intel media slot, which is degraded rather than fatal on purpose. A stuck
        # ffmpeg child stops hardware decode and GPU inference but not the queue, and
        # returning 503 here would have Docker restart a container that is still working --
        # which is the loop this whole area exists to get out of.
        media = remote.media_health()
        detail["media"] = media
        detail["policy"] = remote.media_policy()

        components = {"database": database, "scanner": scanner, "worker": worker}
        unhealthy = [k for k, v in components.items() if v != "healthy"]
        status_text = "healthy" if not unhealthy else "degraded"
        if media.get("status") not in ("healthy", "unknown") and status_text == "healthy":
            status_text = "degraded"
        if database == "unhealthy":
            status_text = "unhealthy"

        # `/health` cannot be gated -- the Docker HEALTHCHECK runs `curl -fsS` with no
        # credentials, and a 401 there restarts the container forever. So when the app is
        # guarded, the *detail* goes instead: worker counts, the ffmpeg policy, the version
        # and raw database exception strings are free reconnaissance for anyone who finds
        # the hostname, and the healthcheck reads only the status code.
        payload = HealthOut(
            status=status_text,
            database=database,
            scanner=scanner,
            worker=worker,
            version=get_config().version,
            detail={} if require_login_setting() else detail,
        )
        return JSONResponse(
            status_code=200 if status_text != "unhealthy" else 503,
            content=payload.model_dump(mode="json"),
        )

    _mount_frontend(app)
    return app


#: What the SPA shell is allowed to be cached as, and it is the whole of the blank-screen
#: fix.
#:
#: Neither this file nor the assets carried a ``Cache-Control`` header at all, and "no
#: header" does not mean "do not cache" -- it means the browser guesses, and the guess in
#: every major browser is a fraction of the document's age since ``Last-Modified``. So an
#: ``index.html`` that had been deployed a while was cached for hours *without revalidating*.
#:
#: That is fatal for this particular file, because it is the only unhashed thing in the
#: build. Every page is a lazy chunk called ``Backup-CEsM9GNL.js`` and the hash changes with
#: the contents, so a stale shell asks the server for chunk filenames that no longer exist,
#: gets a 404, and React unmounts to a white screen. A manual refresh fixed it because a
#: refresh is precisely what forces the revalidation that should have been happening anyway.
#:
#: ``no-cache`` is not ``no-store``: the file may still be stored, it just may not be reused
#: without asking. The cost of asking is one request for about a kilobyte, and only on a
#: full page load -- moving between pages is client-side routing and does not fetch the
#: shell at all. (``FileResponse`` answers that request with a 200 rather than a 304;
#: Starlette only does conditional requests in ``StaticFiles``. Not worth machinery for a
#: file this size.)
SHELL_CACHE_CONTROL = "no-cache"

#: And the other half. The asset filenames contain a content hash, so a given URL's bytes
#: can never change -- which makes them safe to cache for a year and never revalidate. This
#: is what stops "revalidate the shell every navigation" from meaning "refetch everything".
ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"


def _build_tag(index: Path) -> str:
    """A short fingerprint of the built SPA, from the shell's own bytes.

    The shell is the right thing to hash rather than the app's version string: it names
    every content-hashed chunk in the build, so it changes exactly when what a browser
    needs to fetch changes -- and it does so for ``main`` builds too, which all carry the
    version "main" and would otherwise be indistinguishable from each other.
    """
    try:
        return hashlib.sha256(index.read_bytes()).hexdigest()[:8]
    except OSError:
        # A missing shell is already handled by the caller; an unreadable one just means
        # the head unit's URL goes back to being stable, which is what it was before.
        return ""


class _ImmutableAssets(StaticFiles):
    """Vite's hashed build output, served as permanently cacheable."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = ASSET_CACHE_CONTROL
        return response


def _mount_frontend(app: FastAPI) -> None:
    """Serve the built SPA at / without shadowing the API."""
    if not FRONTEND_DIST.is_dir():
        log.warning("frontend build not found; serving API only", path=str(FRONTEND_DIST))

        @app.get("/", include_in_schema=False)
        async def _no_ui() -> JSONResponse:
            return JSONResponse(
                {
                    "message": "Dashcam Analyser API is running, but the web UI was not built.",
                    "docs": "/api/docs",
                }
            )

        return

    assets = FRONTEND_DIST / "assets"
    if assets.is_dir():
        app.mount("/assets", _ImmutableAssets(directory=assets), name="assets")

    index = FRONTEND_DIST / "index.html"
    # Whatever the head unit is sent has to change when the build does. See `backup_url`.
    origin.set_build_tag(_build_tag(index))

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(request: Request, full_path: str) -> Response:
        # Client-side routes must deep-link, so unknown paths fall back to index.html.
        # API prefixes are excluded explicitly: without this a typo'd endpoint would
        # return the HTML shell with a 200 instead of a 404, which is maddening to debug.
        if full_path.startswith(("api/", "media/", "stream/", "health")):
            return JSONResponse({"detail": "Not found"}, status_code=404)

        # A browser has this app open, so it has just proved which address reaches it --
        # the one thing a bridged container cannot discover about itself, and the one the
        # dashcam's own browser needs in order to show the Backup page while a transfer
        # runs. Taken here rather than in middleware precisely because this route serves
        # the dashboard and nothing else: an API caller's idea of this app's address is
        # its own, and a caller's address may be a container name no car could resolve.
        # The learned address receives the master API key when the head unit opens its
        # display. A public shell request must not redirect that credential by supplying
        # an arbitrary Host header. Keep automatic discovery for keyless, open LAN installs.
        protected = require_login_setting() or service.api_key_enabled()
        if not protected or await authenticate(request) is not None:
            await origin.remember(
                "https" if request_is_https(request) else "http", request.headers.get("host", "")
            )

        redeemed = await _redeem_api_key(request, full_path)
        if redeemed is not None:
            return redeemed

        candidate = FRONTEND_DIST / full_path
        if (
            full_path
            and candidate.is_file()
            and candidate.resolve().is_relative_to(FRONTEND_DIST.resolve())
        ):
            # Unhashed root files -- the favicon, manifest, robots.txt -- so they get the
            # shell's treatment rather than the assets': revalidate, do not assume.
            return FileResponse(candidate, headers={"Cache-Control": SHELL_CACHE_CONTROL})
        return FileResponse(index, headers={"Cache-Control": SHELL_CACHE_CONTROL})


async def _redeem_api_key(request: Request, full_path: str) -> Response | None:
    """Trade a ``?k=`` in the URL for a cookie, and send the browser back without it.

    This is the whole of how the dashcam's head unit signs in. It is opened with
    ``am start -a android.intent.action.VIEW -d <url>`` and that URL is its only chance to
    present anything -- there is no keyboard in front of it, and no way to attach a header
    to a browser's first navigation.

    The redirect is the point, not politeness. Left in the address bar the key would be in
    the history of a screen that sits unlocked in a parked car, in the ``Referer`` of every
    tile the map loads, and in the URL the operator screenshots when something goes wrong.
    Redeeming it once and moving to the clean path keeps it to a single request.

    Returns None when there is no key to redeem, so the ordinary path is untouched.
    """
    presented = request.query_params.get(service.API_KEY_PARAM, "")
    if not presented:
        return None
    if await service.resolve_api_key(presented) is None:
        # Deliberately not an error page. A wrong key should land on the same login form as
        # no key at all -- telling the car's screen which of the two it was tells anyone
        # holding a guess the same thing.
        return None

    remaining = [
        (k, v) for k, v in request.query_params.multi_items() if k != service.API_KEY_PARAM
    ]
    query = urlencode(remaining)
    secure = request_is_https(request)
    response = RedirectResponse(f"/{full_path}{'?' + query if query else ''}", status_code=303)
    # This response carries the key as a Set-Cookie. Nothing may hold on to it.
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        service.SECURE_API_KEY_COOKIE_NAME if secure else service.API_KEY_COOKIE_NAME,
        presented,
        # No Max-Age. The key is a standing credential the operator revokes by blanking the
        # setting, not one that expires; the cookie lasting the browser session is enough,
        # and the unit is handed the URL again on the next transfer regardless.
        path="/",
        httponly=True,
        # Strict, unlike the session cookie. Nothing ever links into this app holding an
        # API key, so there is no inbound-link case to preserve -- and this cookie speaks
        # for the whole account with no password behind it.
        samesite="strict",
        secure=secure,
    )
    return response


app = create_app()


def main() -> None:
    import uvicorn

    config = get_config()
    uvicorn.run(
        "app.main:app",
        host=config.host,
        port=config.port,
        log_config=None,  # structlog owns logging; uvicorn's config would fight it
        access_log=False,
    )


if __name__ == "__main__":
    main()
