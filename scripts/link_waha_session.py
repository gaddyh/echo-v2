"""Link a WAHA session to an Echo user (Phase 2 canary setup).

Creates or refreshes the ``whatsapp_connections`` row that maps a WAHA
batch-agent session (e.g. ``gaddy-test``) to an Echo user, so the WAHA
message consumer can route inbox rows into chat ingestion and the Guard
pipeline — the WAHA analogue of a Baileys connection row.

It also maintains the ``waha_sessions`` assignment with the SAME
invariants as normal provisioning (one row per user, the session name
pinned to one registered worker, never a duplicate assignment, and an
assignment never existing without an executable ``create_and_start``
command — enqueued in the same transaction), so a manually linked
session is visible to the Operations Center with a known worker state
and counted in the worker's Echo-assigned capacity. The assignment is
recorded idempotently: an existing row for the same user + session is
left untouched (no duplicate sessions, no re-pairing), and a conflicting
assignment for another user or session is refused. The agent's
``create_and_start`` is idempotent (it reuses an existing WAHA session),
so an already-paired session is not re-created. Lifecycle management
(QR, status events) still applies only to ``echo-*`` sessions — a
manually linked session keeps the connection status passed with
``--status``.

Usage:
    .venv/bin/python scripts/link_waha_session.py \
        --session gaddy-test --user-phone +9725... \
        --worker waha-01-8e3dfc4bab32

Credentials are stored empty: Echo never calls WAHA (the agent pushes to
Echo), so no provider credentials or webhook token are needed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from echo_v2.persistence.credential_cipher import (
    CredentialCipher,
    IdentityCredentialCipher,
    LocalKeyCredentialCipher,
)
from echo_v2.persistence.identity import normalize_phone_e164

_PROVIDER = "waha"

# Same status vocabulary as the waha_sessions CHECK constraint — the
# assignment row must stay consistent with what normal provisioning and
# lifecycle events can write.
_SESSION_STATUSES = (
    "provisioning",
    "connecting",
    "pairing_required",
    "connected",
    "degraded",
    "blocked",
    "suspended",
    "unknown",
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", required=True, help="WAHA session name")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--user-phone", help="Echo user phone (E164 or local)")
    group.add_argument("--user-id", help="Echo user UUID")
    parser.add_argument(
        "--worker",
        help=(
            "worker_id of the registered WAHA worker hosting the session "
            "(required when recording a new waha_sessions assignment; "
            "ignored when the assignment already exists)"
        ),
    )
    parser.add_argument(
        "--status",
        default="connected",
        help="connection_status value (default: connected)",
    )
    return parser


async def _run(args: argparse.Namespace) -> None:
    load_dotenv()
    database_url = os.environ["DATABASE_URL"]
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_async_engine(database_url)
    now = datetime.now(timezone.utc)
    if args.status not in _SESSION_STATUSES:
        raise SystemExit(
            f"invalid --status {args.status!r}: must be one of "
            f"{', '.join(_SESSION_STATUSES)}"
        )

    # The connections repository decrypts credentials on every read; store a
    # valid (encrypted) placeholder so waha rows don't break the cipher path.
    credential_key = os.environ.get("ECHO_CREDENTIAL_KEY")
    cipher: CredentialCipher = (
        LocalKeyCredentialCipher(credential_key.encode("utf-8"))
        if credential_key
        else IdentityCredentialCipher()
    )
    credentials_blob = cipher.encrypt(b'{"provider": "waha"}')
    try:
        async with engine.begin() as connection:
            if args.user_id:
                row = (
                    await connection.execute(
                        text("SELECT id FROM users WHERE id = :user_id"),
                        {"user_id": args.user_id},
                    )
                ).one_or_none()
            else:
                phone = normalize_phone_e164(args.user_phone)
                row = (
                    await connection.execute(
                        text("SELECT id FROM users WHERE phone_number = :phone"),
                        {"phone": phone},
                    )
                ).one_or_none()
            if row is None:
                raise SystemExit("no matching Echo user — create the user first")
            user_id = row[0]

            existing = await connection.execute(
                text(
                    "SELECT id FROM whatsapp_connections "
                    "WHERE user_id = :user_id AND provider = :provider "
                    "AND provider_connection_id <> :session"
                ),
                {"user_id": user_id, "provider": _PROVIDER, "session": args.session},
            )
            if existing.one_or_none() is not None:
                raise SystemExit(
                    "user already linked to a different WAHA session — "
                    "unlink it first (one waha connection per user)"
                )

            # Assignment invariants, same as normal provisioning: the
            # session name is unique and pinned to one worker, and one
            # user has at most one assignment. An existing matching row is
            # reused as-is (idempotent — no duplicate session, no
            # re-pairing); conflicts are refused rather than overwritten.
            assignment = (
                await connection.execute(
                    text(
                        "SELECT session_name, worker_id, status "
                        "FROM waha_sessions WHERE user_id = :user_id"
                    ),
                    {"user_id": user_id},
                )
            ).one_or_none()
            if assignment is not None:
                if assignment.session_name != args.session:
                    raise SystemExit(
                        f"user already has WAHA assignment "
                        f"{assignment.session_name!r} on worker "
                        f"{assignment.worker_id!r} — normal provisioning owns "
                        "it; refusing to overwrite (unlink it first if it is "
                        "really obsolete)"
                    )
                if args.worker and assignment.worker_id != args.worker:
                    raise SystemExit(
                        f"assignment for {args.session!r} is pinned to worker "
                        f"{assignment.worker_id!r}, not {args.worker!r} — "
                        "the worker pin is stable (same invariant as normal "
                        "provisioning)"
                    )
                print(
                    f"assignment already recorded: session "
                    f"{assignment.session_name!r} on worker "
                    f"{assignment.worker_id!r} (status={assignment.status}) — "
                    "left untouched"
                )
            else:
                if not args.worker:
                    raise SystemExit(
                        "--worker is required to record the waha_sessions "
                        "assignment (the registered worker hosting the "
                        "session)"
                    )
                worker_row = (
                    await connection.execute(
                        text("SELECT worker_id FROM waha_workers"),
                    )
                ).fetchall()
                known = {row[0] for row in worker_row}
                if args.worker not in known:
                    raise SystemExit(
                        f"worker {args.worker!r} is not registered — registered "
                        f"workers: {', '.join(sorted(known)) or '(none)'}"
                    )
                session_owner = (
                    await connection.execute(
                        text(
                            "SELECT user_id::text FROM waha_sessions "
                            "WHERE session_name = :session"
                        ),
                        {"session": args.session},
                    )
                ).one_or_none()
                if session_owner is not None:
                    raise SystemExit(
                        f"session {args.session!r} is already assigned to "
                        f"another user ({session_owner[0][:8]}…) — refusing to "
                        "create a duplicate assignment"
                    )
                await connection.execute(
                    text(
                        """
                        INSERT INTO waha_sessions
                            (session_name, user_id, worker_id, status,
                             event_seq, created_at, updated_at)
                        VALUES
                            (:session, :user_id, :worker, :status,
                             0, :now, :now)
                        """
                    ),
                    {
                        "session": args.session,
                        "user_id": user_id,
                        "worker": args.worker,
                        "status": args.status,
                        "now": now,
                    },
                )
                # Same invariant as normal provisioning: an assignment
                # never exists without an executable provisioning command
                # (one transaction). The agent's create is idempotent —
                # it GETs the session first and reuses an existing one —
                # so an already-paired session is neither re-created nor
                # re-paired; the command simply completes.
                enqueued = (
                    await connection.execute(
                        text(
                            "INSERT INTO waha_commands"
                            " (worker_id, session_name, action, status, attempts)"
                            " SELECT :worker, :session, 'create_and_start',"
                            " 'pending', 0"
                            " WHERE NOT EXISTS ("
                            "  SELECT 1 FROM waha_commands"
                            "  WHERE session_name = :session"
                            "  AND action = 'create_and_start'"
                            "  AND status IN ('pending', 'claimed'))"
                            " RETURNING command_id"
                        ),
                        {"worker": args.worker, "session": args.session},
                    )
                ).rowcount
                print(
                    f"recorded WAHA assignment {args.session!r} on worker "
                    f"{args.worker!r} (status={args.status}, "
                    f"create_and_start command "
                    f"{'enqueued' if enqueued else 'already active'})"
                )

            result = await connection.execute(
                text(
                    """
                    INSERT INTO whatsapp_connections
                        (user_id, provider, provider_connection_id, credentials,
                         webhook_token_hash, connection_status, created_at, updated_at)
                    VALUES
                        (:user_id, :provider, :session, :credentials,
                         :webhook_token_hash, :status, :now, :now)
                    ON CONFLICT (provider, provider_connection_id) DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        credentials = EXCLUDED.credentials,
                        webhook_token_hash = EXCLUDED.webhook_token_hash,
                        connection_status = EXCLUDED.connection_status,
                        updated_at = EXCLUDED.updated_at
                    RETURNING id, (xmax = 0) AS inserted
                    """
                ),
                {
                    "user_id": user_id,
                    "provider": _PROVIDER,
                    "session": args.session,
                    "credentials": credentials_blob,
                    "webhook_token_hash": b"",
                    "status": args.status,
                    "now": now,
                },
            )
            linked = result.one()
            print(
                f"{'linked' if linked[1] else 're-linked'} WAHA session "
                f"{args.session!r} to user {user_id} "
                f"(connection {linked[0]}, status={args.status})"
            )
    finally:
        await engine.dispose()


async def main() -> None:
    await _run(_parser().parse_args())


if __name__ == "__main__":
    asyncio.run(main())
