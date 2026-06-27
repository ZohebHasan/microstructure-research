"""m013 — Transformer on raw event tape.

Obj-1 primary candidate. Predicts forward mid-price direction (30 s / 5 min)
from a window of ~200 recent order-book events. Trained on Databento mbp-10
events RE-SHAPED through an IBKR-parity adapter so the live IBKR L2 stream
can produce the same event format at inference time.

See `audit/m011/OBJ1_PLAN.md` for the full plan and `DESIGN.md` here for
the IBKR-parity rationale and architecture details.
"""
