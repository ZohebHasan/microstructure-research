# Documentation

Top-level docs for the trading system. Operational specifics use generic
placeholders (`<HOST>`, `<INSTANCE_ID>`, `${S3_BUCKET}`, `${SSH_KEY}`,
`<REPO_NAME>`, etc.) — substitute your own values.

## Index

| File | What's inside |
|------|---------------|
| [`architecture.md`](architecture.md) | End-to-end system architecture: data flow, repo layout, model ensemble, sizing, performance, limitations. |
| [`deployment.md`](deployment.md) | Infrastructure, AWS/SSH access, systemd + Docker setup, IBKR gateway, S3 sync, deployment workflow. |
| [`runbook.md`](runbook.md) | On-call reference: common failures and recovery procedures, restart/backup/restore one-liners. |
| [`data.md`](data.md) | S3 dataset catalog: layout, schemas, access commands, Glacier restore for raw L2. |
| [`testing.md`](testing.md) | End-to-end test plan: subsystems, phases, fixtures, acceptance criteria, bug triage. |
| [`research-notes/`](research-notes/) | Strategy research log: model verdicts, validation runs, archived hypotheses. |

## Conventions

- Times are in US Eastern (ET) unless noted.
- Code paths are relative to the repo root.
- Placeholders in code blocks (`<HOST>`, `${VAR}`, etc.) are substitution
  targets, not literal values.
