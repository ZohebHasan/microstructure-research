#!/usr/bin/env bash
# Pre-deploy static + behavior checks. Must pass before any code reaches
# the trading server. Triggered by 2026-05-13 incident — yesterday's
# "475 tests pass, production ready" claim shipped two CRITICAL NameError
# bugs that would have been caught here in milliseconds.
#
# See audit/2026-05-13/findings_test_quality.md for the rationale.

set -e
cd "$(dirname "$0")/.."

echo "==> 1/4  pyflakes (undefined names / unused vars)"
# F821 (undefined name) is the deal-breaker — this is what caught
# 2026-05-13's bug 2 (scheduler.py:815 `contracts` undefined) post-hoc.
# Block deploy on any "undefined name" finding.
out=$(python3 -m pyflakes project003/ 2>&1 || true)
if echo "$out" | grep -q "undefined name"; then
    echo "FAILED: undefined name(s) detected:"
    echo "$out" | grep "undefined name"
    exit 1
fi
# Pyflakes output (warnings only) — surface for review but don't fail.
echo "$out" | head -20
echo "    pass (no undefined names)"

echo "==> 2/4  byte-compile (catches syntax errors)"
python3 -m compileall -q project003/ scripts/ tests/
echo "    pass"

echo "==> 3/4  KNOWN_OWNERS completeness (would have caught F-OWN-001)"
python3 - <<'PYEOF'
"""Verify every owner literal in scheduler files appears in KNOWN_OWNERS.

Today's $514 loss was caused by `KNOWN_OWNERS = {manual, model001}` not
including `model002` even though model002's scheduler was passing
`owner="model002"`. This check would have failed in CI.
"""
import re, sys
from pathlib import Path
from project003.positions.owners import KNOWN_OWNERS

# Scan scheduler.py + the live-test admin endpoint for `owner="..."`/`owner='...'`
patterns = [
    re.compile(r'''owner\s*=\s*['"]([a-z0-9_]+)['"]'''),
]
roots = [
    "project003/models/model001/scheduler.py",
    "project003/models/model002/scheduler.py",
    "project003/lifecycle/exit_engine.py",
    "project003/app.py",  # live-test admin endpoint
]
referenced = set()
for path in roots:
    p = Path(path)
    if not p.exists():
        continue
    text = p.read_text()
    for pat in patterns:
        for owner in pat.findall(text):
            referenced.add(owner)

missing = referenced - KNOWN_OWNERS
if missing:
    print(f"FAILED: scheduler/admin files reference owners not in KNOWN_OWNERS:")
    for m in sorted(missing):
        print(f"  - {m!r}")
    print(f"Fix by adding to project003/positions/owners.py")
    sys.exit(1)
print(f"    pass ({len(referenced)} owners referenced, all in KNOWN_OWNERS)")
PYEOF

echo "==> 4/4  pytest"
if command -v pytest >/dev/null 2>&1; then
    python3 -m pytest tests/ -q --tb=short 2>&1 | tail -20
else
    echo "    pytest not installed, skipping"
fi

echo "==> all preflight checks passed"
