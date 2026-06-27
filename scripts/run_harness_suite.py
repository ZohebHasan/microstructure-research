#!/usr/bin/env python3
"""Run the full test-harness scenario suite as a STANDALONE process.

Unlike `/api/test_harness/run` (which executes inside the trading-server
process and therefore dies when a `restart_server` scenario step fires),
this driver runs as its own process — so the restart-recovery scenarios
(R2, S9) work: the trading-server restarts, this driver survives and
keeps polling.

Mints a fresh session cookie from SESSION_SECRET so it is self-contained.
Writes the full result to runtime/harness_suite_result.json and prints a
PASS/FAIL summary.

Run on the trading server with .trading-env sourced:
  set -a; source ~/.trading-env; set +a
  nohup venv/bin/python3 -u scripts/run_harness_suite.py &
"""
import datetime
import json
import os
import sys
from pathlib import Path

# Make `project003` importable regardless of how this script is launched
# (the repo root is this file's parent's parent).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

RESULT_PATH = _REPO_ROOT / "project003" / "runtime" / "harness_suite_result.json"


def _mint_cookie() -> str:
    secret = os.getenv("SESSION_SECRET", "")
    if not secret:
        print("FATAL: SESSION_SECRET not set", flush=True)
        sys.exit(2)
    from itsdangerous import URLSafeTimedSerializer
    s = URLSafeTimedSerializer(secret, salt="mh-login")
    return s.dumps({"u": "owner",
                    "iat": datetime.datetime.now(
                        datetime.timezone.utc).isoformat()})


def main():
    # Write a fresh cookie to the file the HarnessRunner reads at init.
    cookie = _mint_cookie()
    Path("/tmp/mh_session_cookie.txt").write_text(cookie)
    print(f"[{datetime.datetime.now().isoformat()}] cookie minted "
          f"({len(cookie)} bytes); starting suite", flush=True)

    from project003.test_harness import run_all_scenarios
    result = run_all_scenarios()

    try:
        RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
        RESULT_PATH.write_text(json.dumps(result, indent=2))
    except Exception as e:
        print(f"result write failed: {e}", flush=True)

    total = result.get("total", 0)
    passed = result.get("passed", 0)
    inconclusive = result.get("inconclusive", 0)
    skipped = result.get("skipped", 0)
    failed = result.get("failed",
                        total - passed - inconclusive - skipped)
    print(f"\n{'=' * 60}", flush=True)
    print(f"HARNESS SUITE: {passed} passed, {inconclusive} inconclusive, "
          f"{skipped} skipped, {failed} failed  (of {total})", flush=True)
    _mark = {"passed": "PASS", "inconclusive": "INCONCLUSIVE",
             "failed": "FAIL", "skipped": "SKIP"}
    for r in result.get("results", []):
        outcome = r.get("outcome",
                        "passed" if r.get("passed") else "failed")
        extra = (f"  ({r['skip_reason']})"
                 if outcome == "skipped" and r.get("skip_reason") else "")
        print(f"  [{_mark.get(outcome, outcome.upper())}] "
              f"{r['scenario']}{extra}", flush=True)
    print(f"{'=' * 60}", flush=True)
    # Exit non-zero only on a real FAIL — inconclusive/skipped are not
    # failures.
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
