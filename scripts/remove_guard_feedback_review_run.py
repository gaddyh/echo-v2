"""Remove one Guard parent-feedback review run from the annotation queue.

Authorized retention/deletion path for the parent-feedback review loop.
Removes the queue item(s) referencing a single run from the dedicated
LangSmith annotation queue (``echo-guard-parent-feedback-negative``).

This removes the run from reviewer workflows ONLY: the underlying run
and its annotations are not deleted by this operation (the LangSmith SDK
has no per-run deletion API). Full removal of the review data
additionally requires deleting the review project
(``echo-guard-parent-feedback-review`` via the LangSmith UI or
``client.delete_project``) or a workspace retention policy. This script
never deletes projects automatically.

Usage:
    .venv/bin/python scripts/remove_guard_feedback_review_run.py --run-id <uuid>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from dotenv import load_dotenv
from langsmith import Client

from echo_v2.services.guard_parent_feedback_review_worker import (
    remove_review_from_queue,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="LangSmith run ID")
    parser.add_argument(
        "--queue-id",
        default=os.environ.get("GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID", ""),
        help="Annotation queue ID (default: GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID)",
    )
    args = parser.parse_args()

    load_dotenv()
    if not args.queue_id:
        print(
            "ERROR: queue id missing — set GUARD_PARENT_FEEDBACK_ANNOTATION_QUEUE_ID "
            "or pass --queue-id",
            file=sys.stderr,
        )
        sys.exit(1)

    client = Client(api_key=os.environ.get("LANGSMITH_API_KEY", ""))
    removed = asyncio.run(
        remove_review_from_queue(
            client, queue_id=args.queue_id, run_id=args.run_id
        )
    )
    if not removed:
        print(f"No queue items found referencing run {args.run_id}.")
        return
    print(
        f"Removed {removed} queue item(s) referencing run {args.run_id} "
        f"from annotation queue {args.queue_id}."
    )
    print(
        "Note: the underlying run and its annotations are not deleted by this "
        "operation (no per-run deletion API). To remove the data itself, "
        "delete the review project or apply a workspace retention policy."
    )


if __name__ == "__main__":
    main()
