import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.archive import ARCHIVE_HEADER, PORTAL_ARCHIVE_LABEL, archive_period

from app.config import get_settings
from app.database import SessionLocal, init_models
from app.runtime import configure_runtime
from app.dependencies import get_sync_orchestrator
from app.repositories.admin_repository import AdminRepository
from app.routers import account_groups, accounts, alerts, archives, auth, ban, dashboard, gpt_deploy, kimi_deploy, models, notifications, pending, registered_models, submit, system, telegram
from app.services.alert_service import (
    DEFAULT_AZURE_SYNC_INTERVAL_MINUTES,
    DEFAULT_SYNC_INTERVAL_MINUTES,
    get_alert_config,
)
from app.services.bootstrap import ensure_admin_seeded
from app.services.owner_tag import apply_owner_tags
from app.services.incubation_service import (
    INCUBATION_JOB_ID,
    INCUBATION_QUOTA_JOB_ID,
    run_incubation_quota_watch,
    run_incubation_talk,
)
from app.services.sync_scheduler import AZURE_JOB_ID, NEWAPI_JOB_ID, bind_scheduler
from app.services.telegram_bot import setup_telegram_webhook

scheduler = AsyncIOScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_runtime()
    await init_models()

    async with SessionLocal() as session:
        await ensure_admin_seeded(AdminRepository(session), settings.admin_username, settings.admin_password)
        await apply_owner_tags(session)
        from app.services.join_enrollee_service import ensure_enrollees_seeded
        from app.services.submit_service import expire_stale, kick_auto_approve_queue

        await expire_stale(session, orphan_open=True)
        await ensure_enrollees_seeded(session)
        # Drains the backlog of every group whose toggle is on; a no-op when none are.
        await kick_auto_approve_queue(session)
        from app.services.service_principal_store import apply_join_emails

        await apply_join_emails(session)
        config = await get_alert_config(session)
    from app.services.az_cli_session import cleanup_stale_config_dirs

    cleanup_stale_config_dirs()
    newapi_minutes = int(config.get("sync_interval_minutes") or DEFAULT_SYNC_INTERVAL_MINUTES)
    azure_minutes = int(
        config.get("azure_sync_interval_minutes")
        or settings.azure_sync_interval_minutes
        or DEFAULT_AZURE_SYNC_INTERVAL_MINUTES
    )

    orchestrator = get_sync_orchestrator()
    bind_scheduler(scheduler)
    scheduler.add_job(
        orchestrator.sync_new_api_cycle,
        "interval",
        minutes=newapi_minutes,
        next_run_time=datetime.now(),
        id=NEWAPI_JOB_ID,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        orchestrator.sync_azure_all,
        "interval",
        minutes=azure_minutes,
        next_run_time=datetime.now() + timedelta(minutes=5),
        id=AZURE_JOB_ID,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_incubation_talk,
        "interval",
        minutes=3,
        next_run_time=datetime.now(),
        id=INCUBATION_JOB_ID,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_incubation_quota_watch,
        "interval",
        minutes=2,
        next_run_time=datetime.now(),
        id=INCUBATION_QUOTA_JOB_ID,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()

    await setup_telegram_webhook()
    from app.services.kimi_capacity import warmup_capacity

    asyncio.create_task(warmup_capacity())
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        from app.services.azure_inventory_cache import close_azure_inventory_cache
        from app.services.az_cli_session import cleanup_stale_config_dirs

        await close_azure_inventory_cache()
        cleanup_stale_config_dirs()


class ArchiveScopeMiddleware:
    """Apply X-Portal-Archive for the whole request. Writes stay read-only."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.decode("latin1").lower(): value.decode("latin1") for key, value in scope.get("headers", [])}
        raw = headers.get(ARCHIVE_HEADER, "").strip()
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        if raw and raw != PORTAL_ARCHIVE_LABEL:
            response = JSONResponse({"detail": "Unknown archive."}, status_code=400)
            await response(scope, receive, send)
            return
        reveal_key = method == "POST" and path.endswith("/api-key") and not path.endswith("/rotate-key")
        if raw and method not in {"GET", "HEAD", "OPTIONS"} and not reveal_key:
            response = JSONResponse({"detail": f"{PORTAL_ARCHIVE_LABEL} is read-only."}, status_code=403)
            await response(scope, receive, send)
            return
        token = archive_period.set(raw or None)
        try:
            await self.app(scope, receive, send)
        finally:
            archive_period.reset(token)


app = FastAPI(title="SB-AI", lifespan=lifespan)

app.add_middleware(ArchiveScopeMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(archives.router)
app.include_router(accounts.router)
app.include_router(alerts.router)
app.include_router(account_groups.router)
app.include_router(registered_models.router)
app.include_router(models.router)
app.include_router(dashboard.router)
app.include_router(kimi_deploy.router)
app.include_router(gpt_deploy.router)
app.include_router(submit.router)
app.include_router(pending.router)
app.include_router(ban.router)
app.include_router(notifications.router)
app.include_router(system.router)
app.include_router(telegram.router)


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}
