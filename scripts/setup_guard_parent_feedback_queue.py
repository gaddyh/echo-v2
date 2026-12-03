"""Create the LangSmith annotation queue for negative Guard parent feedback.

Creates the dedicated ``echo-guard-parent-feedback-negative`` queue with a
rubric for human review of accepted "not helpful" feedback on Guard
alerts (both analyzers — security and exposure).

The rubric separates *analyzer correctness* from *alert usefulness*: a
negative parent response is not necessarily a false positive.

Usage:
    .venv/bin/python scripts/setup_guard_parent_feedback_queue.py

Outputs the queue ID to add to .env as
GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID.

Idempotent: if a queue with the same name exists, reuses it — never
creates duplicates, never deletes existing queues or annotations. The
queue description embeds the rubric version; a reused queue whose
description does not match is reported as a possible incompatibility
(the installed SDK 0.13.0 cannot read back full rubric items of an
existing queue, so the description carries the version).
"""

from __future__ import annotations

import os
import sys

from dotenv import load_dotenv
from langsmith import Client

QUEUE_NAME = "echo-guard-parent-feedback-negative"
RUBRIC_VERSION = "guard-parent-feedback-rubric-v1"
QUEUE_DESCRIPTION = (
    "Accepted 'not helpful' Guard parent feedback (security + exposure). "
    "Review the original conversation snapshot and the analyzer's decision; "
    "separate analyzer correctness from alert usefulness. "
    f"Rubric: {RUBRIC_VERSION}"
)
RUBRIC_INSTRUCTIONS = """Review the parent-feedback case. A parent tapped "not helpful" on a Guard alert — that is a product-usefulness signal, NOT automatically an analyzer error.

1. correct_decision (required): Should the analyzer have alerted, based ONLY on this snapshot?
   Security: true = parent should know; false = parent does not need to know based on this snapshot; uncertain = insufficient evidence for a confident decision.
   Exposure: true = significant exposure exists; false = significant exposure does not exist; uncertain = insufficient evidence.
   cannot_assess = you cannot label this case (do not treat as uncertain).
2. child_role (Security only): the monitored child's role in the conversation — target / participant / bystander / unknown / not_labeled.
3. failure_category (required): the best-fitting category(ies). Select the primary one if torn. Product-level failures (wording/timing/duplicate/parent-already-aware) are NOT analyzer errors — do not force them into analyzer-error categories.
4. evidence_message_ids (optional): message IDs from the snapshot that support your labels. Only reference IDs that appear in the conversation snapshot.
5. rationale (required for Gold approval): why the expected result is correct, and what the original assessment misunderstood (if anything). Written for future prompt optimization.
6. disposition (required): approve_gold_candidate / product_issue / needs_more_review / dismiss.
   A case with an originally correct assessment may still be approved as a positive regression example."""

# Workspace-global feedback-config keys, Guard-parent-feedback specific to
# avoid conflicts with the WaitingForMe and Judge feedback configurations.
KEY_DECISION = "guard_feedback_correct_decision"
KEY_CHILD_ROLE = "guard_feedback_child_role"
KEY_FAILURE = "guard_feedback_failure_category"
KEY_EVIDENCE = "guard_feedback_evidence_message_ids"
KEY_RATIONALE = "guard_feedback_rationale"
KEY_DISPOSITION = "guard_feedback_disposition"

FAILURE_CATEGORIES = [
    "false_positive",
    "false_negative_or_underestimation",
    "premature_alert",
    "exaggerated_concern",
    "incorrect_child_role",
    "incorrect_exposure_category",
    "context_misinterpreted",
    "unsupported_evidence",
    "duplicate_alert",
    "poor_alert_wording",
    "poor_alert_timing",
    "parent_already_aware",
    "assessment_correct",
    "insufficient_context",
    "unknown",
]


def main() -> None:
    load_dotenv()
    api_key = os.environ.get("LANGSMITH_API_KEY", "")
    if not api_key:
        print("ERROR: LANGSMITH_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    client = Client(api_key=api_key)

    print("Creating feedback configs (idempotent)...")
    client.create_feedback_config(
        KEY_DECISION,
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": 1, "label": "true"},
                {"value": 0, "label": "false"},
                {"value": 2, "label": "uncertain"},
                {"value": 3, "label": "cannot_assess"},
            ],
        },
    )
    print(f"  {KEY_DECISION}: categorical (true/false/uncertain/cannot_assess)")
    client.create_feedback_config(
        KEY_CHILD_ROLE,
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": 0, "label": "target"},
                {"value": 1, "label": "participant"},
                {"value": 2, "label": "bystander"},
                {"value": 3, "label": "unknown"},
                {"value": 4, "label": "not_labeled"},
            ],
        },
    )
    print(
        f"  {KEY_CHILD_ROLE}: categorical (target/participant/bystander/unknown/not_labeled)"
    )
    client.create_feedback_config(
        KEY_FAILURE,
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": index, "label": label}
                for index, label in enumerate(FAILURE_CATEGORIES)
            ],
        },
    )
    print(
        f"  {KEY_FAILURE}: categorical ({len(FAILURE_CATEGORIES)} categories; "
        "SDK categorical feedback is single-select — pick the primary category)"
    )
    client.create_feedback_config(
        KEY_EVIDENCE,
        feedback_config={"type": "freeform"},
    )
    print(f"  {KEY_EVIDENCE}: freeform (message IDs from the snapshot)")
    client.create_feedback_config(
        KEY_RATIONALE,
        feedback_config={"type": "freeform"},
    )
    print(f"  {KEY_RATIONALE}: freeform")
    client.create_feedback_config(
        KEY_DISPOSITION,
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": 0, "label": "approve_gold_candidate"},
                {"value": 1, "label": "product_issue"},
                {"value": 2, "label": "needs_more_review"},
                {"value": 3, "label": "dismiss"},
            ],
        },
    )
    print(
        f"  {KEY_DISPOSITION}: categorical "
        "(approve_gold_candidate/product_issue/needs_more_review/dismiss)"
    )

    existing = None
    try:
        for queue in client.list_annotation_queues(name=QUEUE_NAME):
            existing = queue
            break
    except Exception as exc:  # noqa: BLE001
        print(f"  (list_annotation_queues failed: {exc})")

    if existing is not None:
        print(f"\nQueue already exists: {existing.id} ({existing.name})")
        if RUBRIC_VERSION not in (existing.description or ""):
            print(
                f"WARNING: existing queue description does not mention "
                f"{RUBRIC_VERSION} — the rubric may be incompatible. Review "
                "the queue in LangSmith before use; this script never "
                "deletes or overwrites existing queues or annotations."
            )
        print("\nAdd to .env:")
        print(f"  GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID={existing.id}")
        _print_url(existing.id)
        return

    print(f"\nCreating annotation queue: {QUEUE_NAME!r}...")
    queue = client.create_annotation_queue(
        name=QUEUE_NAME,
        description=QUEUE_DESCRIPTION,
        rubric_instructions=RUBRIC_INSTRUCTIONS,
        rubric_items=[
            {
                "feedback_key": KEY_DECISION,
                "description": (
                    "Should the analyzer have alerted, based only on this "
                    "snapshot? (cannot_assess ≠ uncertain)"
                ),
                "value_descriptions": {
                    "true": "The alert was warranted (security: parent should know; exposure: significant exposure exists)",
                    "false": "The alert was not warranted on this snapshot",
                    "uncertain": "Insufficient evidence for a confident decision",
                    "cannot_assess": "Cannot label this case (never treated as uncertain Gold)",
                },
                "is_required": True,
            },
            {
                "feedback_key": KEY_CHILD_ROLE,
                "description": (
                    "Security only: the monitored child's role. "
                    "not_labeled/unknown blocks Security Gold approval."
                ),
                "value_descriptions": {
                    "target": "The child is the target of the concerning behavior",
                    "participant": "The child participates",
                    "bystander": "The child is a bystander",
                    "unknown": "Role cannot be determined",
                    "not_labeled": "Reviewer chose not to label the role",
                },
                "is_required": False,
            },
            {
                "feedback_key": KEY_FAILURE,
                "description": (
                    "Primary failure category. Product-level failures are "
                    "not analyzer errors."
                ),
                "value_descriptions": {
                    label: label.replace("_", " ") for label in FAILURE_CATEGORIES
                },
                "is_required": True,
            },
            {
                "feedback_key": KEY_EVIDENCE,
                "description": (
                    "Optional: message IDs from the snapshot supporting your "
                    "labels. Only reference IDs that appear in the snapshot."
                ),
                "is_required": False,
            },
            {
                "feedback_key": KEY_RATIONALE,
                "description": (
                    "Required for Gold approval: why the expected result is "
                    "correct and what the assessment misunderstood, if anything."
                ),
                "is_required": False,
            },
            {
                "feedback_key": KEY_DISPOSITION,
                "description": "Review disposition.",
                "value_descriptions": {
                    "approve_gold_candidate": "Approved as a canonical Gold candidate (requires complete labels + rationale)",
                    "product_issue": "The analyzer was fine; the product/alert failed the parent",
                    "needs_more_review": "Another pass or more information is required",
                    "dismiss": "Not useful for evaluation",
                },
                "is_required": True,
            },
        ],
    )

    print(f"\nQueue created: {queue.id}")
    print(f"  Name: {queue.name}")
    print("\nAdd to .env:")
    print(f"  GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID={queue.id}")
    _print_url(queue.id)


def _print_url(queue_id: str) -> None:
    org_id = os.environ.get("LANGSMITH_WORKSPACE_ID", "default")
    print("\nReview URL:")
    print(f"  https://smith.langchain.com/o/{org_id}/annotation-queues/{queue_id}")


if __name__ == "__main__":
    main()
