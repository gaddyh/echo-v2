"""echo-v2 shim for the shared edit-lifecycle suite (real stack).

The CANONICAL executor lives in upcloud-waha-lab
``compat/echo_side/test_waha_edit_lifecycle.py`` (one implementation —
no copy to drift): it runs the REAL lab agent (edit webhooks armed)
against THIS repository's real ingestion pipeline over a migrated
testcontainer PostgreSQL, asserting final message content, revision,
analysis scheduling, deduplication, diagnostics and absence of message
loss for every scenario in the shared corpus
(``compat/edit_lifecycle.py``, mirrored in the contract's
``edit_lifecycle`` section).

This shim imports the canonical module from the lab checkout
(``WAHA_COMPAT_DIR`` or the sibling ``../upcloud-waha-lab``) and
re-exports its tests; the ``session_factory``/``clean_db`` fixtures
come from THIS directory's conftest. The lab checkout is not a
runtime dependency of Echo production code — only of this gate: a
missing checkout skips loudly (or fails under ``COMPAT_STRICT=1``,
the compat-gate job in CI).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_LAB_ROOT = Path(
    os.environ.get("WAHA_COMPAT_DIR")
    or Path(__file__).resolve().parents[2] / "upcloud-waha-lab"
)


def _resolve_compat_dir() -> Path:
    """The lab repo's compat/ directory.

    WAHA_COMPAT_DIR is the LAB REPO ROOT — the established
    convention (the same variable tests/services/
    test_waha_compat_contract.py uses); the compat/ subdirectory
    form is accepted too.
    """
    if (_LAB_ROOT / "compat" / "edit_lifecycle.py").is_file():
        return _LAB_ROOT / "compat"
    if (_LAB_ROOT / "edit_lifecycle.py").is_file():
        return _LAB_ROOT
    return _LAB_ROOT / "compat"


_COMPAT_DIR = _resolve_compat_dir()
_CANONICAL = _COMPAT_DIR / "echo_side" / "test_waha_edit_lifecycle.py"

if not _CANONICAL.is_file():
    if os.environ.get("COMPAT_STRICT", "") == "1":
        if (_LAB_ROOT / "compat" / "test_compat.py").is_file():
            detail = (
                "the lab checkout does not carry compat/echo_side/"
                "test_waha_edit_lifecycle.py yet (the upcloud-waha-lab"
                " edit-lifecycle validation PR must merge first)"
            )
        else:
            detail = (
                "the upcloud-waha-lab checkout is missing (set"
                " WAHA_COMPAT_DIR or place the checkout at"
                " ../upcloud-waha-lab)"
            )
        raise SystemExit(
            f"COMPAT_STRICT=1 but {detail} - the edit-lifecycle gate"
            " never passes silently"
        )
    import pytest

    pytest.skip(
        "upcloud-waha-lab checkout not found — the edit-lifecycle"
        " suite is skipped (set WAHA_COMPAT_DIR; CI checks out both"
        " repositories)",
        allow_module_level=True,
    )

sys.path.insert(0, str(_COMPAT_DIR / "echo_side"))

from test_waha_edit_lifecycle import *
from test_waha_edit_lifecycle import (  # noqa: F401
    _COMPAT_DIR,
    CHANNEL_MATRIX,
)
