"""Cross-cutting services used by multiple subsystems.

These are not models, not routes, not broker code — they're the
single source of truth for invariants that span the system. Putting
them in their own package keeps the dependency graph one-way: routes
and models depend on services, never the other way around.

Modules:
  - reconcile: cross-state reconciliation (IBKR ↔ allocator ↔ registry)
"""
