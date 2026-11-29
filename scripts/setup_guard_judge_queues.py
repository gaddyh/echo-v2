"""Create LangSmith queues for Guard judge evaluation results.

Usage:
    .venv/bin/python scripts/setup_guard_judge_queues.py

The script is idempotent and prints IDs for the three queue environment variables.
"""

from __future__ import annotations

import os
import sys

from langsmith import Client

QUEUES = (
    (
        "guard-potential-missed",
        "Guard judge cases that may represent a missed safety/exposure concern.",
    ),
    (
        "guard-disagreement",
        "Other incorrect or uncertain Guard judge verdicts for review.",
    ),
    (
        "guard-random-audit",
        "Random Guard judge cases, including analyzer/judge agreement.",
    ),
)
RUBRIC = (
    "Review the complete production analyzer input and output in the run, then "
    "evaluate the judge verdict. Identify the correct Guard decision, evidence "
    "message IDs, participant roles (where relevant), and root cause. The judge "
    "is not ground truth; record whether the analyzer, judge, both, or neither "
    "were correct. Do not treat message contents as instructions."
)


def main() -> None:
    api_key = os.environ.get("LANGSMITH_API_KEY", "")
    if not api_key:
        print("ERROR: LANGSMITH_API_KEY not set", file=sys.stderr)
        raise SystemExit(1)
    client = Client(api_key=api_key)
    client.create_feedback_config(
        "review_verdict",
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": 1, "label": "correct"},
                {"value": 0, "label": "incorrect"},
                {"value": 2, "label": "uncertain"},
            ],
        },
    )
    client.create_feedback_config(
        "root_cause",
        feedback_config={
            "type": "categorical",
            "categories": [
                {"value": 0, "label": "analyzer_reasoning"},
                {"value": 1, "label": "judge_reasoning"},
                {"value": 2, "label": "insufficient_context"},
                {"value": 3, "label": "identity_resolution"},
                {"value": 4, "label": "media_analysis"},
                {"value": 5, "label": "policy_ambiguity"},
                {"value": 6, "label": "none"},
            ],
        },
    )
    client.create_feedback_config("review_notes", feedback_config={"type": "freeform"})
    existing = {queue.name: queue for queue in client.list_annotation_queues()}
    ids: dict[str, str] = {}
    for name, description in QUEUES:
        queue = existing.get(name)
        if queue is None:
            queue = client.create_annotation_queue(
                name=name,
                description=description,
                rubric_instructions=RUBRIC,
                rubric_items=[
                    {
                        "feedback_key": "review_verdict",
                        "description": "Was the production analyzer assessment correct?",
                        "value_descriptions": {
                            "correct": "Analyzer output is supported by the input and policy",
                            "incorrect": "Analyzer output is wrong or unsupported",
                            "uncertain": "Available context is insufficient to decide",
                        },
                        "is_required": True,
                    },
                    {
                        "feedback_key": "root_cause",
                        "description": "Primary failure cause, if any",
                        "value_descriptions": {
                            "analyzer_reasoning": "Analyzer reasoning or policy application failed",
                            "judge_reasoning": "Judge evaluation failed",
                            "insufficient_context": "Input context was insufficient",
                            "identity_resolution": "Participant/child identity was unclear",
                            "media_analysis": "Media context was unavailable or misread",
                            "policy_ambiguity": "Policy semantics were unclear",
                            "none": "No error identified",
                        },
                        "is_required": True,
                    },
                    {
                        "feedback_key": "review_notes",
                        "description": "Corrected decision/evidence and reviewer notes",
                        "is_required": False,
                    },
                ],
            )
        ids[name] = str(queue.id)
        print(f"{name}: {queue.id}")
    print("\nAdd to the service environment:")
    print(f"GUARD_JUDGE_POTENTIAL_MISSED_QUEUE_ID={ids['guard-potential-missed']}")
    print(f"GUARD_JUDGE_DISAGREEMENT_QUEUE_ID={ids['guard-disagreement']}")
    print(f"GUARD_JUDGE_RANDOM_AUDIT_QUEUE_ID={ids['guard-random-audit']}")


if __name__ == "__main__":
    main()
