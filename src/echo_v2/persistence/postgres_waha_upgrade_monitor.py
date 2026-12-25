"""Single-flight hourly WAHA monitor and persisted observations."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.services.waha_upgrade_monitor import WahaUpgradeProbe, annotate_observation

_logger = logging.getLogger(__name__)
_LOCK_ID = 46190456974


class PostgresWahaUpgradeMonitor:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        interval_seconds: float = 3600,
        heartbeat_timeout_seconds: float = 90,
        github_token: str = "",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("upgrade monitor interval must be positive")
        self._sessions = session_factory
        self._interval = interval_seconds
        self._heartbeat_timeout = heartbeat_timeout_seconds
        self._github_token = github_token
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def run_loop(self) -> None:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            probe = WahaUpgradeProbe(client, self._github_token)
            while True:
                try:
                    await self.check_once(probe)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.exception("WAHA upgrade monitor check failed")
                await asyncio.sleep(min(60, self._interval))

    async def check_once(self, probe: WahaUpgradeProbe) -> bool:
        now = self._clock()
        async with self._sessions() as session, session.begin():
            locked = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:lock_id)"),
                {"lock_id": _LOCK_ID},
            )
            if not locked:
                return False
            previous = await session.scalar(
                text("SELECT max(checked_at) FROM waha_upgrade_checks")
            )
            if (
                previous is not None
                and (now - previous).total_seconds() < self._interval
            ):
                return False
            since = previous or now - timedelta(seconds=self._interval)
            old_whatsapp = await session.scalar(
                text(
                    "SELECT observation->'whatsapp'->>'version' "
                    "FROM waha_upgrade_checks WHERE observation->'whatsapp'->>'version' IS NOT NULL "
                    "ORDER BY checked_at DESC LIMIT 1"
                )
            )
            old_wppconnect = await session.scalar(
                text(
                    "SELECT observation->'wppconnect'->>'version' FROM waha_upgrade_checks "
                    "WHERE observation->'wppconnect'->>'version' IS NOT NULL "
                    "ORDER BY checked_at DESC LIMIT 1"
                )
            )
            old_branches = await session.scalar(
                text(
                    "SELECT observation->'fork_branches'->'heads' FROM waha_upgrade_checks "
                    "WHERE jsonb_typeof(observation->'fork_branches'->'heads') = 'object' "
                    "ORDER BY checked_at DESC LIMIT 1"
                )
            )
            old_release = await session.scalar(
                text(
                    "SELECT observation->'waha_release'->>'version' FROM waha_upgrade_checks "
                    "WHERE observation->'waha_release'->>'version' IS NOT NULL "
                    "ORDER BY checked_at DESC LIMIT 1"
                )
            )
            repo_since = {
                row["repo"]: row["checked_at"]
                for row in (
                    await session.execute(
                        text(
                            "SELECT DISTINCT ON (r->>'repo') r->>'repo' AS repo, checked_at "
                            "FROM waha_upgrade_checks CROSS JOIN LATERAL "
                            "jsonb_array_elements(observation->'repositories') AS r "
                            "WHERE r->>'error' IS NULL ORDER BY r->>'repo', checked_at DESC"
                        )
                    )
                ).mappings()
            }
            observation = await asyncio.wait_for(
                probe.collect(since, repo_since), timeout=30
            )
            failures = (
                (
                    await session.execute(
                        text(
                            "SELECT count(DISTINCT session_name) FILTER (WHERE recovered_at IS NULL) "
                            "AS active, count(*) FILTER (WHERE created_at > :since AND created_at <= :now) AS new "
                            "FROM waha_session_failures WHERE category='upgrade_required'"
                        ),
                        {"since": since, "now": now},
                    )
                )
                .mappings()
                .one()
            )
            workers = [
                dict(row)
                for row in (
                    await session.execute(
                        text(
                            "SELECT worker_id, resources->>'waha_version' AS version, "
                            "(last_seen_at >= :fresh_after AND resources_observed_at >= :fresh_after) "
                            "IS TRUE AS fresh FROM waha_workers ORDER BY worker_id"
                        ),
                        {
                            "fresh_after": now
                            - timedelta(seconds=self._heartbeat_timeout)
                        },
                    )
                ).mappings()
            ]
            annotate_observation(
                observation,
                workers,
                old_whatsapp,
                old_branches,
                old_release,
                old_wppconnect,
            )
            await session.execute(
                text(
                    "INSERT INTO waha_upgrade_checks (checked_at, active_failures, new_failures, observation) "
                    "VALUES (:now, :active, :new, CAST(:observation AS jsonb))"
                ),
                {
                    "now": now,
                    "active": failures["active"],
                    "new": failures["new"],
                    "observation": json.dumps(observation),
                },
            )
            await session.execute(
                text("DELETE FROM waha_upgrade_checks WHERE checked_at < :cutoff"),
                {"cutoff": now - timedelta(days=30)},
            )
            _logger.info(
                "WAHA upgrade check recorded active=%s new=%s",
                failures["active"],
                failures["new"],
            )
        return True


async def read_upgrade_checks(
    session: AsyncSession,
    since: datetime,
) -> dict[str, Any]:
    last = (
        (
            await session.execute(
                text(
                    "SELECT checked_at, observation FROM waha_upgrade_checks ORDER BY checked_at DESC LIMIT 1"
                )
            )
        )
        .mappings()
        .first()
    )
    history = (
        await session.execute(
            text(
                "SELECT checked_at, active_failures, new_failures, observation FROM waha_upgrade_checks "
                "WHERE checked_at >= :since AND (active_failures > 0 OR new_failures > 0 OR observation->'whatsapp'->>'changed' = 'true' OR observation->'wppconnect'->>'changed' = 'true' OR observation->'waha_release'->>'changed' = 'true' OR observation->>'waha_update_available' = 'true') "
                "ORDER BY checked_at DESC LIMIT 720"
            ),
            {"since": since},
        )
    ).mappings()
    return {
        "available": True,
        "latest": dict(last) if last else None,
        "history": [dict(row) for row in history],
    }
