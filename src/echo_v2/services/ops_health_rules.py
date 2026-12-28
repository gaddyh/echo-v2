"""Explicit, configurable health rules for the Echo Operations Center.

Health is derived from the assembled snapshot — never merely from "the
API responded". Each rule explains why it was raised and which worker,
user or subsystem is affected. The overall status is the worst rule
severity; sections that failed to load degrade the overall status too.

All thresholds come from :class:`OpsCenterSettings` (env-configurable;
defaults documented in the dashboard). Rules are deliberately conservative
about normal transient behavior: a single failed retry, a short lease
expiry, an idle child or a RECOVERED historical failure never raises an
issue.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from echo_v2.services.ops_center_service import OpsCenterSettings

__all__ = ["HealthIssue", "OpsHealthRules", "overall_status"]

_CRITICAL = "critical"
_WARNING = "warning"


@dataclass(frozen=True)
class HealthIssue:
    """One raised health issue with its cause and scope."""

    severity: str  # "critical" | "warning"
    category: str
    subsystem: str
    message: str
    worker_id: str | None = None
    user_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "subsystem": self.subsystem,
            "message": self.message,
            "worker_id": self.worker_id,
            "user_id": self.user_id,
        }


@dataclass
class _Issues:
    items: list[HealthIssue] = field(default_factory=list)

    def add(
        self,
        severity: str,
        category: str,
        subsystem: str,
        message: str,
        worker_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        self.items.append(
            HealthIssue(
                severity=severity,
                category=category,
                subsystem=subsystem,
                message=message,
                worker_id=worker_id,
                user_id=user_id,
            )
        )


class OpsHealthRules:
    def __init__(self, settings: OpsCenterSettings | None = None) -> None:
        self._settings = settings or OpsCenterSettings()

    def evaluate(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Evaluate all rules against an assembled operations snapshot."""
        sections = snapshot.get("sections", {})
        issues = _Issues()
        self._infrastructure(sections, issues)
        self._waha_upgrade(sections, issues)
        self._verification(sections, issues)
        self._connection_health(sections, issues)
        self._message_delivery(sections, issues)
        self._agent_delivery(sections, issues)
        self._analysis(sections, issues)
        self._notifications(sections, issues)
        for signal in snapshot.get("glide_drift", []):
            issues.add(
                _WARNING,
                "glide_quality_drift",
                "ai_quality",
                f"GLIDE {signal['guard_type']} {signal['component']}: "
                "statistically significant quality drop of at least 2 percentage points.",
            )
        unavailable = sorted(
            name
            for name, data in sections.items()
            if isinstance(data, dict) and data.get("available") is False
        )
        return {
            "status": overall_status(issues.items, unavailable),
            "issues": [issue.as_dict() for issue in issues.items],
            "unavailable_sections": unavailable,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }

    # -- infrastructure ---------------------------------------------------------

    def _infrastructure(self, sections: dict[str, Any], issues: _Issues) -> None:
        waha = sections.get("waha_infrastructure") or {}
        if not waha.get("available"):
            return
        for worker in waha.get("workers", []):
            wid = worker["worker_id"]
            if worker["derived_availability"] == "offline":
                issues.add(
                    _CRITICAL,
                    "worker_offline",
                    "waha_infrastructure",
                    f"Worker {wid} heartbeat is stale (no registration for "
                    f"{_fmt(worker['heartbeat_age_seconds'])}); sessions "
                    "assigned to it are not being managed.",
                    worker_id=wid,
                )
            elif worker["derived_availability"] == "degraded":
                issues.add(
                    _WARNING,
                    "worker_degraded",
                    "waha_infrastructure",
                    f"Worker {wid} reports degraded health.",
                    worker_id=wid,
                )
            mismatch = worker.get("session_count_mismatch")
            if mismatch is not None and mismatch > 0:
                issues.add(
                    _WARNING,
                    "session_count_mismatch",
                    "waha_infrastructure",
                    f"Worker {wid}: Echo-assigned {worker['assigned_sessions']} "
                    f"vs agent-reported {worker['reported_active_sessions']} "
                    "active sessions.",
                    worker_id=wid,
                )
        summary = waha.get("worker_summary", {})
        if summary.get("capacity_exhausted"):
            issues.add(
                _WARNING,
                "capacity_exhausted",
                "waha_infrastructure",
                "All eligible WAHA workers are at capacity — new onboarding "
                "cannot be allocated.",
            )
        # Resource telemetry: missing is unknown (never an issue by
        # itself); approaching configured limits is a warning.
        for worker in waha.get("workers", []):
            resources = worker.get("resources") or {}
            disk_total = resources.get("disk_total_bytes")
            disk_used = resources.get("disk_used_bytes")
            if (
                disk_total
                and disk_used is not None
                and disk_total > 0
                and disk_used / disk_total >= 0.85
            ):
                issues.add(
                    _WARNING,
                    "disk_utilization",
                    "waha_infrastructure",
                    f"Worker {worker['worker_id']} disk usage at "
                    f"{round(disk_used / disk_total * 100, 1)}%.",
                    worker_id=worker["worker_id"],
                )

    def _waha_upgrade(self, sections: dict[str, Any], issues: _Issues) -> None:
        # Active upgrade-required session failures raise per-user errors
        # through _connection_health (with user, reason, downtime and
        # required action); this fleet-level count is not repeated here.
        if "waha_upgrade_monitor" not in sections:
            return
        monitor = sections.get("waha_upgrade_monitor") or {}
        latest = monitor.get("latest") or {}
        observation = latest.get("observation") or {}
        if (observation.get("whatsapp") or {}).get("changed") is True:
            issues.add(
                _WARNING,
                "whatsapp_version_changed",
                "waha_upgrade_monitor",
                "A new WhatsApp Web version was observed. Check compatibility.",
            )
        if (observation.get("wppconnect") or {}).get("changed") is True:
            issues.add(
                _WARNING,
                "whatsapp_registry_changed",
                "waha_upgrade_monitor",
                "WPPConnect reports a new WhatsApp Web registry version (may be alpha/beta); live rollout is not confirmed.",
            )
        if (observation.get("waha_release") or {}).get(
            "changed"
        ) is True or observation.get("waha_update_available") is True:
            issues.add(
                _WARNING,
                "waha_release_available",
                "waha_upgrade_monitor",
                "WAHA release changed or a newer release is available. Validate in Lab; compatibility fix not yet proven.",
            )

    # -- message delivery ---------------------------------------------------------

    def _verification(self, sections: dict[str, Any], issues: _Issues) -> None:
        """Connected-but-unverified sessions are explicitly not operational.

        WhatsApp connected, account identity available, child verified and
        Guard monitoring active are separate states: a child whose session
        is connected but whose account identity has not yet been verified
        is NOT being monitored (activation gates on verification), so this
        is actionable — either identity reporting is missing or a wrong
        account was linked.

        Owner-designated exemptions (``verification_exempt_user_ids``,
        e.g. the owner's own canary account that is intentionally
        connected without a guardian link) never raise the warning —
        verification itself is unaffected, only the Ops Center warning
        is suppressed for those accounts.
        """
        users = sections.get("users") or {}
        if not users.get("available"):
            return
        exempt = self._settings.verification_exempt_user_ids
        for user in users.get("users", []):
            if not user.get("whatsapp_connected"):
                continue
            if user.get("child_verified"):
                continue
            if user["user_id"] in exempt:
                continue
            name = user.get("display_name") or user["user_id"][:8]
            if user.get("provider") == "waha" and not user.get(
                "account_identity_available"
            ):
                issues.add(
                    _WARNING,
                    "awaiting_account_identity",
                    "users",
                    f"{name}: WAHA session connected but the agent has not "
                    "reported the account identity — verification pending; "
                    "Guard is NOT active. Check the agent version/reporting "
                    "or re-drive get_status.",
                    user_id=user["user_id"],
                )
            else:
                issues.add(
                    _WARNING,
                    "awaiting_account_verification",
                    "users",
                    f"{name}: WhatsApp connected but the child account is "
                    "not verified — Guard is NOT active. If a wrong account "
                    "was linked, unlink it from the phone and re-pair.",
                    user_id=user["user_id"],
                )

    def _connection_health(self, sections: dict[str, Any], issues: _Issues) -> None:
        """Connection health: CONFIRMED socket failures are red errors;
        an unverified connection is a separate yellow warning, never a
        failure.

        Confirmed failures are evaluated from the connection's own
        lifecycle evidence — the persisted status and (WAHA) the session
        socket status — INDEPENDENTLY of worker and ingestion health,
        which classify ahead of the connection dimension in the
        users-table ``monitoring_health`` and would otherwise mask a
        confirmed failure: ``blocked``/``suspended``/``degraded`` and a
        non-connected session state while the connection says connected
        are confirmed failures; ``pairing_required`` on a connection
        that was established before (WAHA: a durable verified-working
        stamp; Baileys: the last-authenticated evidence the auth-loss
        notification uses) is a re-pairing failure, while a connection
        that never authenticated is INITIAL pairing — an onboarding
        warning, never a confirmed failure. WAHA rows are enriched with
        their durable ``waha_session_failures`` record (failure reason,
        downtime since occurrence, category-based required action), and
        an active record whose user row did not raise a confirmed
        failure still raises on its own (unassigned sessions have no
        user row at all).

        Self-recoverable reconnects escalate only when they exceed the
        existing recovery threshold AND the connection was established
        (a reconnection, not initial onboarding): WAHA through the
        stale connecting-sessions mechanism, Baileys through the
        connector's reconnect status age. A stalled reconnect never
        double-alerts with an active failure record for the same
        session — the record's error already carries that failure and
        its downtime.

        Everything is derived from the live snapshot on every read, so
        issues clear automatically upon verified recovery (a WORKING
        observation for WAHA records, a status transition for the
        statuses); no state is persisted and connection lifecycle /
        notification logic is unchanged. The per-user errors replace the
        former fleet-level upgrade-required count and the client-side
        pairing-count row (one alert per failure, never two).
        """
        waha = sections.get("waha_infrastructure") or {}
        records: list[dict[str, Any]] = []
        if waha.get("available"):
            records = (waha.get("session_failures") or {}).get("active") or []
        records_by_user: dict[str, dict[str, Any]] = {}
        records_by_session: dict[str, dict[str, Any]] = {}
        unattributed: list[dict[str, Any]] = []
        for record in records:
            if record.get("user_id"):
                records_by_user[record["user_id"]] = record
            else:
                unattributed.append(record)
            if record.get("session"):
                records_by_session[record["session"]] = record
        stale_threshold = self._settings.waha_connecting_stale_seconds
        raised_users: set[str] = set()
        users = sections.get("users") or {}
        if users.get("available"):
            for user in users.get("users", []):
                name = user.get("display_name") or str(user["user_id"])[:8]
                provider = user.get("provider") or "unknown"
                status = user.get("persisted_status")
                socket_status = user.get("socket_status")
                age = user.get("status_age_seconds")
                established = (
                    user.get("last_verified_working_at") is not None
                    if provider == "waha"
                    else user.get("last_authenticated_at") is not None
                )
                if user.get("monitoring_health") == "connection_unverified":
                    issues.add(
                        _WARNING,
                        "connection_unverified",
                        "users",
                        f"{name} ({provider}): WhatsApp connection status is "
                        f"{status} but unverified — no message activity, "
                        "status change or verified-working stamp within the "
                        "freshness window "
                        f"({_fmt(self._settings.connection_activity_freshness_seconds)}); "
                        "unknown freshness, NOT a confirmed failure. Clears "
                        "automatically once the connection is verified.",
                        user_id=user["user_id"],
                    )
                if status in ("blocked", "suspended", "degraded"):
                    raised_users.add(user["user_id"])
                    issues.add(
                        _CRITICAL,
                        "disconnected",
                        "users",
                        _connection_failure_message(
                            name,
                            provider,
                            f"Connection status: {status}",
                            records_by_user.pop(user["user_id"], None),
                            age,
                            "investigate",
                        ),
                        user_id=user["user_id"],
                    )
                elif status == "pairing_required":
                    if established:
                        raised_users.add(user["user_id"])
                        issues.add(
                            _CRITICAL,
                            "awaiting_pairing",
                            "users",
                            _connection_failure_message(
                                name,
                                provider,
                                "Device pairing required",
                                records_by_user.pop(user["user_id"], None),
                                age,
                                "parent must re-pair",
                            ),
                            user_id=user["user_id"],
                        )
                    else:
                        issues.add(
                            _WARNING,
                            "initial_pairing",
                            "users",
                            f"{name} ({provider}): initial device pairing "
                            f"pending for {_fmt(age)} — onboarding, not a "
                            "confirmed connection failure.",
                            user_id=user["user_id"],
                        )
                elif (
                    status == "connected"
                    and socket_status is not None
                    and socket_status != "connected"
                ):
                    raised_users.add(user["user_id"])
                    issues.add(
                        _CRITICAL,
                        "disconnected",
                        "users",
                        _connection_failure_message(
                            name,
                            provider,
                            f"Session status: {socket_status}",
                            records_by_user.pop(user["user_id"], None),
                            age,
                            "investigate",
                        ),
                        user_id=user["user_id"],
                    )
                elif (
                    provider == "baileys"
                    and status in ("provisioning", "connecting")
                    and established
                    and age is not None
                    and age > stale_threshold
                ):
                    raised_users.add(user["user_id"])
                    issues.add(
                        _CRITICAL,
                        "connecting_stale",
                        "users",
                        f"{name} ({provider}): reconnect stalled — connection "
                        f"status {status} for {_fmt(age)}, beyond the "
                        f"{_fmt(stale_threshold)} recovery threshold. Required "
                        "action: investigate the connector reconnect.",
                        user_id=user["user_id"],
                    )
        for record in (*records_by_user.values(), *unattributed):
            issues.add(
                _CRITICAL,
                "awaiting_pairing"
                if record.get("category") == "repair_required"
                else "disconnected",
                "waha_infrastructure",
                _session_failure_message(record),
                user_id=record.get("user_id"),
                worker_id=record.get("worker_id"),
            )
        connecting = waha.get("connecting_sessions") or {}
        for item in connecting.get("sessions") or []:
            if not item.get("stale") or not item.get("established"):
                continue
            # One alert per session: an active failure record already
            # carries this session's failure and its downtime, and a
            # user row that raised a confirmed failure covers the same
            # connection.
            if item.get("session") in records_by_session:
                continue
            if item.get("user_id") in raised_users:
                continue
            name = item.get("display_name") or item.get("session") or "session"
            issues.add(
                _CRITICAL,
                "connecting_stale",
                "waha_infrastructure",
                f"{name} (WAHA): session reconnecting for "
                f"{_fmt(item.get('connecting_seconds'))} — self-recovery "
                f"exceeded the {_fmt(connecting.get('stale_threshold_seconds'))} "
                "threshold. Required action: investigate the worker/session "
                "reconnect.",
                user_id=item.get("user_id"),
                worker_id=item.get("worker_id"),
            )

    def _message_delivery(self, sections: dict[str, Any], issues: _Issues) -> None:
        ingestion = sections.get("ingestion") or {}
        if ingestion.get("available"):
            waha = ingestion.get("waha_inbox", {})
            current = waha.get("current", {})
            exhausted = current.get("failed_exhausted") or 0
            if exhausted > 0:
                issues.add(
                    _CRITICAL,
                    "inbox_retries_exhausted",
                    "ingestion",
                    f"{exhausted} WAHA inbox message(s) exhausted retries "
                    f"(max {self._settings.waha_message_max_attempts}) and "
                    "will never be processed — requires intervention.",
                )
            oldest = current.get("oldest_pending_at")
            if oldest is not None:
                age = _age_seconds(oldest)
                if (
                    age is not None
                    and age > self._settings.inbox_backlog_warning_seconds
                ):
                    issues.add(
                        _WARNING,
                        "inbox_backlog_aging",
                        "ingestion",
                        f"WAHA inbox backlog oldest message is "
                        f"{_fmt(age)} old (warning threshold "
                        f"{_fmt(self._settings.inbox_backlog_warning_seconds)}).",
                    )
            expired = current.get("expired_leases") or 0
            if expired > 0:
                issues.add(
                    _WARNING,
                    "expired_leases",
                    "ingestion",
                    f"{expired} WAHA inbox row(s) hold expired processing "
                    "leases beyond the recovery window — check consumer "
                    "health.",
                )
            # Agent-reported backlog growth: compare the worker's current
            # pending against the value an hour ago (ops_metrics gauges
            # where available are surfaced by the workers section).
            for worker in (sections.get("waha_infrastructure") or {}).get(
                "workers", []
            ):
                pending = worker.get("reported_pending_backlog")
                if (
                    pending
                    and pending > 0
                    and (worker.get("derived_availability") == "healthy")
                ):
                    issues.add(
                        _WARNING,
                        "agent_backlog",
                        "ingestion",
                        f"Worker {worker['worker_id']} reports "
                        f"{pending} undelivered local message(s).",
                        worker_id=worker["worker_id"],
                    )
        media = sections.get("media") or {}
        if media.get("available"):
            oldest_pending = media.get("oldest_pending_at")
            if oldest_pending is not None:
                age = _age_seconds(oldest_pending)
                if age is not None and age > self._settings.media_url_expiry_seconds:
                    issues.add(
                        _CRITICAL,
                        "media_backlog_url_expiry",
                        "media",
                        f"Oldest pending media enrichment is {_fmt(age)} "
                        "old — WhatsApp media download URLs may have "
                        "expired, making retrieval impossible.",
                    )

    def _agent_delivery(self, sections: dict[str, Any], issues: _Issues) -> None:
        """Agent-reported delivery health (worker → Echo, agent 1.1).

        Independent from Echo-side inbox processing (``_message_delivery``)
        and from worker availability. Only ACTIVE problems raise issues:
        parked messages are terminal (the agent will not retry them —
        operator intervention), retries in progress and session scan
        errors are warnings. Recovered historical retries are never
        issues, missing telemetry (pre-1.1 agents) is unknown — never
        an issue, never healthy. Message inactivity is not a delivery
        failure: idle sessions (no attempts, nothing pending) raise
        nothing.
        """
        delivery = sections.get("waha_delivery") or {}
        if not delivery.get("available"):
            return
        for item in delivery.get("sessions", []):
            state = item.get("state")
            scope = {
                "user_id": item.get("user_id"),
                "worker_id": item.get("worker_id"),
            }
            label = item.get("display_name") or item.get("session") or "session"
            if state == "terminal":
                issues.add(
                    _CRITICAL,
                    "agent_delivery_parked",
                    "waha_delivery",
                    f"{label}: {item.get('parked')} message(s) parked on worker "
                    f"{item.get('worker_id')} — terminal delivery failure "
                    "(validation-rejected or oversized; the agent will not "
                    "retry them). Requires intervention on the worker.",
                    **scope,
                )
            elif state == "retrying":
                issues.add(
                    _WARNING,
                    "agent_delivery_retrying",
                    "waha_delivery",
                    f"{label}: delivery retries in progress on worker "
                    f"{item.get('worker_id')} "
                    f"({item.get('consecutive_failed_cycles')} consecutive "
                    "failed cycle(s)) — temporary; watch for recovery.",
                    **scope,
                )
            elif state == "degraded":
                issues.add(
                    _WARNING,
                    "agent_delivery_scan_error",
                    "waha_delivery",
                    f"{label}: the worker cannot read this session's local "
                    f"storage ({item.get('scan_error')}) — delivery "
                    "telemetry and backlog for the session are affected.",
                    **scope,
                )

    # -- analysis ---------------------------------------------------------------------

    def _analysis(self, sections: dict[str, Any], issues: _Issues) -> None:
        guard = sections.get("guard_analysis") or {}
        if not guard.get("available"):
            return
        scheduled = guard.get("scheduled", {})
        overdue = scheduled.get("significantly_overdue") or 0
        if overdue > 0:
            issues.add(
                _WARNING,
                "analysis_overdue",
                "guard_analysis",
                f"{overdue} Guard chat(s) are due for analysis more than "
                f"{_fmt(self._settings.analysis_overdue_seconds)} ago.",
            )
        elif (
            scheduled.get("overdue") or 0
        ) > self._settings.analysis_backlog_threshold:
            issues.add(
                _WARNING,
                "analysis_backlog_growing",
                "guard_analysis",
                f"{scheduled.get('overdue')} Guard chats are due for "
                "analysis — the scheduled-analysis backlog is growing.",
            )
        failures = 0
        for row in guard.get("analysis_events", []):
            if row.get("event_name") == "guard.analysis.failed":
                failures += row.get("count") or 0
        # Only UNRECOVERED failures affect the overall status: a failure
        # counts while its chat is still in the failure-retry loop; once
        # the chat recovers (or is resolved operationally) its windowed
        # failures remain statistics and never raise an issue on their
        # own. A single failed retry — or a resolved incident storm — is
        # not an active analyzer problem.
        unrecovered = guard.get("unrecovered_analysis_failures") or 0
        if unrecovered >= self._settings.analyzer_failure_threshold:
            issues.add(
                _CRITICAL,
                "analyzer_failures",
                "guard_analysis",
                f"{unrecovered} Guard analysis failures are UNRECOVERED "
                "(chats still in the failure-retry loop) — analyzers are "
                f"not keeping up ({failures} total attempts in the window; "
                "recovered failures are statistics only).",
            )
        # Cognitive runtime: abnormal technical-failure volume.
        # requires_review outcomes are VALID semantic-uncertainty results,
        # never failures — only failed batches count here. Retries are not
        # separately countable (no stable batch identity is persisted and
        # normal subsequent-message batches in the same chat are not
        # retries) — failed batches, which the worker's fixed backoff
        # re-attempts, are the retryable signal.
        costs = sections.get("ai_costs") or {}
        cognitive = (
            (costs.get("cognitive_breakdown") or {}) if costs.get("available") else {}
        )
        batches = cognitive.get("batches") or {}
        batch_count = batches.get("batches") or 0
        failed = batches.get("failed_batches") or 0
        if batch_count >= 5 and failed / batch_count >= (
            self._settings.cognitive_failure_rate_warning
        ):
            issues.add(
                _CRITICAL,
                "cognitive_failure_rate",
                "ai_costs",
                f"{failed} of {batch_count} cognitive batches failed in the "
                "selected period — the cognitive runtime is not keeping up.",
            )

    # -- notifications --------------------------------------------------------------------

    def _notifications(self, sections: dict[str, Any], issues: _Issues) -> None:
        notifications = sections.get("notifications") or {}
        if not notifications.get("available"):
            return
        summary = notifications.get("summary", {})
        if (summary.get("failed") or 0) > 0:
            issues.add(
                _CRITICAL,
                "notification_failure",
                "notifications",
                f"{summary.get('failed')} parent notification(s) failed "
                "terminal delivery in the selected period.",
            )
        for action in notifications.get("scheduled_actions", []):
            overdue = action.get("overdue_pending")
            if action.get("status") == "pending" and overdue:
                issues.add(
                    _WARNING,
                    "notification_overdue",
                    "notifications",
                    f"{overdue} pending notification action(s) are overdue "
                    f"(>{_fmt(self._settings.notification_overdue_seconds)} "
                    "past execute_at).",
                )
                break


def overall_status(issues: list[HealthIssue], unavailable_sections: list[str]) -> str:
    if any(issue.severity == _CRITICAL for issue in issues):
        return _CRITICAL
    if issues or unavailable_sections:
        return _WARNING
    return "healthy"


def _age_seconds(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds()


def _fmt(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _connection_failure_message(
    name: str,
    provider: str,
    reason: str,
    record: dict[str, Any] | None,
    status_age: Any,
    fallback_action: str,
) -> str:
    """Affected user, provider, failure reason, downtime, required action."""
    if record is not None:
        detail = str(record.get("event") or record.get("category") or "failure")
        if record.get("reason"):
            detail = f"{detail}: {record['reason']}"
        reason = f"{reason} ({detail})"
        downtime = record.get("age_seconds")
        action = record.get("required_action") or "investigate"
    else:
        downtime = status_age
        action = fallback_action
    return (
        f"{name} ({provider}): {reason}. Downtime {_fmt(downtime)}; "
        f"required action: {action}."
    )


def _session_failure_message(record: dict[str, Any]) -> str:
    """Active WAHA failure record without a classified user row."""
    name = record.get("display_name") or record.get("session") or "session"
    detail = str(record.get("event") or record.get("category") or "failure")
    if record.get("reason"):
        detail = f"{detail}: {record['reason']}"
    return (
        f"{name} (WAHA): active session failure — {detail}. "
        f"Downtime {_fmt(record.get('age_seconds'))}; required action: "
        f"{record.get('required_action') or 'investigate'}."
    )
