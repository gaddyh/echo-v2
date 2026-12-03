"""Sync Guard evaluation datasets to LangSmith.

Dry-run by default. ``--apply`` is required to write anything, and the
tool never deletes remote examples or overwrites examples marked
``human_reviewed``. Privacy-restricted conversations (real,
pseudonymized production content) are never uploaded unless
``--allow-real-conversations`` is passed explicitly.

Usage:
    .venv/bin/python scripts/sync_guard_datasets.py --list
    .venv/bin/python scripts/sync_guard_datasets.py --plan security
    .venv/bin/python scripts/sync_guard_datasets.py --plan all
    .venv/bin/python scripts/sync_guard_datasets.py --apply security
    .venv/bin/python scripts/sync_guard_datasets.py --export-frozen \\
        security tests/evaluation/results/frozen_security.json
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv
from langsmith import Client, schemas
from langsmith.utils import LangSmithNotFoundError

from echo_v2.evals.dataset_sync import (
    apply_sync,
    describe_workspace,
    export_frozen,
    plan_sync,
)
from echo_v2.evals.examples import (
    DATASET_EXPOSURE,
    DATASET_EXPOSURE_JUDGE,
    DATASET_INCIDENT_MATCHER,
    DATASET_SECURITY,
    DATASET_SECURITY_JUDGE,
    build_examples,
)
from tests.evaluation.guard.eval_support import (
    load_gold,
    matcher_examples,
    options_from_env,
)

DATASETS: dict[str, str] = {
    "security": DATASET_SECURITY,
    "exposure": DATASET_EXPOSURE,
    "security-judge": DATASET_SECURITY_JUDGE,
    "exposure-judge": DATASET_EXPOSURE_JUDGE,
    "incident-matcher": DATASET_INCIDENT_MATCHER,
}


def _analyzer_examples(name: str, include_real: bool) -> list[schemas.Example]:
    options = options_from_env()
    return build_examples(
        load_gold(),
        analyzer=name,
        case_ids=options.case_ids,
        family=options.family,
        split=options.split,
        include_restricted=include_real,
    )


def _judge_examples(guard_type: str) -> list[schemas.Example]:
    from uuid import NAMESPACE_URL, uuid5

    from tests.evaluation.guard.guard_judge_eval_cases import (
        generate_judge_cases,
    )

    examples: list[schemas.Example] = []
    for case in generate_judge_cases(guard_type):  # type: ignore[arg-type]
        example_key = f"judge:{case.case_key}"
        examples.append(
            schemas.Example(
                id=uuid5(
                    NAMESPACE_URL,
                    f"echo-guard:{DATASETS[guard_type + '-judge']}:{example_key}",
                ),
                inputs={
                    "serialized_input": case.serialized_input,
                    "analyzer_output": case.analyzer_output,
                    "analyzer_model": _analyzer_model(guard_type),
                    "analyzer_prompt_version": case.analyzer_prompt_version,
                    "analyzer_version": case.analyzer_version,
                    "analyzer_policy": case.analyzer_policy,
                    "context_hash": case.context_hash,
                },
                outputs={
                    "expected_verdict": case.expected_verdict,
                    "expected_failure_categories": list(
                        case.expected_failure_categories
                    ),
                },
                metadata={
                    "schema_version": "guard-canonical-v1",
                    "example_key": example_key,
                    "guard_type": guard_type,
                    "case_id": case.case_id,
                    "checkpoint_id": case.checkpoint_id,
                    "variant": case.variant,
                    "variant_group": case.variant_group,
                    "family": "judge",
                    "split": "dev",
                    "source": "generated from echo-guard-"
                    + guard_type
                    + " canonical gold",
                    "origin": "synthetic",
                    "content_hash": case.context_hash,
                },
            )
        )
    return examples


def _analyzer_model(guard_type: str) -> str:
    import os

    shared = (
        os.environ.get("GUARD_SIMPLE_LLM_MODEL")
        or os.environ.get("GUARD_LLM_MODEL_NAME")
        or os.environ.get("LLM_MODEL_NAME")
        or "gpt-4.1"
    )
    specific = (
        "GUARD_SIMPLE_LLM_MODEL"
        if guard_type == "security"
        else "GUARD_EXPOSURE_LLM_MODEL"
    )
    return os.environ.get(specific) or shared


def _local_examples(name: str, allow_real: bool) -> list[schemas.Example]:
    if name in ("security", "exposure"):
        return _analyzer_examples(name, allow_real)
    if name in ("security-judge", "exposure-judge"):
        return _judge_examples(name.removesuffix("-judge"))
    return matcher_examples()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "datasets",
        nargs="*",
        choices=[*DATASETS, "all"],
        help="Datasets to sync (default: all).",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Print the sync plan without writing (default behavior).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write to LangSmith (requires LANGSMITH_API_KEY).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List existing echo-guard datasets in the workspace.",
    )
    parser.add_argument(
        "--export-frozen",
        metavar="PATH",
        help="Export the dataset's current content to a local JSON file.",
    )
    parser.add_argument(
        "--as-of",
        help="Frozen version tag or ISO datetime for export/remote reads.",
    )
    parser.add_argument(
        "--allow-real-conversations",
        action="store_true",
        help=(
            "Explicitly allow uploading privacy-restricted "
            "(real_pseudonymized) conversations. Requires documented "
            "authorization."
        ),
    )
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    client = Client()

    if args.list:
        existing = describe_workspace(client)
        if not existing:
            print("No echo-guard datasets exist in this workspace.")
        for dataset in existing:
            print(
                f"{dataset['dataset_name']}: {dataset['example_count']} examples"
                f" (created {dataset['created_at']})"
            )
        return 0

    names = args.datasets or ["all"]
    if "all" in names:
        selected = list(DATASETS)
    else:
        selected = names
    if not selected:
        parser.error("no datasets selected")

    for name in selected:
        dataset_name = DATASETS[name]
        local = _local_examples(name, args.allow_real_conversations)
        try:
            remote = list(client.list_examples(dataset_name=dataset_name))
        except LangSmithNotFoundError:
            remote = []
        report = plan_sync(local, remote, dataset_name=dataset_name)
        if args.export_frozen:
            export_path = Path(args.export_frozen)
            payload = export_frozen(client, dataset_name, export_path, as_of=args.as_of)
            print(
                f"exported {payload['example_count']} examples from "
                f"{dataset_name} to {export_path}"
            )
            continue
        print(f"== {name} -> {dataset_name} ==")
        print(report.render())
        if args.apply:
            dataset_ids = [
                dataset.id
                for dataset in client.list_datasets(dataset_name=dataset_name)
            ]
            apply_sync(
                client,
                report,
                local,
                remote,
                dry_run=False,
                dataset_exists=bool(dataset_ids),
            )
            print("applied.")
        else:
            print("(dry-run — pass --apply to write)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
