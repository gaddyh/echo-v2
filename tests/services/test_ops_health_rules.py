"""Unit tests for the OpsHealthRules evaluation engine."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from echo_v2.services.ops_center_service import OpsCenterSettings
from echo_v2.services.ops_health_rules import OpsHealthRules, overall_status

# The rules evaluate ages against the real clock, so the fixture "now" must
# track it — a hardcoded date turns every below-threshold assertion into a
# time bomb once the calendar moves past it.
NOW = datetime.now(timezone.utc)


def _settings(**overrides) -> OpsCenterSettings:
    return OpsCenterSettings(
        waha_heartbeat_timeout_seconds=90.0,
        waha_message_max_attempts=3,
        **overrides,
    )


def _snapshot(sections: dict) -> dict:
    return {"sections": sections}


def test_empty_snapshot_is_healthy() -> None:
    rules = OpsHealthRules(_settings())
    result = rules.evaluate(_snapshot({}))
    assert result["status"] == "healthy"
    assert result["issues"] == []
    assert result["unavailable_sections"] == []


def test_offline_worker_is_critical_and_names_worker() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_infrastructure": {
                "available": True,
                "worker_summary": {"capacity_exhausted": False},
                "workers": [
                    {
                        "worker_id": "w-1",
                        "derived_availability": "offline",
                        "heartbeat_age_seconds": 3600.0,
                        "session_count_mismatch": None,
                        "resources": None,
                    }
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    issue = result["issues"][0]
    assert issue["category"] == "worker_offline"
    assert issue["worker_id"] == "w-1"
    assert "w-1" in issue["message"]


def test_degraded_worker_and_mismatch_are_warnings() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_infrastructure": {
                "available": True,
                "worker_summary": {"capacity_exhausted": False},
                "workers": [
                    {
                        "worker_id": "w-2",
                        "derived_availability": "degraded",
                        "heartbeat_age_seconds": 10.0,
                        "session_count_mismatch": 2,
                        "assigned_sessions": 4,
                        "reported_active_sessions": 2,
                        "resources": None,
                    }
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "warning"
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"worker_degraded", "session_count_mismatch"}


def test_missing_resource_telemetry_is_not_an_issue() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_infrastructure": {
                "available": True,
                "worker_summary": {},
                "workers": [
                    {
                        "worker_id": "w-3",
                        "derived_availability": "healthy",
                        "resources": None,
                    }
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "healthy"
    assert not any("resource" in i["category"] for i in result["issues"])


def test_resource_utilization_near_limit_is_warning() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_infrastructure": {
                "available": True,
                "worker_summary": {},
                "workers": [
                    {
                        "worker_id": "w-4",
                        "derived_availability": "healthy",
                        "resources": {
                            "disk_total_bytes": 100,
                            "disk_used_bytes": 90,
                        },
                    }
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "warning"
    assert result["issues"][0]["category"] == "disk_utilization"


def test_exhausted_inbox_retries_are_critical() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "ingestion": {
                "available": True,
                "waha_inbox": {
                    "current": {
                        "failed_exhausted": 4,
                        "oldest_pending_at": None,
                        "expired_leases": 0,
                    }
                },
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    issue = result["issues"][0]
    assert issue["category"] == "inbox_retries_exhausted"
    assert "4" in issue["message"]
    assert "never be processed" in issue["message"]


def test_aging_backlog_and_expired_leases_are_warnings() -> None:
    rules = OpsHealthRules(_settings(inbox_backlog_warning_seconds=3600))
    snapshot = _snapshot(
        {
            "ingestion": {
                "available": True,
                "waha_inbox": {
                    "current": {
                        "failed_exhausted": 0,
                        "expired_leases": 2,
                        "oldest_pending_at": (NOW - timedelta(hours=2)).isoformat(),
                    }
                },
            },
        }
    )
    result = rules.evaluate(snapshot)
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"inbox_backlog_aging", "expired_leases"}


def test_media_backlog_approaching_url_expiry_is_critical() -> None:
    rules = OpsHealthRules(_settings(media_url_expiry_seconds=86400))
    snapshot = _snapshot(
        {
            "media": {
                "available": True,
                "oldest_pending_at": NOW - timedelta(hours=30),
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    assert result["issues"][0]["category"] == "media_backlog_url_expiry"


def test_agent_reported_backlog_is_warning() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "ingestion": {
                "available": True,
                "waha_inbox": {"current": {}},
            },
            "waha_infrastructure": {
                "available": True,
                "workers": [
                    {
                        "worker_id": "w-5",
                        "derived_availability": "healthy",
                        "reported_pending_backlog": 12,
                    }
                ],
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert any(i["category"] == "agent_backlog" for i in result["issues"])


# --- agent 1.1 delivery rules -------------------------------------------------------


def _delivery_section(sessions: list) -> dict:
    return {"available": True, "sessions": sessions}


def test_parked_messages_are_critical_and_scoped_to_user() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_delivery": _delivery_section(
                [
                    {
                        "session": "echo-a",
                        "worker_id": "w-1",
                        "user_id": "user-1",
                        "display_name": "Shay",
                        "state": "terminal",
                        "parked": 2,
                    }
                ]
            )
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    issue = result["issues"][0]
    assert issue["category"] == "agent_delivery_parked"
    assert issue["user_id"] == "user-1"
    assert issue["worker_id"] == "w-1"
    assert "2 message(s) parked" in issue["message"]


def test_delivery_retrying_is_warning_and_scan_error_distinct() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_delivery": _delivery_section(
                [
                    {
                        "session": "echo-a",
                        "worker_id": "w-1",
                        "user_id": "user-1",
                        "display_name": "Shay",
                        "state": "retrying",
                        "consecutive_failed_cycles": 2,
                    },
                    {
                        "session": "echo-b",
                        "worker_id": "w-1",
                        "user_id": None,
                        "state": "degraded",
                        "scan_error": "disk I/O error",
                    },
                ]
            )
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "warning"
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"agent_delivery_retrying", "agent_delivery_scan_error"}
    # The unassigned session's issue is worker-scoped, not user-scoped.
    scan = next(
        i for i in result["issues"] if i["category"] == "agent_delivery_scan_error"
    )
    assert scan["user_id"] is None
    assert scan["worker_id"] == "w-1"


def test_recovered_idle_and_unknown_delivery_never_raise_issues() -> None:
    """Recovered historical retries, idle sessions and missing telemetry
    (pre-1.1 agents) are never active problems; inactivity is not a
    delivery failure."""
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_delivery": _delivery_section(
                [
                    {
                        "session": "echo-a",
                        "worker_id": "w-1",
                        "user_id": "user-1",
                        "state": "recovered",
                        "reason": "3 delivery retry/retries recovered",
                    },
                    {
                        "session": "echo-b",
                        "worker_id": "w-1",
                        "user_id": "user-2",
                        "state": "healthy",
                    },
                    {
                        "session": "echo-c",
                        "worker_id": "w-2",
                        "user_id": "user-3",
                        "state": "unknown",
                    },
                ]
            )
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "healthy"
    assert result["issues"] == []


def test_unavailable_delivery_section_raises_nothing() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot({"waha_delivery": {"available": False, "error": "X"}})
    result = rules.evaluate(snapshot)
    assert result["unavailable_sections"] == ["waha_delivery"]
    assert result["issues"] == []


def test_analysis_overdue_and_persistent_failures() -> None:
    rules = OpsHealthRules(
        _settings(analysis_overdue_seconds=600, analyzer_failure_threshold=5)
    )
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {
                    "overdue": 7,
                    "significantly_overdue": 3,
                },
                "analysis_events": [
                    {"event_name": "guard.analysis.failed", "count": 6},
                ],
                "unrecovered_analysis_failures": 6,
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"analysis_overdue", "analyzer_failures"}


def test_recovered_analyzer_failures_are_statistics_only() -> None:
    """Windowed failures on chats that have RECOVERED never affect the
    overall status — they remain historical statistics (the analyzer
    alert fires only on failures whose chat is still in the
    failure-retry loop)."""
    rules = OpsHealthRules(
        _settings(analysis_overdue_seconds=600, analyzer_failure_threshold=5)
    )
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {"overdue": 0, "significantly_overdue": 0},
                "analysis_events": [
                    {"event_name": "guard.analysis.failed", "count": 106},
                ],
                "unrecovered_analysis_failures": 0,
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "healthy"
    assert result["issues"] == []


def test_growing_analysis_backlog_threshold() -> None:
    rules = OpsHealthRules(_settings(analysis_backlog_threshold=20))
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {"overdue": 25, "significantly_overdue": 0},
                "analysis_events": [],
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["issues"][0]["category"] == "analysis_backlog_growing"


def test_notification_overdue_and_terminal_failure() -> None:
    rules = OpsHealthRules(_settings(notification_overdue_seconds=900))
    snapshot = _snapshot(
        {
            "notifications": {
                "available": True,
                "summary": {"failed": 2},
                "scheduled_actions": [
                    {"status": "pending", "overdue_pending": 3},
                ],
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "critical"
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"notification_failure", "notification_overdue"}


def test_unavailable_sections_degrade_status() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "media": {"available": False, "error": "InternalError"},
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "warning"
    assert result["unavailable_sections"] == ["media"]


def test_overall_status_precedence() -> None:
    assert overall_status([], []) == "healthy"
    assert overall_status([], ["media"]) == "warning"
    assert overall_status([], []) == "healthy"


def test_capacity_exhausted_warning_for_onboarding() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "waha_infrastructure": {
                "available": True,
                "worker_summary": {"capacity_exhausted": True},
                "workers": [],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert any(i["category"] == "capacity_exhausted" for i in result["issues"])


def test_fresh_media_backlog_below_expiry_is_not_an_issue() -> None:
    rules = OpsHealthRules(_settings(media_url_expiry_seconds=86400))
    snapshot = _snapshot(
        {
            "media": {
                "available": True,
                "oldest_pending_at": NOW - timedelta(minutes=30),
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["issues"] == []


def test_analysis_backlog_below_threshold_is_not_an_issue() -> None:
    rules = OpsHealthRules(_settings(analysis_backlog_threshold=20))
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {"overdue": 5, "significantly_overdue": 0},
                "analysis_events": [
                    {"event_name": "guard.analysis.failed", "count": 1},
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["issues"] == []


def test_uncertain_completed_analysis_is_not_analyzer_failure() -> None:
    rules = OpsHealthRules(_settings(analyzer_failure_threshold=1))
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {"overdue": 0, "significantly_overdue": 0},
                "analysis_events": [
                    {
                        "event_name": "guard.analysis.completed",
                        "status": "committed",
                        "count": 3,
                        "metadata": {"parent_should_know": None},
                    },
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["issues"] == []


def test_pending_notification_not_overdue_is_not_an_issue() -> None:
    rules = OpsHealthRules(_settings(notification_overdue_seconds=900))
    snapshot = _snapshot(
        {
            "notifications": {
                "available": True,
                "summary": {"failed": 0},
                "scheduled_actions": [
                    {"status": "pending", "overdue_pending": 0},
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert result["issues"] == []


def _user_row(**overrides):
    row = {
        "user_id": "u-1",
        "display_name": "child",
        "provider": "waha",
        "whatsapp_connected": True,
        "account_identity_available": True,
        "child_verified": True,
        "guard_monitoring_active": True,
    }
    row.update(overrides)
    return row


def test_connected_unverified_waha_without_identity_warns() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "users": {
                "available": True,
                "users": [
                    _user_row(child_verified=False, account_identity_available=False)
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    matches = [
        i for i in result["issues"] if i["category"] == "awaiting_account_identity"
    ]
    assert len(matches) == 1
    assert matches[0]["severity"] == "warning"
    assert "NOT active" in matches[0]["message"]


def test_connected_unverified_with_identity_warns_verification() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "users": {
                "available": True,
                "users": [_user_row(child_verified=False)],
            }
        }
    )
    result = rules.evaluate(snapshot)
    matches = [
        i for i in result["issues"] if i["category"] == "awaiting_account_verification"
    ]
    assert len(matches) == 1


def test_owner_exempt_user_never_warns_verification() -> None:
    """Owner-designated exemptions (the owner's own canary account,
    intentionally connected without a guardian link) never raise the
    awaiting-verification warning — other unverified users still do."""
    rules = OpsHealthRules(
        _settings(verification_exempt_user_ids=frozenset({"owner-canary"}))
    )
    snapshot = _snapshot(
        {
            "users": {
                "available": True,
                "users": [
                    _user_row(user_id="owner-canary", child_verified=False),
                    _user_row(user_id="child-2", child_verified=False),
                ],
            }
        }
    )
    result = rules.evaluate(snapshot)
    matches = [
        i for i in result["issues"] if i["category"] == "awaiting_account_verification"
    ]
    assert [m["user_id"] for m in matches] == ["child-2"]


def test_verified_connected_user_has_no_verification_warning() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot({"users": {"available": True, "users": [_user_row()]}})
    result = rules.evaluate(snapshot)
    assert not any(
        i["category"] in ("awaiting_account_identity", "awaiting_account_verification")
        for i in result["issues"]
    )


def test_disconnected_user_has_no_verification_warning() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "users": {
                "available": True,
                "users": [_user_row(whatsapp_connected=False, child_verified=False)],
            }
        }
    )
    result = rules.evaluate(snapshot)
    assert not any(
        i["category"] in ("awaiting_account_identity", "awaiting_account_verification")
        for i in result["issues"]
    )


# --- Cognitive runtime rules -------------------------------------------------


def _cognitive_snapshot(batches: int, failed: int) -> dict:
    return _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {"overdue": 0, "significantly_overdue": 0},
                "analysis_events": [],
            },
            "ai_costs": {
                "available": True,
                "cognitive_breakdown": {
                    "batches": {
                        "batches": batches,
                        "failed_batches": failed,
                        "requires_review_batches": 0,
                    }
                },
            },
        }
    )


def test_cognitive_high_failure_rate_is_critical() -> None:
    rules = OpsHealthRules(_settings(cognitive_failure_rate_warning=0.2))
    result = rules.evaluate(_cognitive_snapshot(batches=10, failed=3))
    assert result["status"] == "critical"
    categories = {i["category"] for i in result["issues"]}
    assert categories == {"cognitive_failure_rate"}


def test_cognitive_failure_rate_ignored_below_min_batches() -> None:
    rules = OpsHealthRules(_settings(cognitive_failure_rate_warning=0.2))
    # Fewer than 5 batches — a single failure is not a rate signal.
    result = rules.evaluate(_cognitive_snapshot(batches=3, failed=3))
    assert result["status"] == "healthy"
    assert result["issues"] == []


def test_cognitive_requires_review_batches_are_never_failures() -> None:
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {},
                "analysis_events": [],
            },
            "ai_costs": {
                "available": True,
                "cognitive_breakdown": {
                    "batches": {
                        "batches": 50,
                        "failed_batches": 0,
                        "requires_review_batches": 50,
                    }
                },
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "healthy"
    assert result["issues"] == []


def test_cognitive_retries_are_not_approximated_from_chat_references() -> None:
    """No stable batch identity is persisted and normal
    subsequent-message batches in the same chat are not retries — there
    is no retry-volume rule and no misleading retry metric, even with
    many same-chat batches."""
    rules = OpsHealthRules(_settings())
    snapshot = _snapshot(
        {
            "guard_analysis": {
                "available": True,
                "scheduled": {},
                "analysis_events": [],
            },
            "ai_costs": {
                "available": True,
                "cognitive_breakdown": {
                    "batches": {
                        "batches": 40,
                        "failed_batches": 0,
                        "requires_review_batches": 0,
                    }
                },
            },
        }
    )
    result = rules.evaluate(snapshot)
    assert result["status"] == "healthy"
    assert result["issues"] == []
    assert not hasattr(rules._settings, "cognitive_retry_warning")
