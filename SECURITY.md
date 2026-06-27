# Security Policy

We take security seriously. Because this project integrates with brokers and
can — in a misconfigured state — send real orders to real markets, we treat
**trading-safety bugs as security bugs**. Please report them privately.

## Reporting a vulnerability

Two equivalent channels:

1. **Email**: send a report to <SECURITY_EMAIL>. PGP key available on
   request.
2. **GitHub private security advisory**: open a draft advisory at
   `Security > Advisories > Report a vulnerability` on the repository. This
   is the preferred channel — it keeps the discussion private until a fix
   is ready.

Please **do not** open a public GitHub issue for security or trading-safety
bugs.

### What to include

- A clear description of the issue and its impact.
- Steps to reproduce, including config, mode (paper / cash), and any
  vendor adapters involved.
- The commit hash or release tag where you observed the issue.
- Your assessment of severity and any suggested mitigation.

### What to expect

- We acknowledge new reports within **3 business days**.
- We aim to provide an initial assessment within **7 business days**.
- Fix timelines depend on severity; critical trading-safety bugs are
  prioritized over everything else.
- We will credit reporters in the release notes unless you ask otherwise.

## Trading bugs are security bugs

If you find a bug that could cause an **unintended live order** — for
example, mode-toggle that doesn't actually switch the broker connection,
an allocator that ignores capital caps, a position-registry race that
re-opens a closed trade, an order-id collision that orphans a position,
a watchdog that fails silently, or a UI control that submits without
confirmation — please report it privately via one of the channels above.

We will not treat these as ordinary issues, and we ask you not to disclose
them publicly until a fix has shipped and operators have had time to
upgrade.

## In scope

Code that runs as part of the live engine or its deployment surface:

- `project003/` — the engine package (app, broker, allocator, oms,
  positions, lifecycle, services, routes, ui, data adapters)
- `deploy/` — server deploy scripts, systemd units, start/stop wrappers
- `scripts/` — operator scripts that touch broker, database, or capital
  state

Examples of in-scope vulnerabilities:

- Authentication or authorization bypass on the FastAPI app
- Mode-toggle (paper / cash) not enforced at the broker boundary
- Capital allocator drift, race conditions, or cap bypass
- Order-management bugs that can duplicate, orphan, or mis-route orders
- Position registry corruption that survives restart
- Credential exposure in logs, error pages, or stack traces
- Dependency vulnerabilities reachable from the engine
- CSRF, XSS, or injection in the operator UI

## Out of scope

Research, example, and archived code is **not** in scope for security
reports. It is published for transparency and as a cautionary reference,
not for production use.

- `examples/retired/` — all archived models (model002, model007, m013,
  etc.) and their training, backtest, and replay tooling
- `archive/` — historical experiments
- `audit/backtests/` — research artifacts and READMEs
- Any code or document that is explicitly marked RETIRED, ARCHIVED, or
  DEPRECATED

We are happy to receive functional bug reports for these via normal issues,
but they are not eligible for the security-advisory process.

## Safe-harbor

We will not pursue legal action against researchers who:

- Make a good-faith effort to comply with this policy
- Avoid privacy violations, service disruption, and data destruction
- Do not exploit a finding beyond what is necessary to demonstrate the
  vulnerability
- Give us a reasonable window to remediate before public disclosure

## Hardening notes for operators

If you are running this engine against a real broker account, please:

- Keep `TRADING_MODE=paper` until you have done your own end-to-end audit.
- Run with least-privileged credentials at every vendor boundary.
- Keep the FastAPI operator UI off the public internet — use SSH tunneling
  or a VPN.
- Rotate API keys regularly and never commit them.
- Subscribe to release notes so you receive security patches promptly.

Thank you for helping keep the project — and its operators — safe.
