"""Modular API route group.

As `app.py` is too large to maintain (8k+ lines), endpoints are being
incrementally carved out into focused routers in this package. Each
router lives in its own file, owns its state where appropriate, and
is mounted into the FastAPI app via `app.include_router(...)`.

Current modules:
  - model002: model002's async force-exit job + status poll

In progress (will land in subsequent passes):
  - model001
  - system, positions, admin, manual, pages
"""
