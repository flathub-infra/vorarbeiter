import logging
from contextlib import asynccontextmanager

import sentry_sdk
import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sentry_sdk.integrations.logging import LoggingIntegration

from app.config import settings
from app.logger import setup_logging
from app.middleware import LoggingMiddleware
from app.routes import (
    appstream_router,
    dashboard_router,
    diffoscope_router,
    flat_manager_webhooks_router,
    inactive_repos_router,
    merge_router,
    permission_assessment_router,
    pipelines_router,
    webhooks_router,
)

setup_logging()
logger = structlog.get_logger(__name__)

if settings.sentry_dsn:
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        traces_sample_rate=0.1,
        profile_session_sample_rate=0.1,
        profile_lifecycle="trace",
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
    )
    logger.info("Sentry integration initialized", dsn=settings.sentry_dsn)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Application startup")
    yield
    logger.info("Application shutdown")


app = FastAPI(lifespan=lifespan)
origins = [
    "https://flathub.org",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex="http://localhost(:.*)?",
    allow_credentials=True,
    allow_headers=["*"],
    expose_headers=["X-Inactive-Repos-Snapshot-Completed-At"],
)

app.add_middleware(LoggingMiddleware)

app.include_router(appstream_router)

app.include_router(dashboard_router)
app.include_router(diffoscope_router)
app.include_router(flat_manager_webhooks_router)
app.include_router(inactive_repos_router)
app.include_router(merge_router)
app.include_router(permission_assessment_router)
app.include_router(pipelines_router)
app.include_router(webhooks_router)
