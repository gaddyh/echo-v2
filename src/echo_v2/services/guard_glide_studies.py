"""Durable, independent GLIDE quality studies over immutable judgment frames.

The existing review frame remains an audit record. The first Cognitive study
is an independent simple random sample from the cold-start census; only its
members count toward the study's queue and estimate. Subsequent studies use
prospective GLIDE draws without truncating or rewriting them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.services.guard_glide_monitor import BASELINE_CONFIDENCE, drift
from echo_v2.services.guard_glide_quality import (
    CONFIDENCE_LEVEL,
    TARGET_HALF_WIDTH,
    QualityUnit,
    glide_quality,
)
from echo_v2.services.guard_glide_study_design import frozen_members
from echo_v2.services.guard_quality_estimation import GuardQualityEstimationService
from echo_v2.services.guard_review_sampling import (
    COGNITIVE_DECISIONS,
    GUARD_BOUNDED_WINDOW_CUTOVER,
    GuardReviewSamplingService,
)

_logger = logging.getLogger(__name__)
WEEK = timedelta(days=7)
_GUARDS = ("cognitive", "newsletter")
_VERSION_FIELDS = (
    "analyzer_model",
    "analyzer_version",
    "analyzer_prompt_version",
    "judge_model",
    "judge_prompt_version",
)
_SELECTED = ("selected", "reviewed", "expired")


def version(row: dict[str, Any]) -> list[Any]:
    return [row[key] for key in _VERSION_FIELDS]


def classes_for(guard: str) -> tuple[str, ...]:
    return COGNITIVE_DECISIONS if guard == "cognitive" else ("true", "false")


class GuardGlideStudyService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        quality: GuardQualityEstimationService,
        sampling: GuardReviewSamplingService,
    ) -> None:
        self._sessions = session_factory
        self._quality = quality
        self._sampling = sampling

    async def _history(self, guard: str) -> list[dict[str, Any]]:
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text("""
                SELECT * FROM guard_glide_studies WHERE guard_type = :guard
                ORDER BY window_end
            """),
                        {"guard": guard},
                    )
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    async def _selected_labels(
        self,
        members: list[dict[str, Any]],
    ) -> tuple[list[QualityUnit], list[str], int]:
        ids = [m["sample_id"] for m in members if m["selected"]]
        statuses: dict[str, str] = {}
        if ids:
            async with self._sessions() as session:
                rows = (
                    (
                        await session.execute(
                            text("""
                    SELECT id::text AS sample_id, status
                    FROM guard_review_samples WHERE id::text = ANY(:ids)
                """),
                            {"ids": ids},
                        )
                    )
                    .mappings()
                    .all()
                )
                statuses = {row["sample_id"]: row["status"] for row in rows}
        reviewed = [sid for sid in ids if statuses.get(sid) == "reviewed"]
        labels = await self._quality._initial_labels(reviewed)
        exposed = await self._quality._exposed_sample_ids(reviewed)
        labels = {sid: label for sid, label in labels.items() if sid not in exposed}
        pending = [sid for sid in ids if statuses.get(sid) == "selected"]
        invalid = len(ids) - len(pending) - len(labels)
        units = [
            QualityUnit(
                analyzer=m["analyzer"],
                judge=m["judge"],
                probability=m["probability"],
                selected=m["selected"],
                label=labels.get(m["sample_id"]) if m["selected"] else None,
            )
            for m in members
        ]
        return units, pending, invalid

    async def run_loop(self) -> None:  # pragma: no cover - lifecycle loop
        while True:
            await self.tick()
            await asyncio.sleep(60)

    async def tick(self) -> None:
        """Receive completed frame sweeps and close studies promptly after labeling."""
        for guard in _GUARDS:
            try:
                await self._advance(guard, datetime.now(timezone.utc))
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("GLIDE study tick failed guard=%s", guard)

    async def _advance(self, guard: str, now: datetime) -> None:
        history = await self._history(guard)
        if history and history[-1]["completed_at"] is None:
            await self._complete(history)
            return
        previous = history[-1] if history else None
        start = previous["window_end"] if previous else GUARD_BOUNDED_WINDOW_CUTOVER
        sweep_cutoff = self._sampling.last_successful_sweep_at
        if sweep_cutoff is None:
            return
        end = start + WEEK if previous else sweep_cutoff
        if end > sweep_cutoff or end > now or end <= start:
            return
        from echo_v2.services.guard_newsletter_v2 import NEWSLETTER_V2_PROMPT_VERSION

        eligible, rows = await self._quality.glide_population(
            guard_type=guard,
            since=start,
            until=end,
            analyzer_prompt_version=NEWSLETTER_V2_PROMPT_VERSION
            if guard == "newsletter"
            else None,
        )
        if len(eligible) != len(rows):
            # A concurrent/unfinished frame sweep must not silently reduce N.
            return
        if not rows and not previous:
            return
        # Homogeneous model/prompt population. The newest version is selected
        # by time, not by human labels or observed accuracy.
        if rows:
            key = version(rows[-1])
        elif previous is not None:
            key = previous["version_key"]
        else:
            return
        same_version = [row for row in rows if version(row) == key]
        pilot = previous is None and guard == "cognitive"
        census = all(
            row["inclusion_probability"] == 1 and row["status"] in _SELECTED
            for row in same_version
        )
        if pilot and not census:
            # Cannot turn an existing probabilistic draw into SRS of all units.
            # No fallback that silently demands thousands of labels.
            _logger.warning("GLIDE pilot blocked: original frame is not a census")
            return
        seed = secrets.randbits(64)
        # Where prior draws are all p=1, an independent active draw can
        # replace that census for study purposes without touching audit rows.
        # Only use earlier, completed study labels as calibration.
        calibration = [
            QualityUnit(**unit)
            for study in history
            if study["version_key"] == key
            for unit in (study["observations"] or [])
            if unit["label"] is not None
        ]
        members = await asyncio.to_thread(
            frozen_members,
            same_version,
            seed=seed,
            pilot=pilot,
            redraw_census=bool(previous and calibration),
            calibration=calibration,
        )
        async with self._sessions() as session:
            await session.execute(
                text("""
                INSERT INTO guard_glide_studies
                    (guard_type, window_start, window_end, method, version_key,
                     excluded_versions, members, seed)
                VALUES (:guard, :start, :end, :method, CAST(:version AS jsonb),
                        :excluded, CAST(:members AS jsonb), :seed)
                ON CONFLICT DO NOTHING
            """),
                {
                    "guard": guard,
                    "start": start,
                    "end": end,
                    "method": "uniform_pilot" if pilot else "active",
                    "version": json.dumps(key),
                    "excluded": len(rows) - len(same_version),
                    "members": json.dumps(members),
                    "seed": str(seed),
                },
            )
            await session.commit()

    async def _complete(self, history: list[dict[str, Any]]) -> None:
        study = history[-1]
        units, pending, invalid = await self._selected_labels(study["members"])
        if pending:
            return
        classes = classes_for(study["guard_type"])
        uniform = study["method"] == "uniform_pilot"
        result = await asyncio.to_thread(
            glide_quality,
            units,
            classes,
            frame_complete=not invalid,
            uniform=uniform,
        )
        result["invalid_labels"] = invalid
        result["blind_labels"] = sum(u.label is not None for u in units)
        baseline = await asyncio.to_thread(
            glide_quality,
            units,
            classes,
            frame_complete=not invalid,
            uniform=uniform,
            confidence_level=BASELINE_CONFIDENCE,
        )
        # Reset at a model/prompt change. Empty weeks are not measurements;
        # an incomplete nonempty week blocks monitoring, rather than silently
        # discarding a potentially problematic outcome.
        segment = []
        for old in reversed(history[:-1]):
            if old["version_key"] != study["version_key"]:
                break
            if old["members"]:
                segment.append(old)
        segment.reverse()
        monitor: dict[str, Any] = {
            "available": False,
            "reason": "waiting_for_baseline_or_next_study",
        }
        if (
            segment
            and units
            and not invalid
            and all(s["observations"] is not None for s in segment)
        ):
            weeks = [
                [QualityUnit(**u) for u in old["observations"]]
                for old in segment[1:]
                if old["method"] == "active"
            ]
            weeks.append(units)
            monitor = await asyncio.to_thread(
                drift, segment[0]["baseline"], weeks, classes
            )
        async with self._sessions() as session:
            await session.execute(
                text("""
                UPDATE guard_glide_studies SET completed_at = now(),
                    result = CAST(:result AS jsonb), baseline = CAST(:baseline AS jsonb),
                    observations = CAST(:observations AS jsonb), monitor = CAST(:monitor AS jsonb)
                WHERE id = :id AND completed_at IS NULL
            """),
                {
                    "id": study["id"],
                    "result": json.dumps(result),
                    "baseline": json.dumps(baseline),
                    "monitor": json.dumps(monitor),
                    "observations": json.dumps(
                        [asdict(u) for u in units] if not invalid else None
                    ),
                },
            )
            await session.commit()

    async def status(self, guard: str) -> dict[str, Any]:
        history = await self._history(guard)
        if not history:
            return {"guard_type": guard, "state": "awaiting_frozen_frame"}
        study = history[-1]
        completed = [s for s in history if s["completed_at"] is not None]
        last = completed[-1] if completed else None
        # Keep the last completed estimate visible during blind review.
        result = dict(last["result"] or {}) if last else {}
        units: list[QualityUnit] = []
        pending: list[str] = []
        invalid = 0
        if study["completed_at"] is None:
            units, pending, invalid = await self._selected_labels(study["members"])
        else:
            units = [QualityUnit(**u) for u in (study["observations"] or [])]
        if study["completed_at"] is not None:
            invalid = int(result.get("invalid_labels", 0))
        result.update(
            {
                "guard_type": guard,
                "state": "reviewing" if study["completed_at"] is None else "collecting",
                "study_id": str(study["id"]),
                "study_start": study["window_start"].isoformat(),
                "study_end": study["window_end"].isoformat(),
                "next_cutoff": (study["window_end"] + WEEK).isoformat(),
                "method": study["method"],
                "eligible_population": len(study["members"]),
                "frame_missing": 0,
                "mixed_versions": bool(study["excluded_versions"]),
                "excluded_versions": study["excluded_versions"],
                "selected": sum(m["selected"] for m in study["members"]),
                "blind_labels": sum(u.label is not None for u in units)
                if study["completed_at"] is None
                else result.get("blind_labels", 0),
                "pending_or_nonblind": len(pending) + invalid,
                "invalid_labels": invalid,
                "next_sample_id": pending[0] if pending else None,
                "unit": "judged situation" if guard == "cognitive" else "judged window",
                "confidence_level": CONFIDENCE_LEVEL,
                "target_half_width": TARGET_HALF_WIDTH,
                "estimate_end": last["window_end"].isoformat() if last else None,
                "monitor": last["monitor"] if last else None,
                "sampling": {
                    "available": True,
                    "active_population": len(study["members"]),
                    "expected_reviews": sum(m["probability"] for m in study["members"]),
                    "selected_reviews": sum(m["selected"] for m in study["members"]),
                    "historical_population": 0,
                },
            }
        )
        # Never display counts from a different cohort as current progress.
        result["insufficient_information_labels"] = sum(
            u.label == "insufficient_information" for u in units
        )
        return result

    async def attention(self) -> list[dict[str, Any]]:
        alerts = []
        for guard in _GUARDS:
            history = await self._history(guard)
            completed = [s for s in history if s["completed_at"] is not None]
            if (
                not completed
                or history[-1]["version_key"] != completed[-1]["version_key"]
            ):
                continue
            for component, signal in (
                (completed[-1]["monitor"] or {}).get("components", {}).items()
            ):
                if signal.get("drift"):
                    alerts.append(
                        {
                            "guard_type": guard,
                            "component": component,
                            "error_lower_bound": signal["error_lower_bound"],
                            "baseline_error_upper_bound": signal[
                                "baseline_error_upper_bound"
                            ],
                        }
                    )
        return alerts
