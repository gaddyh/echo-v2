"""External-entity registry contracts (Phase 2B) — unit tests.

Covers the state/staging validation surface directly (no Postgres):
scope fingerprinting, label/counter shape validation, append-only
staging invariants, runtime-version pinning and the participant-
mapping refusal — every refusal sanitized (no names, fingerprints
or secrets in messages).
"""

from __future__ import annotations

import pytest
from guardmyteen_ai.identity_pseudonymizer import ChatIdentityRegistry

from echo_v2.services.guard_external_entity_registry import (
    GuardExternalEntityState,
    GuardExternalEntityStateError,
    empty_external_entity_state,
    external_entity_scope_fingerprint,
    package_external_entity_state,
    staged_external_entity_state,
)

SECRET = b"0123456789abcdef0123456789abcdef"  # 32 bytes — never a real secret
RUNTIME_VERSION = "identity-pseudonymization-v3"
SCOPE = "unit-scope"


def _state(**overrides: object) -> GuardExternalEntityState:
    values: dict[str, object] = {
        "scope": SCOPE,
        "version": 0,
        "runtime_version": "",
        "alias_hashes": {},
        "next_entity_number": 1,
    }
    values.update(overrides)
    return GuardExternalEntityState(**values)  # type: ignore[arg-type]


def _aliases(*names: str) -> dict[str, str]:
    import hashlib
    import hmac
    import json

    from guardmyteen_ai.pseudonymization import _normalized

    return {
        hmac.new(
            SECRET,
            json.dumps(
                [SCOPE, "entity", _normalized(name)],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode(),
            hashlib.sha256,
        ).hexdigest(): f"E{index}"
        for index, name in enumerate(names, start=1)
    }


def _snapshot(
    state: GuardExternalEntityState, **overrides: object
) -> dict[str, object]:
    snapshot: dict[str, object] = dict(
        ChatIdentityRegistry(key=SECRET, scope=state.scope).snapshot()
    )
    snapshot.update(overrides)
    return snapshot


# ---------------------------------------------------------------------------
# Scope fingerprinting
# ---------------------------------------------------------------------------


def test_scope_fingerprint_is_domain_separated_and_secret_bound() -> None:
    first = external_entity_scope_fingerprint(SECRET, SCOPE)
    second = external_entity_scope_fingerprint(SECRET, "other-scope")
    other_secret = external_entity_scope_fingerprint(b"9" * 32, SCOPE)
    assert first != second  # scope-bound
    assert first != other_secret  # secret-bound
    import re

    assert re.fullmatch(r"[0-9a-f]{64}", first)


def test_scope_fingerprint_rejects_invalid_inputs() -> None:
    with pytest.raises(GuardExternalEntityStateError, match="scope"):
        external_entity_scope_fingerprint(SECRET, "   ")
    with pytest.raises(GuardExternalEntityStateError, match="scope"):
        external_entity_scope_fingerprint(SECRET, 42)  # type: ignore[arg-type]
    with pytest.raises(GuardExternalEntityStateError, match="secret"):
        external_entity_scope_fingerprint(b"short", SCOPE)
    with pytest.raises(GuardExternalEntityStateError, match="secret"):
        external_entity_scope_fingerprint("not-bytes", SCOPE)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# State validation
# ---------------------------------------------------------------------------


def test_package_state_rejects_invalid_states() -> None:
    with pytest.raises(GuardExternalEntityStateError, match="invalid"):
        package_external_entity_state(SECRET, "not-a-state")  # type: ignore[arg-type]
    with pytest.raises(GuardExternalEntityStateError, match="scope"):
        package_external_entity_state(SECRET, _state(scope="  "))
    with pytest.raises(GuardExternalEntityStateError, match="version"):
        package_external_entity_state(SECRET, _state(version=-1))
    with pytest.raises(GuardExternalEntityStateError, match="runtime version"):
        package_external_entity_state(
            SECRET, _state(runtime_version="identity-pseudonymization-v2")
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"alias_hashes": "not-a-mapping"},
        {"alias_hashes": {"zz": "E1"}},
        {"alias_hashes": {"ab" * 32: "not-a-label"}},
        {"alias_hashes": {"ab" * 32: "e1"}},
        {"next_entity_number": 0},
        {"next_entity_number": "2"},
        {"alias_hashes": {"ab" * 32: "E5"}, "next_entity_number": 5},
    ],
)
def test_label_and_counter_shapes_are_validated(overrides: dict[str, object]) -> None:
    base = {"alias_hashes": {"ab" * 32: "E1"}, "next_entity_number": 2}
    base.update(overrides)
    with pytest.raises(GuardExternalEntityStateError):
        package_external_entity_state(SECRET, _state(**base))


def test_empty_state_packages_without_runtime_provenance() -> None:
    snapshot = package_external_entity_state(SECRET, empty_external_entity_state(SCOPE))
    assert snapshot["participants"] == {}
    assert snapshot["entities"] == {}
    assert snapshot["next_e"] == 1


# ---------------------------------------------------------------------------
# Staging invariants (append-only, monotone counter)
# ---------------------------------------------------------------------------


def test_staging_rejects_participant_mappings_and_shapes() -> None:
    state = _state(
        version=1,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_aliases("דני"),
        next_entity_number=2,
    )
    with pytest.raises(GuardExternalEntityStateError, match="participant mapping"):
        staged_external_entity_state(state, _snapshot(state, participants={"zz": "P1"}))
    with pytest.raises(GuardExternalEntityStateError, match="runtime version"):
        staged_external_entity_state(state, _snapshot(state, version="other"))
    with pytest.raises(GuardExternalEntityStateError, match="invalid"):
        staged_external_entity_state(state, "not-a-snapshot")  # type: ignore[arg-type]
    with pytest.raises(GuardExternalEntityStateError, match="invalid"):
        staged_external_entity_state(
            state, _snapshot(state, entities={"ab" * 32: "E9"}, next_e=0)
        )


def test_staging_is_strictly_append_only() -> None:
    loaded = _aliases("דני", "רונית")
    state = _state(
        version=3,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=loaded,
        next_entity_number=3,
    )
    # Omitting an existing mapping is refused.
    shrunken = _snapshot(state, entities=_aliases("דני"), next_e=3)
    with pytest.raises(GuardExternalEntityStateError, match="append-only"):
        staged_external_entity_state(state, shrunken)
    # Reassigning an existing alias is refused.
    reassigned = dict(loaded)
    reassigned[next(iter(loaded))] = "E3"
    with pytest.raises(GuardExternalEntityStateError, match="append-only"):
        staged_external_entity_state(
            state, _snapshot(state, entities=reassigned, next_e=4)
        )
    # Lowering the counter (identifier recycling) is refused: the
    # durable counter sits above the staged labels (a gap from a
    # previously staged-and-rolled-back allocation) and a staged
    # counter below it would recycle identifiers.
    gapped = _state(
        version=4,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_aliases("דני"),
        next_entity_number=5,
    )
    with pytest.raises(GuardExternalEntityStateError, match="recycled"):
        staged_external_entity_state(
            gapped, _snapshot(gapped, entities=_aliases("דני"), next_e=2)
        )


def test_valid_staging_extends_the_state() -> None:
    existing = _aliases("דני")
    state = _state(
        version=2,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=existing,
        next_entity_number=2,
    )
    extended = {**existing, **_aliases("טל")}
    staging = staged_external_entity_state(
        state, _snapshot(state, entities=extended, next_e=3)
    )
    assert staging.base_version == 2
    assert staging.alias_hashes == extended
    assert staging.next_entity_number == 3
    assert staging.runtime_version == RUNTIME_VERSION


def test_error_messages_never_embed_names_or_fingerprints() -> None:
    loaded = _aliases("דני")
    state = _state(
        version=1,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=loaded,
        next_entity_number=2,
    )
    shrunken = _snapshot(state, entities={}, next_e=2)
    with pytest.raises(GuardExternalEntityStateError) as excinfo:
        staged_external_entity_state(state, shrunken)
    message = str(excinfo.value)
    assert "דני" not in message
    assert next(iter(loaded)) not in message


def test_mappings_require_verified_key_provenance() -> None:
    """A state carrying mappings without a verified key fingerprint is
    refused at package construction — durable fingerprints must be
    attributable to the key that computed them."""
    state = _state(
        version=1,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=_aliases("דני"),
        next_entity_number=2,
    )
    assert state.key_fingerprint == ""
    with pytest.raises(GuardExternalEntityStateError, match="key fingerprint"):
        package_external_entity_state(SECRET, state)
    # An invalid fingerprint shape is refused too.
    with pytest.raises(GuardExternalEntityStateError, match="key fingerprint"):
        package_external_entity_state(
            SECRET,
            _state(
                version=1,
                runtime_version=RUNTIME_VERSION,
                alias_hashes=_aliases("דני"),
                next_entity_number=2,
                key_fingerprint="not-hex",
            ),
        )


def test_staging_inherits_the_state_key_binding() -> None:
    loaded = _aliases("דני")
    state = _state(
        version=1,
        runtime_version=RUNTIME_VERSION,
        alias_hashes=loaded,
        next_entity_number=2,
        key_fingerprint="ab" * 32,
    )
    staging = staged_external_entity_state(
        state, _snapshot(state, entities=loaded, next_e=2)
    )
    assert staging.key_fingerprint == "ab" * 32
