"""End-to-end WAHA onboarding tests (Phase 3, agent-based management).

Wires the real ``OnboardingService`` through the ``ProvisionerRouter`` to
the real ``WahaProvisioner`` / ``WahaSessionService`` with an in-memory
(connection-mirroring) session repository and a **FakeAgent** that polls the
command queue, "executes" commands against a simulated local WAHA, and
reports events — exactly the contract the UpCloud agent implements.

Covers: the complete onboarding flow (click → atomic allocate+command →
agent create → QR event → user scans → WORKING → connected + welcome),
events arriving before the connection record is created, restart of an
existing stopped session without re-creating, on-demand QR from the
short-lived stored image, and the flag-off deployment-safety path.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.domain.waha import (
    WahaCommandAction,
    WahaLifecycleEffect,
    WahaSessionAssignment,
    WahaTransitionOutcome,
)
from echo_v2.integrations.waha.provisioner import WahaProvisioner
from echo_v2.integrations.waha.settings import WahaSettings
from echo_v2.persistence.guard_repositories import InMemoryGuardianChildLinkRepository
from echo_v2.persistence.whatsapp_connections import (
    InMemoryWhatsAppConnectionRepository,
)
from echo_v2.ports.whatsapp import (
    ConnectionRef,
    ConnectionStatus,
    CreatedConnection,
    MessageDirection,
    MessageKind,
    MessageSource,
    PairingOutcome,
    PairingResult,
)
from echo_v2.services.onboarding import OnboardingService
from echo_v2.services.provisioner_router import ProvisionerRouter
from echo_v2.services.waha_session_service import WahaSessionService

PHONE = "+972500000001"
USER = "user-1"


# --- fakes ----------------------------------------------------------------------


@dataclass
class FakeBot:
    sent: list[tuple[str, str]] = field(default_factory=list)
    sent_images: list[tuple[str, bytes, str | None]] = field(default_factory=list)
    sent_buttons: list[tuple[str, str, list[dict]]] = field(default_factory=list)
    sent_templates: list[tuple[str, str, list[str]]] = field(default_factory=list)

    async def send_text(self, user_phone: str, text: str) -> None:
        self.sent.append((user_phone, text))

    async def send_image(
        self,
        user_phone: str,
        *,
        image_bytes: bytes,
        mime_type: str,
        caption: str | None = None,
    ) -> str:
        self.sent_images.append((user_phone, image_bytes, caption))
        return "img-msg-id"

    async def send_template(
        self, user_phone: str, template_name: str, language: str, body_params: list[str]
    ) -> str:
        self.sent_templates.append((user_phone, template_name, body_params))
        return "tpl-msg-id"

    async def send_buttons(
        self, user_phone: str, *, body_text: str, buttons: list[dict]
    ) -> str:
        self.sent_buttons.append((user_phone, body_text, buttons))
        return "btn-msg-id"


class FakeUserRepo:
    def __init__(self) -> None:
        self._users: dict[str, dict] = {}
        self._by_id: dict[str, str] = {}

    async def create_user(
        self,
        phone: str,
        *,
        timezone: str = "Asia/Jerusalem",
        first_name: str | None = None,
        onboarding_status: str = "pending",
    ) -> str:
        user_id = f"user-{len(self._users) + 1}"
        self._users[phone] = {
            "id": user_id,
            "status": onboarding_status,
            "name": first_name,
        }
        self._by_id[user_id] = phone
        return user_id

    async def get_by_phone(self, phone: str):
        user = self._users.get(phone)
        if not user:
            return None
        return (user["id"], user["status"], user["name"])

    async def update_onboarding_status(self, user_id: str, status: str) -> None:
        phone = self._by_id[user_id]
        self._users[phone]["status"] = status

    async def update_first_name(self, user_id: str, first_name: str) -> None:
        phone = self._by_id[user_id]
        self._users[phone]["name"] = first_name

    async def get_phone_by_id(self, user_id: str) -> str | None:
        return self._by_id.get(user_id)


def _effect_for(raw_status: str) -> str | None:
    if raw_status == "WORKING":
        return WahaLifecycleEffect.CONFIRM_WORKING
    if raw_status == "SCAN_QR_CODE":
        return WahaLifecycleEffect.DELIVER_QR
    if raw_status in ("STOPPED", "FAILED"):
        return WahaLifecycleEffect.NOTIFY_DISCONNECTED
    return None


class MirroringSessionRepo:
    """In-memory session+command repository that mirrors the Postgres
    semantics, including the whatsapp_connections mirror."""

    def __init__(self, connections: InMemoryWhatsAppConnectionRepository) -> None:
        self._connections = connections
        self.rows: dict[str, WahaSessionAssignment] = {}
        self._by_user: dict[str, str] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def allocate_and_enqueue_create(
        self, user_id: str, *, heartbeat_timeout_seconds: float = 90.0
    ) -> WahaSessionAssignment:
        async with self._lock:
            name = self._by_user.get(user_id)
            if name is None:
                name = f"echo-{len(self.rows) + 1:04d}"
                self.rows[name] = WahaSessionAssignment(
                    session_name=name,
                    user_id=user_id,
                    worker_id="waha-1",
                    status="provisioning",
                )
                self._by_user[user_id] = name
            await self._enqueue_locked(name, WahaCommandAction.CREATE_AND_START)
            return self.rows[name]

    async def get(self, session_name: str):
        return self.rows.get(session_name)

    async def get_by_user(self, user_id: str):
        name = self._by_user.get(user_id)
        return self.rows.get(name) if name else None

    async def _enqueue_locked(self, session_name: str, action: str) -> bool:
        for command in self.commands.values():
            if (
                command["session_name"] == session_name
                and command["action"] == action
                and command["status"] in ("pending", "claimed")
            ):
                return False
        self.commands[str(uuid.uuid4())] = {
            "worker_id": "waha-1",
            "session_name": session_name,
            "action": action,
            "status": "pending",
            "attempts": 0,
        }
        return True

    async def enqueue(self, session_name: str, *, worker_id: str, action: str) -> bool:
        async with self._lock:
            return await self._enqueue_locked(session_name, action)

    async def claim_for_worker(
        self,
        worker_id: str,
        *,
        limit: int = 10,
        lease_seconds: float = 120.0,
        max_attempts: int = 5,
    ) -> list[Any]:
        from echo_v2.domain.waha import WahaCommand

        async with self._lock:
            claimed = []
            for command_id, command in self.commands.items():
                if command["worker_id"] != worker_id:
                    continue
                if command["status"] == "pending":
                    command["status"] = "claimed"
                    command["attempts"] += 1
                    claimed.append(
                        WahaCommand(
                            command_id=command_id,
                            worker_id=worker_id,
                            session_name=command["session_name"],
                            action=command["action"],
                            status="claimed",
                            attempts=command["attempts"],
                        )
                    )
            return claimed

    async def complete_command(
        self,
        command_id: str,
        *,
        worker_id: str,
        success: bool,
        error: str | None = None,
    ) -> bool:
        command = self.commands.get(command_id)
        if command is None or command["worker_id"] != worker_id:
            return False
        if command["status"] in ("completed", "failed"):
            return True
        command["status"] = "completed" if success else "failed"
        return True

    async def active_commands(self, session_name: str) -> list[Any]:
        return [
            c
            for c in self.commands.values()
            if c["session_name"] == session_name
            and c["status"] in ("pending", "claimed")
        ]

    async def apply_lifecycle(
        self,
        session_name: str,
        *,
        raw_status: str,
        mapped_status: str,
        event_at: datetime,
        account_phone: str | None = None,
        failure: Any | None = None,
        classification_enabled: bool = False,
    ) -> WahaTransitionOutcome | None:
        async with self._lock:
            row = self.rows.get(session_name)
            if row is None:
                return None
            stored_at = row.last_status_at
            stale = stored_at is not None and event_at < stored_at
            identical = (
                not stale
                and row.status == mapped_status
                and row.raw_status == raw_status
                and stored_at == event_at
            )
            if stale or identical:
                connection_updated = await self._mirror(
                    row.session_name, row.status, row.raw_status
                )
                return WahaTransitionOutcome(
                    applied=False,
                    session_name=row.session_name,
                    status=row.status,
                    raw_status=row.raw_status,
                    previous_status=row.status,
                    event_seq=row.event_seq,
                    event_at=stored_at,
                    pending_effect=row.pending_effect,
                    pending_effect_at=row.pending_effect_at,
                    connection_updated=connection_updated,
                )
            effect = _effect_for(raw_status)
            if raw_status == "WORKING":
                identity_update = (
                    {"account_phone": account_phone, "account_identity_at": event_at}
                    if account_phone
                    else {}
                )
            else:
                identity_update = {"account_phone": None, "account_identity_at": None}
            updated = replace(
                row,
                status=mapped_status,
                raw_status=raw_status,
                last_status_at=event_at,
                event_seq=row.event_seq + 1,
                pending_effect=effect,
                pending_effect_at=event_at if effect else None,
                **identity_update,
            )
            self.rows[session_name] = updated
            connection_updated = await self._mirror(
                session_name, mapped_status, raw_status
            )
            return WahaTransitionOutcome(
                applied=True,
                session_name=session_name,
                status=mapped_status,
                raw_status=raw_status,
                previous_status=row.status,
                event_seq=updated.event_seq,
                event_at=event_at,
                pending_effect=effect,
                pending_effect_at=effect and event_at,
                connection_updated=connection_updated,
            )

    async def _mirror(self, session_name: str, status: str, raw: str | None) -> bool:
        existing = await self._connections.get(ConnectionRef("waha", session_name))
        if existing is None:
            return False
        await self._connections.update_status(
            ConnectionRef("waha", session_name), ConnectionStatus(status), raw
        )
        return True

    async def clear_pending_effect(
        self, session_name: str, *, effect: str, effect_at: datetime
    ) -> bool:
        async with self._lock:
            row = self.rows.get(session_name)
            if (
                row is None
                or row.pending_effect != effect
                or row.pending_effect_at != effect_at
            ):
                return False
            self.rows[session_name] = replace(
                row, pending_effect=None, pending_effect_at=None
            )
            return True

    async def record_qr(
        self,
        session_name: str,
        *,
        qr_hash: str,
        qr_image: str | None = None,
        effect_at: datetime,
    ) -> bool:
        async with self._lock:
            row = self.rows.get(session_name)
            if row is None:
                return False
            if (
                row.pending_effect != WahaLifecycleEffect.DELIVER_QR
                or row.pending_effect_at != effect_at
            ):
                return False
            self.rows[session_name] = replace(
                row,
                last_qr_hash=qr_hash,
                last_qr_image=qr_image,
                qr_updated_at=datetime.now(timezone.utc),
                pending_effect=None,
                pending_effect_at=None,
            )
            return True

    async def allocated_counts(self) -> dict[str, int]:
        return {}


class FakeWaha:
    """Simulated local WAHA on the VM, driven by the FakeAgent."""

    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.status: dict[str, str] = {}
        self.qr: dict[str, str] = {}
        self.create_calls = 0
        self.start_calls = 0

    def create_and_start(self, session: str) -> str:
        self.create_calls += 1
        if session not in self.sessions:
            self.sessions.add(session)
            self.status[session] = "STARTING"
        return self.status[session]

    def start(self, session: str) -> None:
        self.start_calls += 1
        self.status[session] = "SCAN_QR_CODE"
        self.qr[session] = "cXItMQ=="


class FakeAgent:
    """Polls the queue, executes against the FakeWaha, reports events."""

    def __init__(self, service: WahaSessionService, waha: FakeWaha) -> None:
        self._service = service
        self._waha = waha
        # Real "now" so emitted timestamps postdate any seeded state.
        self.clock = time.time()
        self.executed: list[str] = []

    async def pump(self) -> int:
        """One poll cycle: claim → execute → report results + events."""
        commands = await self._service.claim_commands("waha-1")
        for command in commands:
            await self.execute(command)
        return len(commands)

    async def execute(self, command: dict[str, str]) -> None:
        self.executed.append(command["action"])
        self.clock += 1.0
        session = command["session"]
        action = command["action"]
        result: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "worker_id": "waha-1",
            "session": session,
            "type": "command_result",
            "command_id": command["command_id"],
            "success": True,
            "timestamp": self.clock,
        }
        if action == WahaCommandAction.CREATE_AND_START:
            # Idempotent: reuse the session if it already exists.
            status = self._waha.create_and_start(session)
            await self._emit(session, status)
        elif action == WahaCommandAction.START:
            self._waha.start(session)
            await self._emit(session, "SCAN_QR_CODE")
            result["qr"] = {
                "mimetype": "image/png",
                "data": self._waha.qr[session],
            }
            result["status"] = "SCAN_QR_CODE"
        elif action == WahaCommandAction.GET_QR:
            result["qr"] = {
                "mimetype": "image/png",
                "data": self._waha.qr.get(session, "cXItMQ=="),
            }
            result["status"] = self._waha.status.get(session, "SCAN_QR_CODE")
        elif action == WahaCommandAction.GET_STATUS:
            result["status"] = self._waha.status.get(session, "STOPPED")
        # The result timestamp must postdate any events emitted during
        # execution (the same causal ordering the real agent reports).
        result["timestamp"] = self.clock
        await self._service.handle_agent_event(result, worker_id="waha-1")

    async def _emit(self, session: str, status: str) -> None:
        self.clock += 1.0
        event = {
            "event_id": str(uuid.uuid4()),
            "worker_id": "waha-1",
            "session": session,
            "type": "session_status",
            "status": status,
            "timestamp": self.clock,
        }
        await self._service.handle_agent_event(event, worker_id="waha-1")

    async def emit_qr(self, session: str, image: str) -> str:
        """Simulate the local WAHA webhook: SCAN_QR_CODE + QR image."""
        self.clock += 1.0
        return await self._service.handle_agent_event(
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": "waha-1",
                "session": session,
                "type": "qr_ready",
                "status": "SCAN_QR_CODE",
                "qr": {"mimetype": "image/png", "data": image},
                "timestamp": self.clock,
            },
            worker_id="waha-1",
        )

    async def emit_status(
        self, session: str, status: str, account_phone: str | None = None
    ) -> str:
        """Simulate a session_status event; WORKING events may carry the
        provider-reported account identity (``me.id`` = ``<digits>@c.us``)
        exactly as the real agent attaches it."""
        self.clock += 1.0
        event: dict[str, Any] = {
            "event_id": str(uuid.uuid4()),
            "worker_id": "waha-1",
            "session": session,
            "type": "session_status",
            "status": status,
            "timestamp": self.clock,
        }
        if account_phone is not None:
            digits = account_phone.lstrip("+")
            event["me"] = {"id": f"{digits}@c.us"}
        return await self._service.handle_agent_event(event, worker_id="waha-1")


class DefaultProvisionerSpy:
    def __init__(self) -> None:
        self.create_calls = 0

    async def create_connection(self, config) -> CreatedConnection:
        self.create_calls += 1
        return CreatedConnection(
            ref=ConnectionRef("baileys", "default-conn"), credentials=b""
        )

    async def configure_connection(self, connection, config) -> None:
        return None

    async def get_status(self, connection) -> Any:
        from echo_v2.ports.whatsapp import ConnectionStatusSnapshot

        return ConnectionStatusSnapshot(
            status=ConnectionStatus.UNKNOWN, provider_raw_status=None
        )

    async def get_pairing_qr(self, connection) -> PairingResult:
        return PairingResult(outcome=PairingOutcome.TIMEOUT)

    async def unpair(self, connection) -> None:
        return None

    async def delete_connection(self, connection) -> None:
        return None


_SETTINGS = WahaSettings(
    onboarding_enabled=True,
    heartbeat_timeout_seconds=90.0,
    command_lease_seconds=120.0,
    command_max_attempts=5,
    command_poll_limit=10,
    qr_ttl_seconds=120.0,
)


class Harness:
    def __init__(self, *, onboarding_enabled: bool = True) -> None:
        self.bot = FakeBot()
        self.users = FakeUserRepo()
        self.connections = InMemoryWhatsAppConnectionRepository()
        self.sessions = MirroringSessionRepo(self.connections)
        self.waha = FakeWaha()
        self.provisioner = WahaProvisioner(
            sessions=self.sessions,  # type: ignore[arg-type]
            settings=_SETTINGS,
        )
        self.default = DefaultProvisionerSpy()
        self.router = ProvisionerRouter(
            default=self.default,  # type: ignore[arg-type]
            waha=self.provisioner,
            waha_onboarding_enabled=onboarding_enabled,
        )
        self.service = WahaSessionService(
            sessions=self.sessions,  # type: ignore[arg-type]
            settings=_SETTINGS,
        )
        self.agent = FakeAgent(self.service, self.waha)
        self.onboarding = OnboardingService(
            bot=self.bot,  # type: ignore[arg-type]
            user_repo=self.users,  # type: ignore[arg-type]
            connection_repo=self.connections,
            provisioner=self.router,  # type: ignore[arg-type]
            webhook_base_url="https://echo.example",
            poll_interval=0.01,
            poll_max_attempts=3,
            waha_reconciler=self.service,
        )
        self.service.bind_onboarding_hooks(self.onboarding)


async def _until(predicate, timeout: float = 3.0) -> None:
    async def _check() -> bool:
        result = predicate()
        if asyncio.iscoroutine(result):
            return await result
        return bool(result)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await _check():
            return
        await asyncio.sleep(0.01)
    assert await _check(), "condition not met before timeout"


async def _has_connection(h: Harness) -> bool:
    return await h.connections.get_by_user(USER) is not None


async def _connected(h: Harness) -> bool:
    row = await h.connections.get_by_user(USER)
    return row is not None and row.status is ConnectionStatus.CONNECTED


# --- tests -------------------------------------------------------------------------


async def test_complete_waha_onboarding_flow() -> None:
    h = Harness()
    await h.users.create_user(PHONE, first_name="Gaddy")

    # 1. User clicks [חבר אותי] → atomic allocation + create command →
    #    connection saved PROVISIONING → ready button.
    await h.onboarding.handle_onboarding_connect(PHONE)
    await _until(lambda: _has_connection(h))
    connection = await h.connections.get_by_user(USER)
    assert connection is not None
    assert connection.ref.provider == "waha"
    assert connection.status is ConnectionStatus.PROVISIONING
    assert h.default.create_calls == 0
    session_name = connection.ref.provider_connection_id

    # 2. The agent polls and executes create_and_start.
    assert await h.agent.pump() == 1
    assert h.waha.create_calls == 1
    assert (await h.sessions.get(session_name)).status == "connecting"

    # 3. WAHA produces a QR → agent forwards it → delivered to the user.
    h.waha.status[session_name] = "SCAN_QR_CODE"
    h.waha.qr[session_name] = "cXItMQ=="
    assert await h.agent.emit_qr(session_name, "cXItMQ==") == "ok"
    assert len(h.bot.sent_images) == 1
    phone, image, _caption = h.bot.sent_images[0]
    assert phone == PHONE
    assert image == b"qr-1"

    # 4. The user scans → agent forwards WORKING → connected + welcome.
    assert await h.agent.emit_status(session_name, "WORKING") == "ok"
    connection = await h.connections.get_by_user(USER)
    assert connection is not None
    assert connection.status is ConnectionStatus.CONNECTED
    assert connection.provider_raw_status == "WORKING"
    user = await h.users.get_by_phone(PHONE)
    assert user[1] == "active"
    assert any("Echo" in text for _phone, text in h.bot.sent)
    row = await h.sessions.get(session_name)
    assert row is not None and row.pending_effect is None


async def test_events_before_connection_record_completes_onboarding() -> None:
    """WORKING can arrive before the create command completes (before the
    whatsapp_connections record exists): the state is persisted in
    waha_sessions, and the onboarding save reconciles + completes."""
    h = Harness()
    await h.users.create_user(PHONE, first_name="Gaddy")

    # The agent races the onboarding flow: it executes the create command
    # (emitting WORKING) while create_connection is still returning —
    # before the connection row is saved.
    original_allocate = h.sessions.allocate_and_enqueue_create

    async def racing_allocate(user_id: str, **kwargs: Any):
        assignment = await original_allocate(user_id, **kwargs)
        existing = await h.connections.get(
            ConnectionRef("waha", assignment.session_name)
        )
        assert existing is None, "connection row must not exist yet"
        await h.agent.emit_status(assignment.session_name, "WORKING")
        return assignment

    h.sessions.allocate_and_enqueue_create = racing_allocate  # type: ignore[method-assign]

    await h.onboarding.handle_onboarding_connect(PHONE)
    await _until(lambda: _has_connection(h))

    # The connection row is reconciled to WORKING; no leftover
    # PROVISIONING, no ready button.
    await _until(lambda: _connected(h))
    connection = await h.connections.get_by_user(USER)
    assert connection is not None
    assert connection.status is ConnectionStatus.CONNECTED
    user = await h.users.get_by_phone(PHONE)
    assert user[1] == "active"
    assert any("Echo" in text for _phone, text in h.bot.sent)
    assert not any("QR" in b[1] for b in h.bot.sent_buttons)


async def test_qr_command_restarts_existing_session_without_creating() -> None:
    """A stopped session is started (never re-created) on explicit user
    action; the QR then arrives through the event path."""
    h = Harness()
    await h.users.create_user(PHONE, first_name="Gaddy")
    from echo_v2.persistence.whatsapp_connections import StoredConnection

    session_name = "echo-0001"
    await h.connections.save(
        StoredConnection(
            user_id=USER,
            ref=ConnectionRef("waha", session_name),
            credentials=b"",
            webhook_token_hash=b"",
            status=ConnectionStatus.PAIRING_REQUIRED,
            provider_raw_status="STOPPED",
        )
    )
    h.sessions.rows[session_name] = WahaSessionAssignment(
        session_name=session_name,
        user_id=USER,
        worker_id="waha-1",
        status="pairing_required",
        raw_status="STOPPED",
        last_status_at=datetime(2026, 11, 26, 17, 0, 0, tzinfo=timezone.utc),
    )
    h.sessions._by_user[USER] = session_name
    h.waha.sessions.add(session_name)
    h.waha.status[session_name] = "STOPPED"

    # 'qr' command → enqueue start (never create) → agent executes →
    # SCAN_QR_CODE + QR image → delivered to the user.
    assert await h.onboarding.handle_onboarding_qr(PHONE) is True
    await h.agent.pump()  # executes the START command → QR event
    await _until(lambda: len(h.bot.sent_images) == 1)
    assert h.waha.create_calls == 0
    assert h.waha.start_calls == 1
    phone, _image, _caption = h.bot.sent_images[0]
    assert phone == PHONE


async def test_on_demand_click_uses_stored_qr_without_agent_roundtrip() -> None:
    """After the event path delivered + stored a QR, an explicit [הצג QR]
    click re-sends the stored image (short-lived) without new commands."""
    h = Harness()
    await h.users.create_user(PHONE, first_name="Gaddy")
    await h.onboarding.handle_onboarding_connect(PHONE)
    await _until(lambda: _has_connection(h))
    connection = await h.connections.get_by_user(USER)
    assert connection is not None
    session_name = connection.ref.provider_connection_id
    h.waha.status[session_name] = "SCAN_QR_CODE"
    h.waha.qr[session_name] = "cXItMQ=="
    await h.agent.emit_qr(session_name, "cXItMQ==")
    assert len(h.bot.sent_images) == 1

    # Explicit click → stored QR re-sent; no new agent commands.
    commands_before = len(h.sessions.commands)
    await h.onboarding.handle_onboarding_show_qr(PHONE)
    await _until(lambda: len(h.bot.sent_images) == 2)
    assert len(h.sessions.commands) == commands_before
    phone, image, _caption = h.bot.sent_images[1]
    assert phone == PHONE
    assert image == b"qr-1"


async def test_flag_off_routes_creates_to_default_provider() -> None:
    """Deployment safety: with WAHA onboarding disabled, new connections go
    to the default provider; existing WAHA connections still route to WAHA
    (manageable even when the flag is off)."""
    h = Harness(onboarding_enabled=False)
    await h.users.create_user(PHONE, first_name="Gaddy")

    await h.onboarding.handle_onboarding_connect(PHONE)
    await _until(lambda: h.default.create_calls == 1)
    connection = await h.connections.get_by_user(USER)
    assert connection is not None
    assert connection.ref.provider == "baileys"
    assert h.waha.create_calls == 0
    assert h.sessions.commands == {}

    # An existing WAHA connection still reaches the WAHA provisioner (the
    # default spy would return TIMEOUT instead of raising about the
    # missing assignment).
    from echo_v2.runtime.errors import PermanentError

    with pytest.raises(PermanentError, match="no WAHA assignment"):
        await h.router.get_pairing_qr(ConnectionRef("waha", "echo-nope"))


# --- Full parental Guard lifecycle through the real routing stack ---------------


class StubCommandHandlers:
    """Minimal CommandHandlers for the router (guard flow never uses them)."""

    async def handle_responsibility_done(self, event, active_id: str) -> None: ...
    async def handle_responsibility_snooze(
        self, event, active_id: str, preset: str | None
    ) -> None: ...
    async def handle_responsibility_dismiss(
        self, event, active_id: str, reason: str | None
    ) -> None: ...
    async def handle_responsibility_list(self, event) -> None: ...
    async def handle_digest_open(self, event) -> None: ...
    async def handle_guard_open(self, event) -> None: ...
    async def handle_list_done(self, event) -> None: ...


class StubSchedulingFlow:
    """The guard flow must never reach the scheduling flow."""

    def __init__(self) -> None:
        self.handled: list[Any] = []

        class _State:
            async def get(self, user_id: str):
                return None

        self._state_repo = _State()

    async def handle(self, event) -> None:
        self.handled.append(event)


class DeterministicSafetyAnalyzer:
    """Fake AI: always returns the same concerning assessment."""

    def __init__(self) -> None:
        self.conversations: list[Any] = []

    async def analyze(self, conversation) -> Any:
        from echo_v2.domain.guard_simple import ChildRole, SafetyAssessment

        self.conversations.append(conversation)
        messages = getattr(conversation, "messages", None) or []
        return SafetyAssessment(
            parent_should_know=True,
            child_role=ChildRole.TARGET,
            summary="חברות לכיתה לועגות לילד בקבוצה.",
            reason="לעג מתמשך המכוון כלפי הילד.",
            evidence_message_ids=tuple(m.id for m in messages),
            child_user_id=conversation.child_user_id,
            child_name=conversation.child_name,
            connection_id=conversation.connection_id,
            chat_id=conversation.chat_id,
            chat_type=conversation.chat_type,
            chat_name=conversation.chat_name,
            created_at=datetime.now(timezone.utc),
        )


class TemplateSendingScheduling:
    """SchedulingCreator stand-in that 'executes' the scheduled parent
    notification immediately through the bot (template message), resolving
    the recipient phone exactly like the real SchedulingService does."""

    def __init__(self, bot, users: FakeUserRepo) -> None:
        self._bot = bot
        self._users = users
        self.created: list[dict[str, Any]] = []

    async def create_once(self, **kwargs):
        from echo_v2.domain.scheduling import (
            ScheduledAction,
            ScheduledActionStatus,
        )

        action = ScheduledAction(
            id=f"action-{len(self.created) + 1}",
            user_id=kwargs["user_id"],
            type=kwargs["type"],
            execute_at_utc=kwargs["execute_at_utc"],
            timezone=kwargs["timezone_name"],
            status=ScheduledActionStatus.PENDING,
            payload=kwargs["payload"],
        )
        self.created.append(kwargs)
        payload = kwargs["payload"] or {}
        phone = await self._users.get_phone_by_id(kwargs["user_id"])
        assert phone is not None, "notification recipient has no phone"
        template = payload.get("template") or {}
        await self._bot.send_template(
            phone,
            template.get("name", "guard_security_alert_he"),
            template.get("language", "he"),
            template.get("body_params", []),
        )
        return action, True


class GuardHarness(Harness):
    """The WAHA harness plus the real bot routing stack (360dialog parser →
    BotCommandParser → BotCommandRouter → OnboardingService) and the real
    Guard ingestion → analysis → parent-notification services."""

    def __init__(self) -> None:
        super().__init__()
        from echo_v2.bot.flow_registry import BotFlowRegistry
        from echo_v2.bot.router import BotCommandRouter
        from echo_v2.integrations.dialog360.events import Dialog360EventAdapter
        from echo_v2.persistence.guard_repositories import (
            InMemoryGuardianConsentRepository,
        )

        self.links = InMemoryGuardianChildLinkRepository()
        self.consents = InMemoryGuardianConsentRepository(links=self.links)
        # Re-wire onboarding with the guard repos (the base harness builds a
        # plain single-user service).
        self.onboarding = OnboardingService(
            bot=self.bot,  # type: ignore[arg-type]
            user_repo=self.users,  # type: ignore[arg-type]
            connection_repo=self.connections,
            provisioner=self.router,  # type: ignore[arg-type]
            webhook_base_url="https://echo.example",
            poll_interval=0.01,
            poll_max_attempts=3,
            waha_reconciler=self.service,
            guardian_child_links=self.links,  # type: ignore[arg-type]
            guardian_consents=self.consents,  # type: ignore[arg-type]
        )
        self.service.bind_onboarding_hooks(self.onboarding)

        class _Resolver:
            """Production-shaped resolver: normalizes the webhook phone to
            E.164 before lookup (like PostgresUserResolver)."""

            def __init__(self, users: FakeUserRepo) -> None:
                self._users = users

            async def resolve(self, phone: str):
                from echo_v2.persistence.identity import (
                    PhoneParseError,
                    normalize_phone_e164,
                )

                try:
                    normalized = normalize_phone_e164(phone)
                except PhoneParseError:
                    normalized = phone
                user = await self._users.get_by_phone(normalized)
                if user is None:
                    return None
                return (user[0], "Asia/Jerusalem")

        self.scheduling_flow = StubSchedulingFlow()
        self.command_router = BotCommandRouter(
            user_resolver=_Resolver(self.users),
            command_handlers=StubCommandHandlers(),  # type: ignore[arg-type]
            onboarding_entry=self.onboarding,  # type: ignore[arg-type]
            fallback_handler=self.scheduling_flow.handle,
            flow_registry=BotFlowRegistry(
                onboarding_service=self.onboarding,  # type: ignore[arg-type]
                scheduling_flow=self.scheduling_flow,  # type: ignore[arg-type]
            ),
        )
        self.adapter = Dialog360EventAdapter()

    async def webhook(self, payload: dict[str, Any]) -> None:
        """Production boundary: 360dialog webhook JSON → BotEvent → router."""
        event = self.adapter.parse(payload)
        assert event is not None, "webhook payload produced no BotEvent"
        await self.command_router.route(event)


def _d360_text(event_id: str, from_phone: str, body: str) -> dict[str, Any]:
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": from_phone.lstrip("+")}],
                            "messages": [
                                {
                                    "id": event_id,
                                    "type": "text",
                                    "from": from_phone.lstrip("+"),
                                    "timestamp": 1770000000,
                                    "text": {"body": body},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }


def _d360_contact(
    event_id: str, from_phone: str, child_wa_id: str, child_name: str
) -> dict[str, Any]:
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": from_phone.lstrip("+")}],
                            "messages": [
                                {
                                    "id": event_id,
                                    "type": "contacts",
                                    "from": from_phone.lstrip("+"),
                                    "timestamp": 1770000000,
                                    "contacts": [
                                        {
                                            "name": {"first_name": child_name},
                                            "phones": [{"wa_id": child_wa_id}],
                                        }
                                    ],
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }


def _d360_button_reply(
    event_id: str, from_phone: str, button_id: str, title: str
) -> dict[str, Any]:
    return {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": from_phone.lstrip("+")}],
                            "messages": [
                                {
                                    "id": event_id,
                                    "type": "interactive",
                                    "from": from_phone.lstrip("+"),
                                    "timestamp": 1770000000,
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {
                                            "id": button_id,
                                            "title": title,
                                        },
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }


GUARDIAN_PHONE = "+972500000101"
CHILD_PHONE = "+972500000202"
JOIN_PHRASE = "היי, אני רוצה להצתרף לאקו גארד".replace("הצתרף", "הצטרף")


async def test_full_guard_lifecycle_through_real_routing_and_waha() -> None:
    """Marketing entry → guardian registration → child contact → consent
    disclosure → tokenized callback → persisted consent → WAHA QR
    provisioning → connected-account verification → active link → child
    message ingestion → Guard assessment → parent notification.

    Every boundary is the real one: 360dialog webhook parsing, the bot
    command router, the onboarding service, the WAHA session service with
    a simulated agent, and the Guard analysis worker with a deterministic
    fake AI. Identities (guardian, child, connection, session) are
    asserted at each step.
    """
    from echo_v2.persistence.chat_repositories import (
        InMemoryChatStateRepository,
        InMemoryIngestionRepository,
        InMemoryMessageRepository,
    )
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardChatStateRepository,
    )
    from echo_v2.persistence.guard_simple_repositories import (
        InMemoryGuardSimpleAssessmentCommitRepository,
        InMemoryGuardSimpleAssessmentRepository,
    )
    from echo_v2.persistence.parent_attention_delivery import (
        InMemoryParentAttentionDeliveryOutcomeRepository,
        InMemoryParentAttentionDeliveryRepository,
    )
    from echo_v2.persistence.scheduled_actions import (
        InMemoryScheduledActionRepository,
    )
    from echo_v2.services.chat_ingestion import ChatIngestionService
    from echo_v2.services.guard_simple_processor import GuardSimpleProcessor
    from echo_v2.services.guard_simple_worker import GuardSimpleAnalysisWorker
    from echo_v2.services.parent_attention_delivery_service import (
        ParentAttentionDeliveryService,
    )

    h = GuardHarness()

    # 1. Marketing entry: the /guard-v2 wa.me deep-link prefills the join
    #    phrase. Unknown sender → guard onboarding asks for the name.
    await h.webhook(_d360_text("wa-evt-1", GUARDIAN_PHONE, JOIN_PHRASE))
    guardian_user = await h.users.get_by_phone(GUARDIAN_PHONE)
    assert guardian_user is not None
    assert guardian_user[1] == "awaiting_guardian_name"
    assert any("איך קוראים לך" in t for _p, t in h.bot.sent)

    # 2. Guardian registration (name).
    await h.webhook(_d360_text("wa-evt-2", GUARDIAN_PHONE, "דנה"))
    guardian_user = await h.users.get_by_phone(GUARDIAN_PHONE)
    assert guardian_user is not None
    assert guardian_user[1] == "active" and guardian_user[2] == "דנה"
    assert any("איש קשר" in t for _p, t in h.bot.sent)

    # 3. Child contact (vCard) → pending enrollment + consent disclosure.
    await h.webhook(
        _d360_contact("wa-evt-3", GUARDIAN_PHONE, CHILD_PHONE.lstrip("+"), "אוריה")
    )
    child_user = await h.users.get_by_phone(CHILD_PHONE)
    assert child_user is not None and child_user[2] == "אוריה"
    pending = await h.links.get_pending_for_guardian(guardian_user[0])
    assert len(pending) == 1 and pending[0].guardian_authorized_at is None
    authorize_buttons = [
        (phone, body, buttons)
        for phone, body, buttons in h.bot.sent_buttons
        if any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
    ]
    assert authorize_buttons, "consent disclosure was not presented"
    _phone, body, buttons = authorize_buttons[-1]
    assert "Echo Guard" in body and "/guard/privacy/versions/" in body
    assert buttons[0]["title"] == "אישור"
    challenge_token = str(buttons[0]["id"]).removeprefix("onboarding:authorize:")
    challenge = await h.consents.get_challenge(challenge_token)
    assert challenge is not None and challenge.status == "open"
    assert challenge.guardian_user_id == guardian_user[0]
    assert challenge.child_user_id == child_user[0]

    # 4. Tokenized interactive callback → durable consent + authorization.
    await h.webhook(
        _d360_button_reply(
            "wa-evt-4",
            GUARDIAN_PHONE,
            f"onboarding:authorize:{challenge_token}",
            "אישור",
        )
    )
    link = await h.links.get_pending_for_pair(
        guardian_user_id=guardian_user[0], child_user_id=child_user[0]
    )
    assert link is not None and link.guardian_authorized_at is not None
    consent_records = await h.consents.get_for_pair(
        guardian_user_id=guardian_user[0], child_user_id=child_user[0]
    )
    assert len(consent_records) == 1
    assert consent_records[0].provider_event_id == "wa-evt-4"
    assert consent_records[0].challenge_token == challenge_token
    # Scan instructions + child-bound QR button offered to the guardian.
    assert any("מכשירים מקושרים" in t for _p, t in h.bot.sent)
    qr_buttons = [
        buttons
        for _p, _b, buttons in h.bot.sent_buttons
        if any(str(b["id"]) == f"onboarding:show_qr:{child_user[0]}" for b in buttons)
    ]
    assert qr_buttons, "child-bound QR button was not offered"

    # 5. QR provisioning: the child-bound button starts the WAHA session.
    await h.webhook(
        _d360_button_reply(
            "wa-evt-5",
            GUARDIAN_PHONE,
            f"onboarding:show_qr:{child_user[0]}",
            "הצג QR",
        )
    )
    await _until(lambda: _has_child_connection(h, child_user[0]))
    child_conn = await h.connections.get_by_user(child_user[0])
    assert child_conn is not None
    assert child_conn.ref.provider == "waha"
    session_name = child_conn.ref.provider_connection_id
    assert h.default.create_calls == 0  # WAHA path, not the default provider
    # The QR-ready button is child-bound too.
    ready = [
        buttons
        for _p, _b, buttons in h.bot.sent_buttons
        if any(str(b["id"]) == f"onboarding:show_qr:{child_user[0]}" for b in buttons)
    ]
    assert ready

    # 6. The simulated agent creates the session; WAHA produces a QR that
    #    the agent forwards — delivered to the GUARDIAN's conversation.
    await h.agent.pump()
    await h.agent.emit_qr(session_name, "cXItMQ==")
    guardian_qrs = [
        (phone, image)
        for phone, image, _c in h.bot.sent_images
        if phone == GUARDIAN_PHONE
    ]
    assert len(guardian_qrs) == 1
    assert guardian_qrs[0][1] == b"qr-1"
    assert not any(phone == CHILD_PHONE for phone, _i, _c in h.bot.sent_images)

    # 7. The child's phone scans → WORKING with the provider-reported
    #    account identity → verified + link activation + parent success.
    await h.agent.emit_status(session_name, "WORKING", account_phone=CHILD_PHONE)
    child_conn = await h.connections.get_by_user(child_user[0])
    assert child_conn is not None
    assert child_conn.status is ConnectionStatus.CONNECTED
    active_link = await h.links.get_active_for_pair(
        guardian_user_id=guardian_user[0], child_user_id=child_user[0]
    )
    assert active_link is not None and active_link.safety_enabled_at is not None
    assert any("אומת" in t and phone == GUARDIAN_PHONE for phone, t in h.bot.sent)

    # 8. Incoming child message (production-shaped provider event) →
    #    real ingestion → guard queue state.
    messages_repo = InMemoryMessageRepository()
    guard_states = InMemoryGuardChatStateRepository()
    ingestion = ChatIngestionService(
        InMemoryIngestionRepository(
            messages_repo, InMemoryChatStateRepository(), guard_states
        ),
        child_link_repo=h.links,
        guard_chat_state_repo=guard_states,
        guard_simple_enabled=True,
        guard_simple_quiet_period_seconds=0.0,
        quiet_period_seconds=0.0,
    )
    now = datetime.now(timezone.utc)
    ingested = await ingestion.ingest_message(
        _child_message_event(child_conn.ref, "wamid-child-1", now),
        user_id=child_user[0],
        connection_id=str(child_conn.id),
    )
    assert ingested is True
    state = await guard_states.get(child_user[0], "972500000303@c.us")
    assert state is not None and state.activity_version == 1

    # 9. Guard assessment (deterministic fake AI) + parent notification.
    class _Users:
        async def get_user_info_by_id(self, user_id: str):
            phone = await h.users.get_phone_by_id(user_id)
            user = await h.users.get_by_phone(phone) if phone else None
            name = user[2] if user else None
            return ("Asia/Jerusalem", name)

        async def get_phone_by_id(self, user_id: str):
            return await h.users.get_phone_by_id(user_id)

    analyzer = DeterministicSafetyAnalyzer()
    assessments = InMemoryGuardSimpleAssessmentRepository()
    outcomes = InMemoryParentAttentionDeliveryOutcomeRepository()
    actions = InMemoryScheduledActionRepository()
    scheduling = TemplateSendingScheduling(h.bot, h.users)
    delivery = ParentAttentionDeliveryService(
        links=h.links,  # type: ignore[arg-type]
        users=_Users(),  # type: ignore[arg-type]
        delivery=InMemoryParentAttentionDeliveryRepository(),
        outcomes=outcomes,
        assessments=assessments,
        actions=actions,
        scheduling=scheduling,  # type: ignore[arg-type]
        enabled=True,
    )
    worker = GuardSimpleAnalysisWorker(
        state_repo=guard_states,
        processor=GuardSimpleProcessor(
            message_repo=messages_repo,
            analyzer=analyzer,  # type: ignore[arg-type]
            assessment_repo=assessments,
        ),
        commit_repo=InMemoryGuardSimpleAssessmentCommitRepository(
            guard_states, assessments, outcomes
        ),
        users=_Users(),  # type: ignore[arg-type]
        delivery=delivery,  # type: ignore[arg-type]
    )
    assert await worker.run_once() is True

    # The fake AI saw the real ingested conversation.
    assert len(analyzer.conversations) == 1
    conversation = analyzer.conversations[0]
    assert conversation.child_user_id == child_user[0]
    assert conversation.child_name == "אוריה"
    # The assessment is committed for the right child/chat.
    assert len(assessments.assessments) == 1
    assessment = assessments.assessments[0]
    assert assessment.child_user_id == child_user[0]
    assert assessment.chat_id == "972500000303@c.us"
    # The parent notification reached the GUARDIAN's conversation with the
    # child's name and the AI summary.
    assert len(scheduling.created) == 1
    templates = list(h.bot.sent_templates)
    assert templates
    phone, _template_name, params = templates[-1]
    assert phone == GUARDIAN_PHONE
    assert params and "אוריה" in params[0]

    # 10. An unrelated bot command still routes (WFM surface preserved).
    await h.webhook(_d360_text("wa-evt-6", GUARDIAN_PHONE, "קוד"))
    assert not h.scheduling_flow.handled  # guard flow never reaches scheduling


def _child_message_event(ref, provider_message_id: str, at: datetime):
    from echo_v2.ports.whatsapp import ProviderMessageEvent

    return ProviderMessageEvent(
        event_id=f"inbox:{provider_message_id}",
        connection=ref,
        chat_id="972500000303@c.us",
        provider_message_id=provider_message_id,
        direction=MessageDirection.INBOUND,
        source=MessageSource.USER,
        timestamp=at,
        kind=MessageKind.TEXT,
        text="אף אחד לא רוצה לדבר איתי בבית ספר",
        sender_id="972500000303@c.us",
        sender_name="חבר",
        chat_name=None,
        is_group=False,
    )


async def _has_child_connection(h: GuardHarness, child_user_id: str) -> bool:
    return await h.connections.get_by_user(child_user_id) is not None


# --- Multi-guardian async QR delivery ---------------------------------------------


async def test_second_guardian_requesting_pairing_receives_async_qr() -> None:
    """REGRESSION (multi-guardian): two guardians enroll the same child; the
    SECOND guardian requests pairing. The asynchronous WAHA QR event must
    reach the AUTHORIZED REQUESTING guardian (B) — never guardian A, never
    the child.

    Production invariant: an async pairing QR is delivered to the guardian
    who requested it; the child (who has no Echo bot chat) and other
    guardians never receive it.
    """
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardianChildLinkRepository,
        InMemoryGuardianConsentRepository,
    )

    h = Harness()
    links = InMemoryGuardianChildLinkRepository()
    guardian_a_phone = "+972500000301"
    guardian_b_phone = "+972500000302"
    guardian_a = await h.users.create_user(
        guardian_a_phone, first_name="אביב", onboarding_status="active"
    )
    guardian_b = await h.users.create_user(
        guardian_b_phone, first_name="בר", onboarding_status="active"
    )
    child = await h.users.create_user(CHILD_PHONE, first_name="אוריה")
    # Both guardians authorized for the same child.
    for guardian_id in (guardian_a, guardian_b):
        await links.upsert_pending(
            guardian_user_id=guardian_id,
            child_user_id=child,
            now=datetime.now(timezone.utc),
        )
        await links.authorize_guardian(
            guardian_user_id=guardian_id,
            child_user_id=child,
            now=datetime.now(timezone.utc),
        )
    # Re-wire onboarding with the multi-guardian links (base Harness has none).
    h.onboarding = OnboardingService(
        bot=h.bot,  # type: ignore[arg-type]
        user_repo=h.users,  # type: ignore[arg-type]
        connection_repo=h.connections,
        provisioner=h.router,  # type: ignore[arg-type]
        webhook_base_url="https://echo.example",
        poll_interval=0.01,
        poll_max_attempts=3,
        waha_reconciler=h.service,
        guardian_child_links=links,  # type: ignore[arg-type]
        guardian_consents=InMemoryGuardianConsentRepository(links=links),  # type: ignore[arg-type]
    )
    h.service.bind_onboarding_hooks(h.onboarding)

    # Guardian B (the second guardian) requests the QR.
    await h.onboarding.handle_onboarding_show_qr(guardian_b_phone, child)
    await _until(lambda: _has_child_connection(h, child))
    child_conn = await h.connections.get_by_user(child)
    assert child_conn is not None
    session_name = child_conn.ref.provider_connection_id

    # The agent creates the session and WAHA produces the QR — the async
    # event must route to guardian B only.
    await h.agent.pump()
    await h.agent.emit_qr(session_name, "cXItMQ==")
    assert len(h.bot.sent_images) == 1
    phone, image, _caption = h.bot.sent_images[0]
    assert phone == guardian_b_phone
    assert image == b"qr-1"
    assert not any(
        p in (guardian_a_phone, CHILD_PHONE) for p, _i, _c in h.bot.sent_images
    )

    # A QR REFRESH (new code, different image — identical images are
    # deduplicated by the QR-hash fence) keeps going to the requester.
    await h.agent.emit_qr(session_name, "cXItMg==")
    assert len(h.bot.sent_images) == 2
    assert h.bot.sent_images[1][0] == guardian_b_phone


async def test_async_qr_never_reaches_unauthorized_guardian() -> None:
    """REGRESSION (multi-guardian, security): guardian A requests pairing
    and is then revoked while guardian B is only PENDING-UNAUTHORIZED. The
    async QR event must be DROPPED — never delivered to unauthorized B, to
    guardian A (revoked), or to the child.

    Production invariant: no pairing QR is ever sent to an unauthorized
    guardian; when no authorized guardian exists, the QR is dropped.
    """
    from dataclasses import replace as _replace

    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardianChildLinkRepository,
        InMemoryGuardianConsentRepository,
    )

    h = Harness()
    links = InMemoryGuardianChildLinkRepository()
    guardian_a_phone = "+972500000301"
    guardian_b_phone = "+972500000302"
    guardian_a = await h.users.create_user(
        guardian_a_phone, first_name="אביב", onboarding_status="active"
    )
    guardian_b = await h.users.create_user(
        guardian_b_phone, first_name="בר", onboarding_status="active"
    )
    child = await h.users.create_user(CHILD_PHONE, first_name="אוריה")
    # Guardian A authorized; guardian B pending-UNAUTHORIZED.
    await links.upsert_pending(
        guardian_user_id=guardian_a,
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )
    await links.authorize_guardian(
        guardian_user_id=guardian_a,
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )
    await links.upsert_pending(
        guardian_user_id=guardian_b,
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )
    h.onboarding = OnboardingService(
        bot=h.bot,  # type: ignore[arg-type]
        user_repo=h.users,  # type: ignore[arg-type]
        connection_repo=h.connections,
        provisioner=h.router,  # type: ignore[arg-type]
        webhook_base_url="https://echo.example",
        poll_interval=0.01,
        poll_max_attempts=3,
        waha_reconciler=h.service,
        guardian_child_links=links,  # type: ignore[arg-type]
        guardian_consents=InMemoryGuardianConsentRepository(links=links),  # type: ignore[arg-type]
    )
    h.service.bind_onboarding_hooks(h.onboarding)

    # Guardian A requests the QR; provisioning starts.
    await h.onboarding.handle_onboarding_show_qr(guardian_a_phone, child)
    await _until(lambda: _has_child_connection(h, child))
    child_conn = await h.connections.get_by_user(child)
    assert child_conn is not None
    session_name = child_conn.ref.provider_connection_id

    # A's enrollment is revoked while the pairing is in flight.
    link_a = await links.get_pending_for_pair(
        guardian_user_id=guardian_a, child_user_id=child
    )
    assert link_a is not None
    links._links[(guardian_a, child)] = _replace(link_a, status="revoked")

    # The agent produces the QR — it must be dropped (no recipient is
    # authorized), never routed to unauthorized B, revoked A, or the child.
    await h.agent.pump()
    await h.agent.emit_qr(session_name, "cXItMQ==")
    assert h.bot.sent_images == []

    # Guardian B (unauthorized) still cannot even request pairing — the
    # provisioning gate re-presents the consent request instead.
    await h.onboarding.handle_onboarding_show_qr(guardian_b_phone, child)
    assert any(
        any(str(b["id"]).startswith("onboarding:authorize:") for b in buttons)
        for _p, body, buttons in h.bot.sent_buttons
        if "Echo Guard" in body
    )
    assert not any(p == guardian_b_phone for p, _i, _c in h.bot.sent_images)


async def test_async_qr_falls_back_to_most_recent_authorized_guardian() -> None:
    """Fallback after a restart mid-pairing (no requester recorded): the
    QR goes to the MOST-RECENTLY-AUTHORIZED guardian — deterministic, and
    never an unauthorized one."""
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardianChildLinkRepository,
        InMemoryGuardianConsentRepository,
    )

    h = Harness()
    links = InMemoryGuardianChildLinkRepository()
    guardian_a_phone = "+972500000301"
    guardian_b_phone = "+972500000302"
    guardian_a = await h.users.create_user(
        guardian_a_phone, first_name="אביב", onboarding_status="active"
    )
    guardian_b = await h.users.create_user(
        guardian_b_phone, first_name="בר", onboarding_status="active"
    )
    child = await h.users.create_user(CHILD_PHONE, first_name="אוריה")
    # Guardian A authorized first, guardian B (the newer enrollment)
    # authorized later.
    await links.upsert_pending(
        guardian_user_id=guardian_a,
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )
    await links.authorize_guardian(
        guardian_user_id=guardian_a,
        child_user_id=child,
        now=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
    )
    await links.upsert_pending(
        guardian_user_id=guardian_b,
        child_user_id=child,
        now=datetime.now(timezone.utc),
    )
    await links.authorize_guardian(
        guardian_user_id=guardian_b,
        child_user_id=child,
        now=datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc),
    )
    onboarding = OnboardingService(
        bot=h.bot,  # type: ignore[arg-type]
        user_repo=h.users,  # type: ignore[arg-type]
        connection_repo=h.connections,
        provisioner=h.router,  # type: ignore[arg-type]
        webhook_base_url="https://echo.example",
        poll_interval=0.01,
        poll_max_attempts=3,
        waha_reconciler=h.service,
        guardian_child_links=links,  # type: ignore[arg-type]
        guardian_consents=InMemoryGuardianConsentRepository(links=links),  # type: ignore[arg-type]
    )
    h.service.bind_onboarding_hooks(onboarding)

    # Simulate a restart: the QR event arrives with NO requester recorded
    # (fresh service instance, empty _pairing_requesters).
    await onboarding.deliver_pairing_qr(child, "cXItMQ==")
    assert len(h.bot.sent_images) == 1
    phone, _image, _caption = h.bot.sent_images[0]
    # Guardian B authorized most recently — B is the fallback recipient.
    assert phone == guardian_b_phone


async def _has_child_connection(h: Harness, child_user_id: str) -> bool:
    return await h.connections.get_by_user(child_user_id) is not None
