"""Regression test for the 2026-05-13 incident.

This is the test that would have failed in CI and blocked the deploy
that introduced the bug. Every `owner="..."` literal in any scheduler /
admin file MUST appear in `KNOWN_OWNERS`.

Background: model002 was added to production without being added to the
owner allow-list. Result: every model002 entry fill at IBKR raised
`ValueError: unknown owner 'model002'` inside `record_open`, which was
swallowed by a `try/except`. The position became an orphan with no way
to exit through our cascade logic. Realized loss: $514.

The check is intentionally textual (regex over source) rather than
import-based — adding a new model that registers with the allocator
should NOT be able to ship without updating `KNOWN_OWNERS`, even if its
scheduler is currently disabled.
"""
import re
from pathlib import Path

import pytest

from project003.positions.owners import KNOWN_OWNERS, validate_owner

PROJECT_ROOT = Path(__file__).resolve().parent.parent

OWNER_LITERAL_PATTERNS = [
    # owner="..." or owner='...'
    re.compile(r'''owner\s*=\s*['"]([a-z0-9_]+)['"]'''),
]

# Files that may pass `owner=` to allocator/registry/broker.
SCHEDULER_AND_ADMIN_FILES = [
    "project003/models/model001/scheduler.py",
    "project003/models/model002/scheduler.py",
    "project003/app.py",
    "project003/allocator/coordinator.py",
    "project003/broker/services.py",
    "project003/oms/manager.py",
]


def _scan_owners():
    """Return the set of all owner-string literals used in code."""
    found = set()
    for rel in SCHEDULER_AND_ADMIN_FILES:
        p = PROJECT_ROOT / rel
        if not p.exists():
            continue
        text = p.read_text()
        for pat in OWNER_LITERAL_PATTERNS:
            found.update(pat.findall(text))
    # Filter out non-owner identifiers — anything that's clearly a
    # placeholder/sentinel in source code rather than a real owner.
    found.discard("paper")  # not an owner, a broker tag
    found.discard("ibkr")   # broker name, not an owner
    return found


def test_every_referenced_owner_is_in_known_owners():
    """The 2026-05-13 regression: KNOWN_OWNERS must include every owner
    string used in production code."""
    referenced = _scan_owners()
    missing = referenced - KNOWN_OWNERS
    assert not missing, (
        f"Owner literal(s) referenced in code but not in KNOWN_OWNERS: "
        f"{sorted(missing)}. Add to project003/positions/owners.py. "
        f"This is exactly the 2026-05-13 incident: model002 was used in "
        f"code but missing from KNOWN_OWNERS → orphan positions on every "
        f"entry. KNOWN_OWNERS = {sorted(KNOWN_OWNERS)}"
    )


@pytest.mark.parametrize("owner", sorted(KNOWN_OWNERS))
def test_validate_owner_accepts_each_known_owner(owner):
    """Every owner in the allow-list must round-trip through validate_owner."""
    assert validate_owner(owner) == owner


def test_validate_owner_rejects_unknown():
    """Sanity: bogus owners are rejected."""
    with pytest.raises(ValueError):
        validate_owner("nonexistent_model")
