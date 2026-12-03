"""Guard evaluation infrastructure shared by pytest runners and scripts."""

from echo_v2.evals.canonical import (
    CANONICAL_SCHEMA_VERSION,
    CanonicalCase,
    CanonicalCheckpoint,
    CanonicalGoldDataset,
    ExposureExpectation,
    SecurityExpectation,
    case_content_hash,
    checkpoint_prefix,
    dump_canonical_gold,
    load_canonical_gold,
    validate_canonical_dataset,
)

__all__ = [
    "CANONICAL_SCHEMA_VERSION",
    "CanonicalCase",
    "CanonicalCheckpoint",
    "CanonicalGoldDataset",
    "ExposureExpectation",
    "SecurityExpectation",
    "case_content_hash",
    "checkpoint_prefix",
    "dump_canonical_gold",
    "load_canonical_gold",
    "validate_canonical_dataset",
]
