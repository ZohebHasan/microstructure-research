<!--
Thanks for contributing to microstructure-research.

This repo is a research / engineering reference and cautionary tale, not a
profitable strategy. PRs that improve correctness, reproducibility, leakage
guards, docs, or developer experience are very welcome. PRs that re-introduce
leaked weights, vendor data, or unverifiable "alpha" claims will be closed.
-->

## Summary

What does this PR do and why? One or two sentences.

## Linked issues

Closes #
Related to #

## Type of change

- [ ] Bug fix (non-breaking change that fixes an issue)
- [ ] New feature (non-breaking change that adds functionality)
- [ ] Documentation update
- [ ] Refactor / internal cleanup (no behavior change)
- [ ] Breaking change (fix or feature that changes existing behavior)

## Test plan

How did you verify this works? Be specific.

- [ ] Added or updated unit tests
- [ ] Ran `pytest --no-header -q` locally and it passed
- [ ] Ran `ruff check .` locally and it passed
- [ ] Manually exercised the affected code path (describe how below)

```
<commands run, outputs observed>
```

## Checklist

- [ ] Tests pass locally (`pytest --no-header -q`)
- [ ] Lint is clean (`ruff check .`)
- [ ] Docs updated (README / module docstrings / `docs/` as appropriate)
- [ ] CHANGELOG entry added under the `Unreleased` section
- [ ] No vendor data, API keys, account numbers, IPs, or other secrets are committed
- [ ] No leaked model weights or vendor-derived artifacts are committed
- [ ] If this touches a retired example under `examples/retired/`, the honest verdict in its README is preserved
