"""Unit tests for the WAHA chat-metadata sweep loop.

Covers the two triggers (periodic refresh / never-synced and the
name-missing resolution), the per-session cooldown, and the guards that
keep the loop from ever producing a metadata request per message: at
most one enqueue per session per cooldown window, connected sessions
only, and never for users without a WAHA assignment.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from echo_v2.domain.waha import WahaCommandAction, WahaSessionAssignment
from echo_v2.services.waha_chat_metadata_sync import WahaChatMetadataSyncService

USER = "11111111-1111-1111-1111-111111111111"
OTHER_USER = "22222222-2222-2222-2222-222222222222"
WORKER = "waha-1"

_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)


class FakeSessions:
    """In-memory session repository for the sweep."""

    def __init__(self) -> None:
        self.rows: dict[str, WahaSessionAssignment] = {}
        self._by_user: dict[str, str] = {}
        self.synced: dict[str, datetime] = {}
        self.enqueued: list[tuple[str, str, str]] = []
        self.enqueue_result = True

    def add(self, session_name: str, user_id: str, status: str) -> None:
        self.rows[session_name] = WahaSessionAssignment(
            session_name=session_name,
            user_id=user_id,
            worker_id=WORKER,
            status=status,
        )
        self._by_user[user_id] = session_name

    async def get(self, session_name: str) -> WahaSessionAssignment | None:
        return self.rows.get(session_name)

    async def get_by_user(self, user_id: str) -> WahaSessionAssignment | None:
        name = self._by_user.get(user_id)
        return self.rows.get(name) if name else None

    async def enqueue(self, session_name: str, *, worker_id: str, action: str) -> bool:
        if any(s == session_name and a == action for s, _, a in self.enqueued):
            return False
        if not self.enqueue_result:
            return False
        self.enqueued.append((session_name, worker_id, action))
        return True

    async def list_metadata_sync_candidates(
        self, stale_before: datetime
    ) -> list[WahaSessionAssignment]:
        return [
            row
            for row in self.rows.values()
            if row.status == "connected"
            and (
                row.session_name not in self.synced
                or self.synced[row.session_name] < stale_before
            )
        ]

    async def record_chat_metadata_sync(
        self, session_name: str, *, synced_at: datetime
    ) -> bool:
        if session_name not in self.rows:
            return False
        self.synced[session_name] = synced_at
        return True


@dataclass
class FakeChatSource:
    """Chat-state source with explicit unnamed-group users."""

    unnamed_users: list[str] = field(default_factory=list)

    async def list_users_with_unnamed_group_chats(self) -> list[str]:
        return list(self.unnamed_users)


def _service(
    sessions: FakeSessions,
    *,
    chat_source: FakeChatSource | None = None,
    guard_source: FakeChatSource | None = None,
    cooldown_seconds: float = 3600.0,
    refresh_seconds: float = 86400.0,
    now: datetime = _NOW,
) -> tuple[WahaChatMetadataSyncService, list[datetime]]:
    clock_times = [now]

    def clock() -> datetime:
        return clock_times[0]

    service = WahaChatMetadataSyncService(
        sessions=sessions,  # type: ignore[arg-type]
        chat_state_repo=chat_source,  # type: ignore[arg-type]
        guard_chat_state_repo=guard_source,  # type: ignore[arg-type]
        cooldown_seconds=cooldown_seconds,
        refresh_seconds=refresh_seconds,
        clock=clock,
    )
    return service, clock_times


async def test_sweep_enqueues_for_never_synced_connected_session() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    service, _ = _service(sessions)
    assert await service.run_sweep() == 1
    assert sessions.enqueued == [
        ("echo-a", WORKER, WahaCommandAction.GET_CHAT_METADATA)
    ]


async def test_sweep_enqueues_for_stale_sync_stamp() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    sessions.synced["echo-a"] = _NOW - timedelta(hours=25)
    service, _ = _service(sessions)
    assert await service.run_sweep() == 1
    # a fresh stamp is not a candidate
    sessions.synced["echo-a"] = _NOW - timedelta(hours=1)
    assert await service.run_sweep() == 0


async def test_sweep_skips_disconnected_sessions() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "pairing_required")
    service, _ = _service(sessions)
    assert await service.run_sweep() == 0
    assert sessions.enqueued == []


async def test_sweep_resolves_unnamed_group_chats() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    sessions.synced["echo-a"] = _NOW  # fresh stamp — not a refresh candidate
    guard_source = FakeChatSource(unnamed_users=[USER])
    service, _ = _service(sessions, guard_source=guard_source)
    assert await service.run_sweep() == 1
    assert sessions.enqueued[0][0] == "echo-a"


async def test_sweep_ignores_users_without_waha_assignment() -> None:
    sessions = FakeSessions()
    guard_source = FakeChatSource(unnamed_users=[OTHER_USER])
    service, _ = _service(sessions, guard_source=guard_source)
    assert await service.run_sweep() == 0
    assert sessions.enqueued == []


async def test_sweep_cooldown_bounds_re_enqueues() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    guard_source = FakeChatSource(unnamed_users=[USER])
    service, clock = _service(sessions, guard_source=guard_source)
    assert await service.run_sweep() == 1
    # within the cooldown window: no new command even though the chat is
    # still unnamed (e.g. genuinely nameless on WhatsApp)
    clock[0] = _NOW + timedelta(minutes=5)
    assert await service.run_sweep() == 0
    # the first command completed (the fake only dedups active commands)
    sessions.enqueued.clear()
    # past the cooldown: exactly one more attempt
    clock[0] = _NOW + timedelta(hours=2)
    assert await service.run_sweep() == 1


async def test_sweep_active_command_not_duplicated() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    sessions.enqueue_result = False  # active command already exists
    service, _ = _service(sessions)
    assert await service.run_sweep() == 0
    assert sessions.enqueued == []


async def test_sweep_enqueues_once_per_session_across_sources() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    chat_source = FakeChatSource(unnamed_users=[USER])
    guard_source = FakeChatSource(unnamed_users=[USER])
    service, _ = _service(sessions, chat_source=chat_source, guard_source=guard_source)
    # never-synced trigger + both name-missing triggers -> one command
    assert await service.run_sweep() == 1


async def test_sweep_without_chat_sources_still_refreshes() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    service, _ = _service(sessions)
    assert await service.run_sweep() == 1


async def test_sweep_survives_repo_errors() -> None:
    class FailingSource(FakeChatSource):
        async def list_users_with_unnamed_group_chats(self) -> list[str]:
            raise RuntimeError("db down")

    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    service, _ = _service(sessions, guard_source=FailingSource())
    # the failing source is awaited before any enqueue: the sweep raises,
    # run_loop would log and retry next poll — assert the raise contract
    try:
        await service.run_sweep()
    except RuntimeError:
        pass
    else:  # pragma: no cover - the error must propagate to the loop guard
        raise AssertionError("expected the source error to propagate")


async def test_assignment_status_rechecked_for_name_trigger() -> None:
    sessions = FakeSessions()
    sessions.add("echo-a", USER, "connected")
    sessions.synced["echo-a"] = _NOW  # not a refresh candidate
    sessions.rows["echo-a"] = replace(sessions.rows["echo-a"], status="blocked")
    guard_source = FakeChatSource(unnamed_users=[USER])
    service, _ = _service(sessions, guard_source=guard_source)
    assert await service.run_sweep() == 0
