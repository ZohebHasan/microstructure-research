# Contributing to microstructure-research

Thanks for your interest in contributing. This project is published as an
engineering reference and research cautionary tale — every trading model
included was retired with no demonstrated edge. Contributions are still
welcome: bug fixes, engine improvements, documentation, test coverage,
and additional honesty checks all move the project forward.

Please read this guide before opening a PR.

## Ground rules

- Do not contribute weights, datasets, or any vendor-derived data. The repo
  must remain free of any IBKR / Polygon / Databento / EODHD payloads.
- Do not claim a strategy is "profitable" without an OOS walk-forward,
  realistic spread/slippage, and a leakage audit. See
  `examples/retired/model007/leakage_guard.py` for the bar we hold.
- Keep the engine (`project003/`) vendor-agnostic at the boundary. Vendor
  coupling lives in `broker/`, `data/`, and adapters — not in the core
  state machine.

## How to contribute

1. Open an issue first for anything larger than a bug fix or doc tweak.
   This avoids duplicate work and lets us agree on scope.
2. Fork the repo and create a feature branch (see naming below).
3. Make focused, reviewable commits.
4. Run the test suite and linters locally.
5. Open a PR against `main` with a clear description and a test plan.

## Dev setup

Prereqs:

- Python 3.11+
- `pip` and a virtualenv tool (`venv`, `uv`, `poetry` — your choice)
- Optional: IB Gateway or TWS for live integration tests (paper account)

Setup:

```bash
git clone https://github.com/<YOUR_ORG>/microstructure-research.git
cd microstructure-research
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # ruff, black, pytest, mypy
```

Run the engine in test mode (no broker required for unit tests):

```bash
pytest -q
```

To run the FastAPI app locally against a paper broker:

```bash
export IBKR_HOST=127.0.0.1
export IBKR_PORT=7497          # paper TWS
export TRADING_MODE=paper
uvicorn project003.app:app --reload
```

## Branch and PR conventions

Branch naming:

- `feat/<short-slug>` — new feature
- `fix/<short-slug>` — bug fix
- `docs/<short-slug>` — docs only
- `refactor/<short-slug>` — no behavior change
- `test/<short-slug>` — tests only
- `chore/<short-slug>` — tooling, deps, CI

PR checklist (paste into the PR description):

- [ ] Tests added or updated
- [ ] `pytest` passes locally
- [ ] `ruff check .` and `black --check .` pass
- [ ] No vendor data, weights, or credentials added
- [ ] If touching the engine: paper-mode smoke test performed
- [ ] Docs updated if behavior changed

Keep PRs small. If a change touches more than ~400 lines of non-generated
code, consider splitting it.

## Testing expectations

- All PRs must keep `pytest` green. CI will block merges otherwise.
- New engine code requires unit tests. Prefer fakes over mocks where it
  exercises the state machine.
- Changes to broker integration require a paper-mode smoke test —
  describe the steps in the PR.
- Research/example changes (`examples/retired/`) must include a leakage
  guard run and a shuffle-label sanity check if you touch features or
  labels.

Run the full suite:

```bash
pytest -q
pytest -q --cov=project003 --cov-report=term-missing   # with coverage
```

## Code style

- Formatter: `black` (line length 100)
- Linter: `ruff` (config in `pyproject.toml`)
- Type hints: required on public functions in `project003/`; encouraged
  elsewhere. We run `mypy` in non-strict mode on the engine package.
- Imports: sorted by `ruff`'s isort rules.
- Logging: use `logging.getLogger(__name__)`. Never `print` in engine code.

Run locally before pushing:

```bash
ruff check . --fix
black .
mypy project003
```

## Commit message format

We follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<scope>): <short summary>

<optional body explaining the why>

<optional footer, e.g. BREAKING CHANGE: ..., Closes #123>
```

Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`,
`ci`, `chore`, `revert`.

Examples:

```
feat(allocator): add per-model capital caps with hot-reload
fix(oms): retry stuck cancels after circuit-breaker reset
docs(data): clarify EODHD ToS — no redistribution
test(lifecycle): cover EOD watchdog when broker stream drops
```

Squash-merge is preferred; the squashed commit message should still
follow the format above.

## Reporting bugs and security issues

- Functional bugs: open a GitHub issue with a minimal repro.
- Security or trading-safety bugs (anything that could send an
  unintended live order): see [SECURITY.md](SECURITY.md) and report
  privately.

## License and DCO

By contributing you agree your contributions are licensed under the
repository's LICENSE and that you have the right to submit them.

Questions? Open a discussion or email <PROJECT_EMAIL>.
