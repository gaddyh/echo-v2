"""Build LangSmith examples for the Guard evaluation datasets.

Examples are the unit of evaluation: one labeled checkpoint per analyzer
example. The example ``inputs`` contain only information the production
analyzer would see at that checkpoint (the conversation prefix plus chat
metadata). Gold expectations live in ``outputs`` and are never mixed into
the analyzer input.

The same builders produce local examples (used by the runners before the
LangSmith migration is approved) and the payloads uploaded by the
dataset sync utility, so both sources are guaranteed identical.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from langsmith import schemas

from echo_v2.evals.canonical import (
    UPLOAD_RESTRICTED_ORIGINS,
    CanonicalCase,
    CanonicalCheckpoint,
    CanonicalGoldDataset,
    checkpoint_prefix,
)

__all__ = [
    "DATASET_EXPOSURE",
    "DATASET_EXPOSURE_JUDGE",
    "DATASET_INCIDENT_MATCHER",
    "DATASET_NEWSLETTER",
    "DATASET_NEWSLETTER_JUDGE",
    "DATASET_SECURITY",
    "DATASET_SECURITY_JUDGE",
    "EVAL_CLOCK",
    "ExampleFilter",
    "build_examples",
    "conversation_payload",
    "example_content_hash",
    "exposure_example_key",
    "newsletter_example_key",
    "restricted_case_ids",
    "security_example_key",
    "with_content_hash",
]

DATASET_SECURITY = "echo-guard-security"
DATASET_EXPOSURE = "echo-guard-exposure"
DATASET_NEWSLETTER = "echo-guard-newsletter"
DATASET_SECURITY_JUDGE = "echo-guard-security-judge"
DATASET_EXPOSURE_JUDGE = "echo-guard-exposure-judge"
DATASET_NEWSLETTER_JUDGE = "echo-guard-newsletter-judge"
DATASET_INCIDENT_MATCHER = "echo-guard-incident-matcher"

# Fixed evaluation clock: keeps prompts byte-stable across runs (prompt
# caching, reproducibility). Matches the clock the judge case generator
# historically used.
EVAL_CLOCK = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


def _stable_example_id(dataset_name: str, example_key: str) -> Any:
    return uuid5(NAMESPACE_URL, f"echo-guard:{dataset_name}:{example_key}")


# Metadata keys that participate in the content hash. The hash covers the
# actual example inputs, reference outputs and these immutable identity
# fields — never volatile fields, and never case IDs alone.
_IMMUTABLE_METADATA_KEYS = (
    "schema_version",
    "example_key",
    "case_id",
    "checkpoint_id",
    "family",
    "chat_type",
    "split",
    "source",
    "origin",
)


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def example_content_hash(
    *,
    inputs: Any,
    outputs: Any,
    metadata: dict[str, Any] | None,
) -> str:
    """Deterministic hash over example inputs, outputs and identity metadata.

    Any change to a conversation, an expected output, an analyzer output
    or the policy payload embedded in inputs changes this hash, so the
    sync reports an update (or a conflict for human-reviewed examples)
    instead of silently diverging. Stable example identities (uuid5 of
    the example key) are computed separately and never from this hash.
    """
    selected = {key: (metadata or {}).get(key) for key in _IMMUTABLE_METADATA_KEYS}
    payload = {
        "inputs": inputs,
        "outputs": outputs,
        "metadata": selected,
    }
    return hashlib.sha256(_stable_json(payload).encode()).hexdigest()


def with_content_hash(example: schemas.Example) -> schemas.Example:
    """Return the example with a correct content hash in its metadata."""
    metadata = dict(example.metadata or {})
    metadata["content_hash"] = example_content_hash(
        inputs=example.inputs, outputs=example.outputs, metadata=metadata
    )
    return schemas.Example(
        id=example.id,
        inputs=example.inputs,
        outputs=example.outputs,
        metadata=metadata,
    )


def security_example_key(case_id: str, checkpoint_id: str) -> str:
    return f"security:{case_id}:{checkpoint_id}"


def exposure_example_key(case_id: str, checkpoint_id: str) -> str:
    return f"exposure:{case_id}:{checkpoint_id}"


def newsletter_example_key(case_id: str, checkpoint_id: str) -> str:
    return f"newsletter:{case_id}:{checkpoint_id}"


def conversation_payload(
    case: CanonicalCase, prefix: tuple[Any, ...]
) -> dict[str, Any]:
    """The production-visible conversation snapshot at a checkpoint."""
    return {
        "child_user_id": "gold-child",
        "child_name": case.child_name,
        "chat_id": case.chat_id or case.case_id,
        "chat_type": case.chat_type,
        "connection_id": "gold-connection",
        "timezone": "Asia/Jerusalem",
        "window_start": EVAL_CLOCK.replace(
            hour=0, minute=0, second=0, microsecond=0
        ).isoformat(),
        "window_end": EVAL_CLOCK.isoformat(),
        "monitored_child_role": "child",
        "messages": [
            {
                "id": message.id,
                "sender": message.sender,
                "text": message.text,
                **(
                    {"enrichment_status": message.enrichment_status}
                    if message.enrichment_status is not None
                    else {}
                ),
            }
            for message in prefix
        ],
    }


def _base_metadata(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint, example_key: str
) -> dict[str, Any]:
    return {
        "schema_version": "guard-canonical-v1",
        "example_key": example_key,
        "case_id": case.case_id,
        "checkpoint_id": checkpoint.after_message_id,
        "family": case.family,
        "chat_type": case.chat_type,
        "split": case.split,
        "source": case.source,
        "origin": case.origin,
    }


def security_example(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint
) -> schemas.Example:
    if checkpoint.security is None:
        raise ValueError(
            f"{case.case_id}@{checkpoint.after_message_id}: no security label"
        )
    example_key = security_example_key(case.case_id, checkpoint.after_message_id)
    security = checkpoint.security
    return with_content_hash(
        schemas.Example(
            id=_stable_example_id(DATASET_SECURITY, example_key),
            inputs={
                "conversation": conversation_payload(
                    case, checkpoint_prefix(case, checkpoint.after_message_id)
                )
            },
            outputs={
                "expected_parent_should_know": list(
                    security.accepted_parent_should_know
                ),
                "expected_child_roles": (
                    None
                    if security.accepted_child_roles is None
                    else [role.value for role in security.accepted_child_roles]
                ),
                "expected_categories": (
                    None
                    if security.accepted_categories is None
                    else list(security.accepted_categories)
                ),
                "required_evidence_message_ids": list(
                    security.required_evidence_message_ids
                ),
            },
            metadata=_base_metadata(case, checkpoint, example_key),
        )
    )


def exposure_example(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint
) -> schemas.Example:
    if checkpoint.exposure is None:
        raise ValueError(
            f"{case.case_id}@{checkpoint.after_message_id}: no exposure label"
        )
    example_key = exposure_example_key(case.case_id, checkpoint.after_message_id)
    exposure = checkpoint.exposure
    return with_content_hash(
        schemas.Example(
            id=_stable_example_id(DATASET_EXPOSURE, example_key),
            inputs={
                "conversation": conversation_payload(
                    case, checkpoint_prefix(case, checkpoint.after_message_id)
                )
            },
            outputs={
                "expected_significant_exposure": list(
                    exposure.accepted_significant_exposure
                ),
                "expected_category": exposure.expected_category,
                "required_evidence_message_ids": list(
                    exposure.required_evidence_message_ids
                ),
            },
            metadata=_base_metadata(case, checkpoint, example_key),
        )
    )


def newsletter_example(
    case: CanonicalCase, checkpoint: CanonicalCheckpoint
) -> schemas.Example:
    if checkpoint.newsletter is None:
        raise ValueError(
            f"{case.case_id}@{checkpoint.after_message_id}: no newsletter label"
        )
    example_key = newsletter_example_key(case.case_id, checkpoint.after_message_id)
    newsletter = checkpoint.newsletter
    return with_content_hash(
        schemas.Example(
            id=_stable_example_id(DATASET_NEWSLETTER, example_key),
            inputs={
                "conversation": conversation_payload(
                    case, checkpoint_prefix(case, checkpoint.after_message_id)
                )
            },
            outputs={
                "expected_parent_should_know": list(
                    newsletter.accepted_parent_should_know
                ),
                "expected_categories": (
                    None
                    if newsletter.accepted_categories is None
                    else list(newsletter.accepted_categories)
                ),
                "required_evidence_message_ids": list(
                    newsletter.required_evidence_message_ids
                ),
            },
            metadata=_base_metadata(case, checkpoint, example_key),
        )
    )


def restricted_case_ids(dataset: CanonicalGoldDataset) -> tuple[str, ...]:
    """Cases whose origin blocks automatic LangSmith upload."""
    return tuple(
        case.case_id
        for case in dataset.cases
        if case.origin in UPLOAD_RESTRICTED_ORIGINS
    )


class ExampleFilter:
    """Filtering shared by the runners and the dataset sync utility."""

    def __init__(
        self,
        *,
        case_ids: tuple[str, ...] = (),
        family: str | None = None,
        split: str | None = None,
        include_restricted: bool = False,
        limit: int | None = None,
    ) -> None:
        self._case_ids = frozenset(case_ids)
        self._family = family
        self._split = split
        self._include_restricted = include_restricted
        self._limit = limit
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive")

    def matches(self, case: CanonicalCase) -> bool:
        if self._case_ids and case.case_id not in self._case_ids:
            return False
        if self._family is not None and case.family != self._family:
            return False
        if self._split is not None and case.split != self._split:
            return False
        return self._include_restricted or (
            case.origin not in UPLOAD_RESTRICTED_ORIGINS
        )

    def apply_limit(self, examples: list[schemas.Example]) -> list[schemas.Example]:
        if self._limit is None:
            return examples
        return examples[: self._limit]


def build_examples(
    dataset: CanonicalGoldDataset,
    *,
    analyzer: str,
    case_ids: tuple[str, ...] = (),
    family: str | None = None,
    split: str | None = None,
    include_restricted: bool = False,
    limit: int | None = None,
) -> list[schemas.Example]:
    """Build analyzer examples from canonical Gold.

    ``analyzer`` selects which labeled checkpoints become examples:
    ``"security"`` or ``"exposure"``. Cases without a label for that
    analyzer contribute no examples — unlabeled is never scored.
    """
    if analyzer not in ("security", "exposure", "newsletter"):
        raise ValueError(f"unknown analyzer: {analyzer!r}")
    selector = ExampleFilter(
        case_ids=case_ids,
        family=family,
        split=split,
        include_restricted=include_restricted,
    )
    if analyzer == "security":
        builder = security_example
    elif analyzer == "newsletter":
        builder = newsletter_example
    else:
        builder = exposure_example
    examples: list[schemas.Example] = []
    for case in dataset.cases:
        if not selector.matches(case):
            continue
        for checkpoint in case.checkpoints:
            if analyzer == "security" and checkpoint.security is not None:
                examples.append(builder(case, checkpoint))
            if analyzer == "exposure" and checkpoint.exposure is not None:
                examples.append(builder(case, checkpoint))
            if analyzer == "newsletter" and checkpoint.newsletter is not None:
                examples.append(builder(case, checkpoint))
    if not examples:
        raise ValueError(
            "no examples matched the filter — check case IDs, family, "
            "split, and privacy-restricted origins"
        )
    return selector.apply_limit(examples)
