"""m013 v2 — heavy encoder transformer with multi-task heads.

~30M params: d_model 512, 12 layers, 8 heads, FF 2048. Designed to fit
comfortably in RTX 3060 12GB VRAM with bf16 mixed precision + batch 16
+ seq_len 1000.

Input shape: (B, 1000, 16) — 16-column IBKR-recoverable event features.
Outputs: 5 binary logit heads + (optional) tristate trade-aggressor head.

Architecture choices vs v1 (398K params):
- 75× more parameters → far more capacity to learn sequence patterns
- Time-aware positional encoding (cumulative log_dt, not integer position)
- Pre-norm (training stability at bf16)
- GELU activation
- CLS-token pooling
- Multi-task heads for joint regularization
- Dropout 0.15 + feature-noise injection during training
"""
from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F

# ─── Config defaults ────────────────────────────────────────────────
DEFAULT_D_MODEL = 512
DEFAULT_N_HEADS = 8
DEFAULT_N_LAYERS = 12
DEFAULT_FF_DIM = 2048
DEFAULT_DROPOUT = 0.15
DEFAULT_SEQ_LEN = 500  # nn.TransformerEncoder is shape-flexible; this is the design target

# Categorical vocabs (must match ibkr_adapter.py constants)
OP_VOCAB = 4       # 0=insert, 1=update, 2=delete, 3=trade
SIDE_VOCAB = 3     # 0=ask, 1=bid, 2=n/a
DEPTH_VOCAB = 21   # 0..19 + slot 20 for trade-sentinel
AGGR_VOCAB = 3     # 0=buy, 1=sell, 2=n/a
NUM_CONT = 12      # 12 continuous features in v2

# Heads
PRED_HORIZONS = ['5s', '30s', '2min', '10min']
EXTRA_HEADS = ['trade_aggr_30s']  # binary: predominantly-buy or predominantly-sell


class EventEmbedding(nn.Module):
    """Embed categorical + continuous features into d_model."""

    def __init__(self, d_model: int, cat_embed_dim: int = 32):
        super().__init__()
        self.op = nn.Embedding(OP_VOCAB, cat_embed_dim)
        self.side = nn.Embedding(SIDE_VOCAB, cat_embed_dim)
        self.depth = nn.Embedding(DEPTH_VOCAB, cat_embed_dim)
        self.aggr = nn.Embedding(AGGR_VOCAB, cat_embed_dim)
        cat_total = 4 * cat_embed_dim  # 128 dims
        cont_total = d_model - cat_total
        assert cont_total > 0, f"d_model={d_model} too small for cat embed ({cat_total})"
        self.cont_proj = nn.Sequential(
            nn.Linear(NUM_CONT, cont_total),
            nn.GELU(),
            nn.LayerNorm(cont_total),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (B, T, 16). Order matches ibkr_adapter v2 schema.
        op_id = x[..., 0].long().clamp(0, OP_VOCAB - 1)
        side_id = x[..., 1].long().clamp(0, SIDE_VOCAB - 1)
        depth = x[..., 2].long().clamp(0, DEPTH_VOCAB - 1)
        aggr = x[..., 3].long().clamp(0, AGGR_VOCAB - 1)
        cont = x[..., 4:]
        cat = torch.cat([
            self.op(op_id),
            self.side(side_id),
            self.depth(depth),
            self.aggr(aggr),
        ], dim=-1)
        cont_proj = self.cont_proj(cont)
        return torch.cat([cat, cont_proj], dim=-1)


class TimeAwarePositionalEncoding(nn.Module):
    """Add sinusoidal encoding using cumulative log_dt as the position
    (column 6 of v2 event)."""

    def __init__(self, d_model: int):
        super().__init__()
        self.d_model = d_model
        denom = torch.exp(
            torch.arange(0, d_model, 2, dtype=torch.float32)
            * -(math.log(10000.0) / d_model)
        )
        self.register_buffer("denom", denom)

    def forward(self, x: torch.Tensor, log_dt_z: torch.Tensor) -> torch.Tensor:
        cum_t = torch.cumsum(log_dt_z, dim=-1).unsqueeze(-1)  # (B, T, 1)
        angles = cum_t * self.denom  # (B, T, d_model/2)
        pe = torch.zeros_like(x)
        pe[..., 0::2] = torch.sin(angles)
        pe[..., 1::2] = torch.cos(angles)
        return x + pe


class M013Transformer(nn.Module):
    """Heavy encoder transformer with multi-task heads."""

    def __init__(
        self,
        d_model: int = DEFAULT_D_MODEL,
        n_heads: int = DEFAULT_N_HEADS,
        n_layers: int = DEFAULT_N_LAYERS,
        ff_dim: int = DEFAULT_FF_DIM,
        dropout: float = DEFAULT_DROPOUT,
    ):
        super().__init__()
        self.d_model = d_model
        self.embed = EventEmbedding(d_model)
        self.pos_enc = TimeAwarePositionalEncoding(d_model)
        self.cls_token = nn.Parameter(torch.zeros(1, 1, d_model))
        nn.init.normal_(self.cls_token, std=0.02)

        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=ff_dim,
            dropout=dropout,
            batch_first=True,
            norm_first=True,
            activation='gelu',
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=n_layers)
        self.final_norm = nn.LayerNorm(d_model)

        # Multi-task heads — all binary for joint BCE loss
        self.head_5s = nn.Linear(d_model, 1)
        self.head_30s = nn.Linear(d_model, 1)
        self.head_2min = nn.Linear(d_model, 1)
        self.head_10min = nn.Linear(d_model, 1)
        self.head_trade_aggr_30s = nn.Linear(d_model, 1)

    def forward(self, x: torch.Tensor) -> dict[str, torch.Tensor]:
        B = x.size(0)
        log_dt_z = x[..., 6]
        tok = self.embed(x)
        tok = self.pos_enc(tok, log_dt_z)
        cls = self.cls_token.expand(B, 1, self.d_model)
        h = torch.cat([cls, tok], dim=1)
        h = self.encoder(h)
        h = self.final_norm(h)
        cls_h = h[:, 0]
        return {
            '5s': self.head_5s(cls_h).squeeze(-1),
            '30s': self.head_30s(cls_h).squeeze(-1),
            '2min': self.head_2min(cls_h).squeeze(-1),
            '10min': self.head_10min(cls_h).squeeze(-1),
            'trade_aggr_30s': self.head_trade_aggr_30s(cls_h).squeeze(-1),
        }


def count_parameters(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters() if p.requires_grad)


def make_default_model() -> M013Transformer:
    return M013Transformer()


if __name__ == '__main__':
    m = make_default_model()
    n = count_parameters(m)
    print(f"m013 v2 transformer params: {n:,} (~{n/1_000_000:.2f} M)")
    dummy = torch.randn(4, DEFAULT_SEQ_LEN, 16)
    dummy[..., 0] = torch.randint(0, OP_VOCAB, dummy[..., 0].shape).float()
    dummy[..., 1] = torch.randint(0, SIDE_VOCAB, dummy[..., 1].shape).float()
    dummy[..., 2] = torch.randint(0, DEPTH_VOCAB, dummy[..., 2].shape).float()
    dummy[..., 3] = torch.randint(0, AGGR_VOCAB, dummy[..., 3].shape).float()
    out = m(dummy)
    for k, v in out.items():
        print(f"  head {k}: shape {v.shape}")
