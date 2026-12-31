import os
import re
import secrets
from fastapi import FastAPI, Depends
from app.dependencies import get_current_user_id
from fastapi.middleware.cors import CORSMiddleware
from app.config import settings
from app.database import engine, Base

# Reject broken production settings before any database action. Test and
# developer processes can use their own explicitly supplied isolated settings.
def validate_render_runtime(config):
    if not config.API_TOKEN.strip():
        raise RuntimeError("A private API token is required on Render.")
    if not config.DATABASE_URL.startswith(("postgres://", "postgresql://", "postgresql+")):
        raise RuntimeError("WORTH on Render needs PostgreSQL.")
    if config.ENVIRONMENT.strip().lower() in {"local", "demo", "testing", "test"}:
        raise RuntimeError("Local mode is unavailable on Render.")


if os.getenv("RENDER", "").lower() == "true":
    validate_render_runtime(settings)

# Import all models so they register with Base.metadata before create_all
import app.models  # noqa: F401

# Create tables on startup (for now, until Alembic is set up)
if settings.ENVIRONMENT != "testing":
    Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="WORTH API",
    description="Backend API for Personal Finance Tracker",
    version="1.0.0"
)

# Authentication Middleware
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse

EXEMPT_PATHS = {"/health", "/docs", "/openapi.json"}

@app.middleware("http")
async def bearer_token_auth(request: Request, call_next):
    if request.url.path in EXEMPT_PATHS:
        return await call_next(request)
    
    # Allow CORS preflight requests (OPTIONS) to pass without auth
    if request.method == "OPTIONS":
        return await call_next(request)

    TOKEN = settings.API_TOKEN
    auth = request.headers.get("authorization", "")
    if not TOKEN.strip() or not secrets.compare_digest(auth.encode(), f"Bearer {TOKEN}".encode()):
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

    return await call_next(request)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://finance-web-7xy2.onrender.com",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=True, 
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
def health_check():
    """
    Health check endpoint that does not touch the DB.
    Useful for scale-to-zero platforms like Render.
    """
    result = {"status": "healthy"}
    commit = os.getenv("RENDER_GIT_COMMIT", "")
    if re.fullmatch(r"[0-9a-fA-F]{8,64}", commit):
        result["release"] = commit[:8]
    return result

# Import and include routers
from app.routers import net_worth, holdings, goals, cashflow, analytics, crypto, monthly_plan, finance_plan, banks

app.include_router(net_worth.router)
app.include_router(holdings.router)
app.include_router(goals.router)
app.include_router(cashflow.router)
app.include_router(banks.router)
app.include_router(monthly_plan.router)
app.include_router(finance_plan.router)
app.include_router(analytics.router)
app.include_router(crypto.router)

import asyncio
from datetime import datetime
from app.database import SessionLocal
from app.services.analytics_service import AnalyticsService
import logging
import sys

# Local/testing runs must not create or append scheduler.log.
_environment_name = settings.ENVIRONMENT.strip().lower()
_is_local_runtime = (
    _environment_name in {"test", "testing", "local"}
    or settings.DATABASE_URL.startswith("sqlite")
)
_logging_handlers = [logging.StreamHandler(sys.stdout)]
if not _is_local_runtime:
    _logging_handlers.insert(0, logging.FileHandler("scheduler.log"))

# Configure logging for the active runtime.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=_logging_handlers,
)
# httpx INFO can include full wallet lookup URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Global status for health check
scheduler_status = {
    "last_run": None,
    "last_status": "initializing", 
    "last_error": None,
    "interval_minutes": 5,
    "stale_symbols": 0,
    "last_successful_price_update": None
}

app.state.scheduler_status = scheduler_status


async def refresh_and_capture(db, status):
    """Refresh sources independently. A partial valuation cannot seal a day."""
    from app.services.holdings_service import HoldingsService
    from app.utils.reporting import reporting_day

    holdings = HoldingsService(db, user_id=1)
    incomplete = []
    try:
        prices = await asyncio.wait_for(holdings.update_all_prices_async(), timeout=300)
        if prices.get("failed_count") or prices.get("stale_count"):
            incomplete.append("market prices")
        status["stale_symbols"] = prices.get("stale_count", 0)
        status["failed_symbols"] = prices.get("failed_symbols", [])
        if prices.get("updated_count", 0) > 0:
            status["last_successful_price_update"] = datetime.utcnow().isoformat()
    except Exception as exc:
        db.rollback()
        incomplete.append("market prices")
        logger.warning("Price refresh incomplete (%s)", type(exc).__name__)

    connections = holdings.get_trading212_connections()
    incomplete.extend(holdings.unavailable_trading212_platforms(connections))
    for account in connections:
        try:
            await asyncio.wait_for(
                holdings.sync_trading212_investments(
                    account["api_key_id"], account["api_secret_key"],
                    account_type=account["account_type"],
                ),
                timeout=300,
            )
        except Exception as exc:
            db.rollback()
            incomplete.append(account["platform"])
            logger.warning("Incomplete %s refresh (%s)", account["platform"], type(exc).__name__)

    analytics = AnalyticsService(db, user_id=1)
    analytics.capture_snapshot(scheduled=True, complete=not incomplete)
    status["last_run"] = datetime.utcnow().isoformat()
    status["last_status"] = "partial" if incomplete else "completed"
    status["last_error"] = ("Refresh incomplete · " + ", ".join(incomplete)
                            + ". Last available values shown.") if incomplete else None
    last_close = analytics.net_worth_service.last_daily_close(reporting_day())
    status["last_daily_close"] = last_close.isoformat() if last_close else None
    logger.info("Scheduled valuation %s. Last previous close %s. Missing sources %s.",
                status["last_status"], status["last_daily_close"], ", ".join(incomplete) or "none")

    # Retention is independent of the financial result.
    try:
        analytics.cleanup_history()
    except Exception as exc:
        db.rollback()
        logger.warning("History retention postponed (%s)", type(exc).__name__)


async def run_scheduler():
    """Take a valuation every five minutes, aligned to the clock."""
    while True:
        now = datetime.utcnow()
        await asyncio.sleep((5 - now.minute % 5) * 60 - now.second)
        scheduler_status["last_status"] = "running"
        try:
            with SessionLocal() as db:
                await refresh_and_capture(db, scheduler_status)
        except Exception as exc:
            logger.error("Scheduled refresh failed (%s)", type(exc).__name__)
            scheduler_status["last_status"] = "failed"
            scheduler_status["last_error"] = "Refresh failed. Last available values shown."


@app.get("/scheduler/status", dependencies=[Depends(get_current_user_id)])
def get_scheduler_status():
    """Check the health and status of the background price update scheduler"""
    return scheduler_status

@app.on_event("startup")
async def startup_event():
    # 1. Seed Default User (ID 1) if missing
    # This ensures local testing works immediately without manual DB setup
    try:
        db = SessionLocal()
        from app.models import User
        user = db.query(User).filter(User.id == 1).first()
        if not user:
            logger.info("Startup: Seeding default user (ID 1)...")
            default_user = User(
                id=1, 
                email="local@test.com", 
                preferences={"platform_colors": {}}
            )
            db.add(default_user)
            db.commit()
            logger.info("Startup: Default user seeded successfully.")
        db.close()
    except Exception as e:
        logger.error("Startup: Failed to seed user (%s)", type(e).__name__)

    # 2. Start Scheduler only for an explicitly enabled non-local runtime.
    if settings.ENABLE_SCHEDULER and not _is_local_runtime:
        logger.info("WORTH scheduler enabled, five-minute interval")
        app.state.scheduler_task = asyncio.create_task(run_scheduler())
    else:
        logger.info("Startup: Scheduler disabled for this runtime.")
