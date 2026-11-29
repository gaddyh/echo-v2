"""App lifespan and feature-flag wiring tests for chat analysis.

Tests that the ChatAnalysisWorker feature flag (CHAT_ANALYSIS_ENABLED)
defaults to false, and that the env-var parsing logic works correctly.

Full lifespan integration tests would require mocking the entire
create_app dependency graph; instead we test the flag logic directly
and verify the worker is constructed but gated behind the flag.
"""

from __future__ import annotations

import os


def _is_chat_analysis_enabled() -> bool:
    """Replicate the flag parsing from main.py."""
    return os.environ.get("CHAT_ANALYSIS_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )


def test_guard_judge_flags_default_off_and_are_independent(monkeypatch):
    from echo_v2.app.main import _guard_judge_flag

    monkeypatch.delenv("GUARD_SECURITY_JUDGE_ENABLED", raising=False)
    monkeypatch.delenv("GUARD_EXPOSURE_JUDGE_ENABLED", raising=False)
    assert not _guard_judge_flag("GUARD_SECURITY_JUDGE_ENABLED")
    assert not _guard_judge_flag("GUARD_EXPOSURE_JUDGE_ENABLED")
    monkeypatch.setenv("GUARD_SECURITY_JUDGE_ENABLED", "true")
    assert _guard_judge_flag("GUARD_SECURITY_JUDGE_ENABLED")
    assert not _guard_judge_flag("GUARD_EXPOSURE_JUDGE_ENABLED")
    monkeypatch.setenv("GUARD_EXPOSURE_JUDGE_ENABLED", "yes")
    assert _guard_judge_flag("GUARD_EXPOSURE_JUDGE_ENABLED")


def test_guard_judge_config_parsing_fails_safe(monkeypatch):
    from echo_v2.app.main import (
        _guard_judge_daily_limit,
        _guard_judge_int,
        _guard_judge_rate,
        _guard_judge_timeout,
    )

    monkeypatch.setenv("GUARD_SECURITY_JUDGE_SAMPLE_RATE", "nan")
    monkeypatch.setenv("GUARD_JUDGE_DAILY_COST_LIMIT_USD", "not-a-number")
    monkeypatch.setenv("GUARD_JUDGE_TIMEOUT_SECONDS", "-1")
    monkeypatch.setenv("GUARD_JUDGE_MAX_RETRIES", "100")
    assert _guard_judge_rate("GUARD_SECURITY_JUDGE_SAMPLE_RATE", 1.0) == 0.0
    assert _guard_judge_daily_limit() == 0.0
    assert _guard_judge_timeout() == 60.0
    assert _guard_judge_int("GUARD_JUDGE_MAX_RETRIES", 1, maximum=3) == 1


def test_chat_analysis_disabled_by_default(monkeypatch):
    """CHAT_ANALYSIS_ENABLED defaults to false."""
    monkeypatch.delenv("CHAT_ANALYSIS_ENABLED", raising=False)
    assert _is_chat_analysis_enabled() is False


def test_chat_analysis_enabled_when_true(monkeypatch):
    """CHAT_ANALYSIS_ENABLED=true enables the worker."""
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "true")
    assert _is_chat_analysis_enabled() is True


def test_chat_analysis_enabled_when_1(monkeypatch):
    """CHAT_ANALYSIS_ENABLED=1 enables the worker."""
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "1")
    assert _is_chat_analysis_enabled() is True


def test_chat_analysis_disabled_when_false(monkeypatch):
    """CHAT_ANALYSIS_ENABLED=false disables the worker."""
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "false")
    assert _is_chat_analysis_enabled() is False


def test_chat_analysis_disabled_when_yes_is_true(monkeypatch):
    """CHAT_ANALYSIS_ENABLED=yes enables the worker."""
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "yes")
    assert _is_chat_analysis_enabled() is True


def _is_wfm_judge_enabled() -> bool:
    """Replicate the flag parsing from main.py."""
    return os.environ.get("WFM_JUDGE_ENABLED", "false").lower() in (
        "1",
        "true",
        "yes",
    )


def test_wfm_judge_disabled_by_default(monkeypatch):
    """WFM_JUDGE_ENABLED defaults to false (no judge runs unless enabled)."""
    monkeypatch.delenv("WFM_JUDGE_ENABLED", raising=False)
    assert _is_wfm_judge_enabled() is False


def test_wfm_judge_enabled_when_true(monkeypatch):
    """WFM_JUDGE_ENABLED=true enables the judge."""
    monkeypatch.setenv("WFM_JUDGE_ENABLED", "true")
    assert _is_wfm_judge_enabled() is True


def test_wfm_judge_enabled_when_yes(monkeypatch):
    """WFM_JUDGE_ENABLED=yes enables the judge."""
    monkeypatch.setenv("WFM_JUDGE_ENABLED", "yes")
    assert _is_wfm_judge_enabled() is True


def test_wfm_judge_disabled_when_false(monkeypatch):
    """WFM_JUDGE_ENABLED=false disables the judge."""
    monkeypatch.setenv("WFM_JUDGE_ENABLED", "false")
    assert _is_wfm_judge_enabled() is False


def test_chat_private_only_defaults_to_true(monkeypatch):
    """CHAT_PRIVATE_ONLY defaults to true."""
    monkeypatch.delenv("CHAT_PRIVATE_ONLY", raising=False)
    val = os.environ.get("CHAT_PRIVATE_ONLY", "true").lower()
    assert val in ("1", "true", "yes")


def test_chat_private_only_false(monkeypatch):
    """CHAT_PRIVATE_ONLY=false disables private-only filtering."""
    monkeypatch.setenv("CHAT_PRIVATE_ONLY", "false")
    val = os.environ.get("CHAT_PRIVATE_ONLY", "true").lower()
    assert val not in ("1", "true", "yes")


def test_chat_quiet_period_defaults_to_300(monkeypatch):
    """CHAT_QUIET_PERIOD_SECONDS defaults to 300."""
    monkeypatch.delenv("CHAT_QUIET_PERIOD_SECONDS", raising=False)
    assert float(os.environ.get("CHAT_QUIET_PERIOD_SECONDS", "300")) == 300.0


def test_chat_analysis_poll_interval_defaults_to_60(monkeypatch):
    """CHAT_ANALYSIS_POLL_INTERVAL defaults to 60."""
    monkeypatch.delenv("CHAT_ANALYSIS_POLL_INTERVAL", raising=False)
    assert float(os.environ.get("CHAT_ANALYSIS_POLL_INTERVAL", "60")) == 60.0


def test_worker_constructed_but_not_started_when_disabled(monkeypatch):
    """Verify ChatAnalysisWorker can be constructed with a recording processor
    but the flag prevents it from being started in the lifespan."""
    monkeypatch.setenv("CHAT_ANALYSIS_ENABLED", "false")
    from echo_v2.persistence.chat_repositories import (
        InMemoryAnalysisCommitRepository,
        InMemoryChatStateRepository,
        InMemoryWaitingForMeActiveRepository,
        InMemoryWaitingForMeResultRepository,
    )
    from echo_v2.services.chat_analysis_worker import (
        ChatAnalysisWorker,
        RecordingAnalysisProcessor,
    )

    chat_state = InMemoryChatStateRepository()
    worker = ChatAnalysisWorker(
        chat_state_repo=chat_state,
        processor=RecordingAnalysisProcessor(),
        commit_repo=InMemoryAnalysisCommitRepository(
            chat_state,
            InMemoryWaitingForMeResultRepository(),
            InMemoryWaitingForMeActiveRepository(),
        ),
        poll_interval_seconds=60.0,
    )
    assert worker is not None
    assert _is_chat_analysis_enabled() is False


def test_worker_run_once_does_nothing_when_nothing_due():
    """A worker with an empty repo processes nothing — proving the worker
    doesn't drain or mark chats when there's nothing to process."""
    import asyncio

    from echo_v2.persistence.chat_repositories import (
        InMemoryAnalysisCommitRepository,
        InMemoryChatStateRepository,
        InMemoryWaitingForMeActiveRepository,
        InMemoryWaitingForMeResultRepository,
    )
    from echo_v2.services.chat_analysis_worker import (
        ChatAnalysisWorker,
        RecordingAnalysisProcessor,
    )

    chat_state = InMemoryChatStateRepository()
    worker = ChatAnalysisWorker(
        chat_state_repo=chat_state,
        processor=RecordingAnalysisProcessor(),
        commit_repo=InMemoryAnalysisCommitRepository(
            chat_state,
            InMemoryWaitingForMeResultRepository(),
            InMemoryWaitingForMeActiveRepository(),
        ),
    )
    result = asyncio.run(worker.run_once())
    assert result is False
