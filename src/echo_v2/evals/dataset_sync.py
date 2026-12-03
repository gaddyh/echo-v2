"""Idempotent LangSmith dataset synchronization for Guard evaluations.

The local canonical Gold fixtures are the migration source; LangSmith
becomes authoritative after migration is verified. This module never
deletes remote examples, never overwrites examples marked
``human_reviewed`` in their metadata, and reports every planned action
before anything is written.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from langsmith import schemas

from echo_v2.evals.canonical import (
    UPLOAD_RESTRICTED_ORIGINS,
    VALID_ORIGINS,
)

__all__ = [
    "SyncAction",
    "SyncReport",
    "apply_sync",
    "describe_workspace",
    "export_frozen",
    "plan_sync",
]

_EXAMPLE_KEY = "example_key"
_CONTENT_HASH = "content_hash"
_HUMAN_REVIEWED = "human_reviewed"
_ORIGIN = "origin"


class _DatasetWriter(Protocol):
    def create_dataset(self, dataset_name: str, **kwargs: Any) -> Any: ...

    def create_examples(
        self,
        *,
        dataset_name: str | None = None,
        examples: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> Any: ...

    def update_examples(
        self,
        *,
        dataset_name: str | None = None,
        updates: Sequence[Any] | None = None,
        **kwargs: Any,
    ) -> Any: ...


class _DatasetReader(Protocol):
    def list_datasets(self, **kwargs: Any) -> Any: ...

    def list_examples(self, dataset_name: str | None = None, **kwargs: Any) -> Any: ...

    def list_dataset_versions(self, **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class SyncAction:
    action: str  # create | update | unchanged | conflict | foreign | skipped
    example_key: str
    example_id: UUID | None
    detail: str = ""


@dataclass(frozen=True)
class SyncReport:
    dataset_name: str
    actions: tuple[SyncAction, ...]

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for action in self.actions:
            counts[action.action] = counts.get(action.action, 0) + 1
        return counts

    def render(self) -> str:
        lines = [
            f"dataset: {self.dataset_name}",
            f"counts: {json.dumps(self.counts, sort_keys=True)}",
        ]
        for action in self.actions:
            if action.action == "unchanged":
                continue
            lines.append(
                f"  {action.action:10s} {action.example_key} {action.detail}".rstrip()
            )
        return "\n".join(lines)


def plan_sync(
    local: Sequence[schemas.Example],
    remote: Sequence[schemas.Example],
    *,
    dataset_name: str,
) -> SyncReport:
    """Compute the actions needed to make ``dataset_name`` match ``local``.

    Matching is by ``metadata.example_key``; change detection is by
    ``metadata.content_hash``. Remote examples without an ``example_key``
    are foreign and never touched. Remote examples flagged
    ``human_reviewed`` are never modified when content differs — they are
    reported as conflicts for a human decision.
    """
    remote_by_key: dict[str, schemas.Example] = {}
    foreign = 0
    for example in remote:
        metadata = example.metadata or {}
        key = metadata.get(_EXAMPLE_KEY)
        if not isinstance(key, str):
            foreign += 1
            continue
        remote_by_key[key] = example

    actions: list[SyncAction] = []
    seen_keys: set[str] = set()
    for example in local:
        metadata = example.metadata or {}
        key = metadata.get(_EXAMPLE_KEY)
        if not isinstance(key, str):
            raise TypeError("local examples must carry metadata.example_key")
        if key in seen_keys:
            raise ValueError(f"duplicate local example_key: {key}")
        seen_keys.add(key)
        origin = metadata.get(_ORIGIN)
        if origin in UPLOAD_RESTRICTED_ORIGINS:
            actions.append(
                SyncAction(
                    action="skipped",
                    example_key=key,
                    example_id=example.id,
                    detail="privacy-restricted origin (real conversation)",
                )
            )
            continue
        if origin not in VALID_ORIGINS:
            # Fail closed: unknown provenance is never uploaded.
            actions.append(
                SyncAction(
                    action="skipped",
                    example_key=key,
                    example_id=example.id,
                    detail=f"unknown origin {origin!r} — refusing to upload",
                )
            )
            continue
        existing = remote_by_key.get(key)
        if existing is None:
            actions.append(
                SyncAction(
                    action="create",
                    example_key=key,
                    example_id=example.id,
                )
            )
            continue
        if existing.id != example.id:
            actions.append(
                SyncAction(
                    action="conflict",
                    example_key=key,
                    example_id=existing.id,
                    detail=("remote example id does not match the stable local id"),
                )
            )
            continue
        remote_hash = (existing.metadata or {}).get(_CONTENT_HASH)
        local_hash = metadata.get(_CONTENT_HASH)
        if remote_hash == local_hash:
            actions.append(
                SyncAction(
                    action="unchanged",
                    example_key=key,
                    example_id=example.id,
                )
            )
            continue
        if (existing.metadata or {}).get(_HUMAN_REVIEWED) is True:
            actions.append(
                SyncAction(
                    action="conflict",
                    example_key=key,
                    example_id=example.id,
                    detail=(
                        "content changed but remote example is "
                        "human_reviewed — refusing to overwrite"
                    ),
                )
            )
            continue
        actions.append(
            SyncAction(
                action="update",
                example_key=key,
                example_id=example.id,
                detail=f"content_hash {remote_hash} -> {local_hash}",
            )
        )
    for key, example in remote_by_key.items():
        if key not in seen_keys:
            actions.append(
                SyncAction(
                    action="foreign",
                    example_key=key,
                    example_id=example.id,
                    detail="remote-only example (never deleted)",
                )
            )
    if foreign:
        actions.append(
            SyncAction(
                action="foreign",
                example_key=f"<{foreign} examples without example_key>",
                example_id=None,
            )
        )
    return SyncReport(dataset_name=dataset_name, actions=tuple(actions))


def apply_sync(
    client: _DatasetWriter,
    report: SyncReport,
    local: Sequence[schemas.Example],
    remote: Sequence[schemas.Example],
    *,
    dry_run: bool = True,
    dataset_exists: bool = True,
) -> SyncReport:
    """Execute a planned sync.

    ``dry_run=True`` (the default) performs no writes. Creates are
    batched through ``create_examples`` with the stable example IDs so a
    rerun is a no-op; updates preserve reviewer-added remote metadata
    keys while overlaying the canonical local keys.
    """
    if dry_run:
        return report
    if not dataset_exists:
        client.create_dataset(
            dataset_name=report.dataset_name,
            description=(
                "Echo Guard evaluation Gold — managed by scripts/sync_guard_datasets.py"
            ),
        )
    local_by_key = {
        (example.metadata or {}).get(_EXAMPLE_KEY, ""): example for example in local
    }
    remote_by_key = {
        (example.metadata or {}).get(_EXAMPLE_KEY, ""): example
        for example in remote
        if isinstance((example.metadata or {}).get(_EXAMPLE_KEY), str)
    }
    creates = [
        schemas.ExampleCreate(  # type: ignore[no-untyped-call]
            id=action.example_id,
            inputs=local_by_key[action.example_key].inputs,
            outputs=local_by_key[action.example_key].outputs,
            metadata=local_by_key[action.example_key].metadata,
            split=(local_by_key[action.example_key].metadata or {}).get("split"),
        )
        for action in report.actions
        if action.action == "create"
    ]
    if creates:
        client.create_examples(dataset_name=report.dataset_name, examples=creates)
    updates = [
        schemas.ExampleUpdate(  # type: ignore[no-untyped-call]
            id=action.example_id,
            inputs=local_by_key[action.example_key].inputs,
            outputs=local_by_key[action.example_key].outputs,
            metadata=_merged_metadata(action.example_key, local_by_key, remote_by_key),
        )
        for action in report.actions
        if action.action == "update"
    ]
    if updates:
        client.update_examples(dataset_name=report.dataset_name, updates=updates)
    return report


def _merged_metadata(
    example_key: str,
    local_by_key: dict[str, schemas.Example],
    remote_by_key: dict[str, schemas.Example],
) -> dict[str, Any]:
    """Local canonical keys win; reviewer-added remote keys survive."""
    merged: dict[str, Any] = {}
    remote_example = remote_by_key.get(example_key)
    if remote_example is not None:
        merged.update(remote_example.metadata or {})
    local_example = local_by_key.get(example_key)
    if local_example is not None:
        merged.update(local_example.metadata or {})
    return merged


def describe_workspace(client: _DatasetReader) -> list[dict[str, Any]]:
    """List existing echo-guard datasets (read-only workspace inspection)."""
    found: list[dict[str, Any]] = []
    for dataset in client.list_datasets():
        name = getattr(dataset, "name", None)
        if not name or not str(name).startswith("echo-guard"):
            continue
        examples = list(client.list_examples(dataset_name=str(name)))
        found.append(
            {
                "dataset_name": str(name),
                "example_count": len(examples),
                "created_at": str(getattr(dataset, "created_at", "")),
            }
        )
    return found


def export_frozen(
    client: _DatasetReader,
    dataset_name: str,
    path: Path,
    *,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Export a frozen dataset version for backup and reproducibility."""
    versions = [
        {
            "tags": list(version.tags or []),
            "as_of": version.as_of.isoformat(),
        }
        for version in client.list_dataset_versions(dataset_name=dataset_name)
    ]
    examples = [
        {
            "id": str(example.id),
            "inputs": example.inputs,
            "outputs": example.outputs,
            "metadata": example.metadata,
        }
        for example in client.list_examples(dataset_name=dataset_name, as_of=as_of)
    ]
    payload = {
        "dataset_name": dataset_name,
        "as_of": as_of,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "versions": versions,
        "example_count": len(examples),
        "examples": examples,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload
