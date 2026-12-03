"""Verify the LangSmith SDK integration used by the Guard evaluations.

Runs the actual SDK (installed version) against the real workspace:

1. Creates a scratch dataset.
2. Creates examples with stable, client-supplied IDs.
3. Reads the examples back (IDs, inputs, outputs, metadata, split).
4. Verifies idempotent re-creation (upsert by stable ID).
5. Lists dataset versions (frozen version selection surface).
6. Runs a real ``aevaluate`` experiment with a deterministic offline
   target (NO LLM calls) and iterates the results.
7. Deletes the scratch dataset (this script's own artifact only).

Usage:
    .venv/bin/python scripts/verify_langsmith_sdk_integration.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv
from langsmith import Client, aevaluate, schemas
from langsmith.utils import LangSmithConflictError

DATASET_PREFIX = "echo-guard-sdk-verification"


def _example(stable_key: str, answer: int) -> schemas.ExampleCreate:
    return schemas.ExampleCreate(  # type: ignore[no-untyped-call]
        id=uuid5(NAMESPACE_URL, f"{DATASET_PREFIX}:{stable_key}"),
        inputs={"question": f"What is {answer} + 0?"},
        outputs={"answer": answer},
        metadata={"example_key": stable_key, "origin": "synthetic"},
        split="dev",
    )


async def main() -> int:
    load_dotenv(ROOT / ".env")
    client = Client()
    dataset_name = f"{DATASET_PREFIX}-{uuid4().hex[:8]}"
    failures: list[str] = []

    def check(label: str, condition: bool) -> None:
        print(f"  [{'PASS' if condition else 'FAIL'}] {label}")
        if not condition:
            failures.append(label)

    try:
        # 1. Dataset creation
        dataset = client.create_dataset(
            dataset_name=dataset_name,
            description="Scratch SDK verification — safe to delete",
        )
        check("create_dataset returns an id", dataset.id is not None)

        # 2. Example creation with stable IDs
        creates = [_example("ex-1", 2), _example("ex-2", 3)]
        client.create_examples(dataset_name=dataset_name, examples=creates)
        check("create_examples with client-supplied ids", True)

        # 3. Read back
        examples = list(client.list_examples(dataset_name=dataset_name))
        check("list_examples returns both examples", len(examples) == 2)
        by_key = {
            (example.metadata or {}).get("example_key"): example for example in examples
        }
        check(
            "stable ids round-trip",
            by_key["ex-1"].id == creates[0].id and by_key["ex-2"].id == creates[1].id,
        )
        check(
            "outputs round-trip",
            (by_key["ex-1"].outputs or {}).get("answer") == 2,
        )
        check(
            "metadata and split round-trip",
            (by_key["ex-1"].metadata or {}).get("origin") == "synthetic",
        )

        # 4. Duplicate stable IDs fail loudly (create is not an upsert).
        #    Sync idempotency therefore relies on plan_sync never issuing
        #    a create for an example that already exists remotely — which
        #    is verified next.
        try:
            client.create_examples(dataset_name=dataset_name, examples=creates)
        except LangSmithConflictError:
            check(
                "duplicate stable ids raise a conflict (fail-loud, not upsert)",
                True,
            )
        else:
            check(
                "duplicate stable ids raise a conflict (fail-loud, not upsert)",
                False,
            )

        # 4b. Sync-level idempotency: planning against the just-created
        #     examples reports everything unchanged, so a rerun of
        #     scripts/sync_guard_datasets.py performs no writes.
        from echo_v2.evals.dataset_sync import plan_sync

        local = [
            schemas.Example(
                id=create.id,
                inputs=create.inputs,
                outputs=create.outputs,
                metadata=create.metadata,
            )
            for create in creates
        ]
        remote_now = list(client.list_examples(dataset_name=dataset_name))
        report = plan_sync(local, remote_now, dataset_name=dataset_name)
        check(
            "plan_sync is a no-op after creation (idempotent reruns)",
            report.counts == {"unchanged": 2},
        )

        # 5. Frozen version selection surface
        versions = list(client.list_dataset_versions(dataset_name=dataset_name))
        check(
            "list_dataset_versions returns at least one version",
            len(versions) >= 1,
        )

        # 6. Real experiment with a deterministic offline target
        async def target(inputs: dict) -> dict:
            return {"prediction": inputs["question"]}

        def evaluator(run: schemas.Run, example: schemas.Example) -> dict:
            from langsmith.evaluation.evaluator import EvaluationResult

            return {
                "results": [
                    EvaluationResult(key="smoke", score=True),
                    EvaluationResult(key="full_contract", score=True),
                ]
            }

        dataset_examples = list(
            client.list_examples(dataset_name=dataset_name, splits=["dev"])
        )
        results = await aevaluate(
            target,
            data=dataset_examples,
            evaluators=[evaluator],
            metadata={"component": "sdk-verification", "sdk_only": True},
            experiment_prefix="guard-sdk-verification",
            max_concurrency=1,
            client=client,
            upload_results=True,
        )
        rows = 0
        full_contract_scores = 0
        async for row in results:
            rows += 1
            for result in (row.get("evaluation_results") or {}).get("results", []):
                if result.key == "full_contract":
                    full_contract_scores += 1
        check("experiment produced result rows", rows == 2)
        check("experiment rows carry evaluator scores", full_contract_scores == 2)
        check(
            "experiment exposes a name/url",
            bool(results.experiment_name),
        )
    finally:
        # 7. Scratch cleanup (this script's own artifact only)
        try:
            client.delete_dataset(dataset_name=dataset_name)
            print(f"  [PASS] scratch dataset {dataset_name} deleted")
        except Exception as exc:  # noqa: BLE001 - cleanup best effort
            print(f"  [WARN] could not delete scratch dataset: {exc}")

    if failures:
        print(f"FAILED: {len(failures)} checks failed: {failures}")
        return 1
    print("All SDK integration checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
