"""Reproducibility metadata for Guard evaluation experiments."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

__all__ = [
    "EVAL_CONTRACT_VERSION",
    "collect_experiment_metadata",
    "git_commit",
    "git_dirty",
    "prompt_hash",
]

EVAL_CONTRACT_VERSION = "guard-eval-v1"

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _git(*args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() or None


def git_commit() -> str | None:
    return _git("rev-parse", "HEAD")


def git_dirty() -> bool:
    status = _git("status", "--porcelain")
    return bool(status)


def prompt_hash(prompt_text: str) -> str:
    return hashlib.sha256(prompt_text.encode()).hexdigest()


def collect_experiment_metadata(
    *,
    component: str,
    model: str,
    dataset_name: str,
    dataset_version: str | None = None,
    dataset_split: str | None = None,
    provider: str | None = None,
    reasoning_effort: str | None = None,
    analyzer_version: str | None = None,
    prompt_version: str | None = None,
    prompt_hash_value: str | None = None,
    repetitions: int = 1,
    dataset_source: str = "local",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the metadata recorded on every Guard experiment.

    Missing values are recorded as ``None`` rather than invented.
    """
    metadata: dict[str, Any] = {
        "component": component,
        "model": model,
        "provider": provider,
        "reasoning_effort": reasoning_effort,
        "analyzer_version": analyzer_version,
        "prompt_version": prompt_version,
        "prompt_hash": prompt_hash_value,
        "dataset_name": dataset_name,
        "dataset_version": dataset_version,
        "dataset_split": dataset_split,
        "dataset_source": dataset_source,
        "git_commit": git_commit(),
        "git_dirty": git_dirty(),
        "evaluation_contract_version": EVAL_CONTRACT_VERSION,
        "repetitions": repetitions,
    }
    if extra:
        metadata.update(extra)
    return metadata
