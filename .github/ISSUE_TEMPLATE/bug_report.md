---
name: Bug report
about: Report a defect in microstructure-research so it can be reproduced and fixed
title: "[BUG] "
labels: bug
assignees: ''
---

## Describe the bug

A clear and concise description of what the bug is. Note that this is a **research / engineering reference** repo; every shipped trading model has been retired with no demonstrated edge. Bug reports about engine plumbing, reproducibility, docs, or test infrastructure are in-scope. Bug reports of the form "the model lost money" are not — that is the documented honest verdict.

## Reproduction steps

Minimal steps to reproduce. Prefer a runnable snippet or a failing test.

1. ...
2. ...
3. ...

## Expected behavior

What you expected to happen.

## Actual behavior

What actually happened (error message, wrong value, crash, etc.).

## Environment

- OS:                     (e.g. macOS 14.5, Ubuntu 22.04, Windows 11)
- Python version:         (output of `python --version`)
- Project commit:         (output of `git rev-parse HEAD`)
- Install method:         (e.g. `pip install -e ".[dev]"`)
- Vendor stack involved:  (IBKR / Polygon / Databento / EODHD / S3 / none — leave "none" if the bug is pure-Python and doesn't touch vendors)

## Logs

Paste the relevant log output inside a fenced code block. Scrub anything personal: account numbers, API keys, IPs, instance IDs, email addresses.

```
<logs here>
```

## Additional context

Anything else that would help diagnose (screenshots, related issues, recent changes you made locally, etc.).
