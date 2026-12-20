#!/usr/bin/env python3

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx2 as httpx
import sentry_sdk
import structlog
from sentry_sdk.integrations.logging import LoggingIntegration

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings
from app.logger import setup_logging

COMMANDS = (
    "inactive-repos-refresh",
    "prune-beta",
    "prune-stable",
    "webhook-deliveries-reconcile",
)


def setup_observability() -> None:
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


async def prune_repo(repo: str) -> dict[str, Any]:
    url = f"{settings.flat_manager_url}/api/v1/prune"
    headers = {"Authorization": f"Bearer {settings.flat_manager_token}"}

    async with httpx.AsyncClient(timeout=180.0) as client:
        response = await client.post(url, headers=headers, json={"repo": repo})
        if response.status_code == 504:
            return {
                "status": "completed",
                "status_code": 504,
                "detail": response.text,
            }
        response.raise_for_status()

    result = response.json()
    if isinstance(result, dict):
        return result

    return {"result": result}


async def refresh_inactive_repos() -> dict[str, Any]:
    from sqlalchemy import select

    from app.database import get_db
    from app.models import InactiveRepoSnapshot
    from app.pipelines.build import advisory_xact_lock
    from app.services.inactive_repos import (
        InactiveRepoIssueSync,
        InactiveRepoIssueSyncResult,
        InactiveRepoScanner,
        publish_snapshot,
    )

    try:
        scan = await InactiveRepoScanner().scan()
        async with get_db() as db:
            published = await publish_snapshot(db, scan)
        async with get_db() as db:
            await advisory_xact_lock(db, "inactive-repo-issues")
            newer = await db.scalar(
                select(InactiveRepoSnapshot.organization).where(
                    InactiveRepoSnapshot.organization == scan.organization,
                    InactiveRepoSnapshot.scan_started_at > scan.scan_started_at,
                )
            )
            issues = (
                InactiveRepoIssueSyncResult()
                if newer
                else await InactiveRepoIssueSync().sync(scan)
            )
    except Exception as error:
        structlog.get_logger(__name__).exception("Inactive repository refresh failed")
        sentry_sdk.capture_exception(error)
        raise

    return {
        "status": "completed",
        "organization": scan.organization,
        "scan_started_at": scan.scan_started_at.isoformat(),
        "scan_completed_at": scan.scan_completed_at.isoformat(),
        "repositories_seen": scan.repositories_seen,
        "repositories_checked": scan.repositories_checked,
        "repositories_at_pr_threshold": scan.repositories_at_pr_threshold,
        "repositories_unobservable": len(scan.unobservable_repositories),
        "automatic_candidates": len(scan.automatic_candidates),
        "published": published,
        "issues_opened": len(issues.opened),
        "issues_closed": len(issues.closed),
        "issues_failed": len(issues.failed),
    }


async def reconcile_webhook_deliveries() -> dict[str, Any]:
    from app.services import webhook_reconciler

    try:
        return await webhook_reconciler.reconcile_webhook_deliveries()
    except Exception as error:
        structlog.get_logger(__name__).exception(
            "Webhook delivery reconciliation failed"
        )
        sentry_sdk.capture_exception(error)
        raise


async def close_flat_manager_client() -> None:
    from app.utils import flat_manager

    if flat_manager._client is None:
        return

    await flat_manager._client.close()
    flat_manager._client = None


async def dispatch(command: str) -> dict[str, Any]:
    match command:
        case "inactive-repos-refresh":
            return await refresh_inactive_repos()
        case "prune-beta":
            return await prune_repo("beta")
        case "prune-stable":
            return await prune_repo("stable")
        case "webhook-deliveries-reconcile":
            return await reconcile_webhook_deliveries()

    raise ValueError(f"Unknown command: {command}")


async def run(command: str) -> dict[str, Any]:
    try:
        return await dispatch(command)
    finally:
        await close_flat_manager_client()


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute pipeline operations")
    parser.add_argument(
        "command",
        choices=COMMANDS,
        help="Which operation to run",
    )

    args = parser.parse_args()
    setup_observability()
    result = asyncio.run(run(args.command))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
