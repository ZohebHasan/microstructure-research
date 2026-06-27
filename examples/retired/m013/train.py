"""m013 v2 training — bf16, multi-task heads, warmup+cosine schedule.

Usage (per fold):
  python train.py --fold 1 --data-dir ~/data/preprocessed/m013_v2 \\
                  --out-dir ~/data/models/series_01/m013_v2 \\
                  --epochs 20 --batch 16 --lr 1e-4

Multi-task loss = mean over heads of BCE with label smoothing.

Outputs:
  ~/data/models/series_01/m013_v2/fold{N}/best.pt              (best by avg val AUC)
  ~/data/models/series_01/m013_v2/fold{N}/training.log         (per-epoch jsonl)
  ~/data/models/series_01/m013_v2/fold{N}/predictions.parquet  (OOS test preds)
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.amp import autocast, GradScaler
from torch.utils.data import DataLoader, TensorDataset

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from project003.models.series_01.m013.model import (  # noqa: E402
    make_default_model, count_parameters, PRED_HORIZONS, EXTRA_HEADS,
)

log = logging.getLogger('m013.train')

ALL_HEADS = PRED_HORIZONS + EXTRA_HEADS  # ['5s','30s','2min','10min','trade_aggr_30s']


def _load_fold_npz(path: Path):
    z = np.load(path)
    X = z['X']
    labels = {h: z[f'y_{h}'] for h in ALL_HEADS}
    ts = z['ts_ns']
    return X, labels, ts


def _to_dataloader(X: np.ndarray, labels: dict, batch: int, shuffle: bool, device):
    # Keep X as fp16 in CPU memory; conversion to fp32 / bf16 happens per-batch
    # after the .to(device) call. This avoids the 2× RAM blow-up from fp32 upcast.
    X_t = torch.from_numpy(X)  # fp16 or fp32 — preserved
    label_tensors = []
    masks = []
    for h in ALL_HEADS:
        arr = labels[h].astype(np.int8)
        valid = (arr != -1).astype(np.float32)
        clean = np.where(arr == -1, 0, arr).astype(np.float32)
        label_tensors.append(torch.from_numpy(clean))
        masks.append(torch.from_numpy(valid))
    return DataLoader(
        TensorDataset(X_t, *label_tensors, *masks),
        batch_size=batch,
        shuffle=shuffle,
        num_workers=0,  # in-memory; no fork → no dataset duplication
        pin_memory=(device.type == 'cuda'),
        drop_last=shuffle,
    )


def _auc_from_logits(logits: np.ndarray, labels: np.ndarray, mask: np.ndarray) -> float:
    """ROC-AUC respecting mask (mask=0 → exclude). Trapezoidal."""
    keep = mask > 0.5
    if keep.sum() < 10:
        return 0.5
    z = logits[keep]
    y = labels[keep]
    if len(np.unique(y)) < 2:
        return 0.5
    order = np.argsort(-z)
    y_sorted = y[order]
    p = (y_sorted == 1).cumsum()
    n = (y_sorted == 0).cumsum()
    tot_p = p[-1]; tot_n = n[-1]
    if tot_p == 0 or tot_n == 0:
        return 0.5
    tpr = p / tot_p
    fpr = n / tot_n
    return float(np.trapezoid(tpr, fpr))


def _multi_task_loss(out: dict[str, torch.Tensor], labels: list[torch.Tensor],
                     masks: list[torch.Tensor], label_smoothing: float = 0.05) -> torch.Tensor:
    """Sum of BCEWithLogits across heads, weighted by mask. Label-smoothed."""
    total = 0.0
    for i, h in enumerate(ALL_HEADS):
        z = out[h]
        y = labels[i]
        m = masks[i]
        # label smoothing: 0 → label_smoothing/2, 1 → 1 - label_smoothing/2
        y_smooth = y * (1.0 - label_smoothing) + 0.5 * label_smoothing
        loss = F.binary_cross_entropy_with_logits(z, y_smooth, reduction='none')
        # weight by mask, then mean over valid samples (avoid div by zero)
        denom = m.sum().clamp(min=1.0)
        total = total + (loss * m).sum() / denom
    return total


def evaluate(model, loader, device, label_smoothing=0.05):
    model.eval()
    head_logits = {h: [] for h in ALL_HEADS}
    head_labels = {h: [] for h in ALL_HEADS}
    head_masks = {h: [] for h in ALL_HEADS}
    total_loss = 0.0
    n = 0
    with torch.no_grad():
        for batch in loader:
            X = batch[0].to(device, non_blocking=True).float()  # fp16 → fp32 on GPU
            labels_t = [batch[1 + i].to(device, non_blocking=True) for i in range(len(ALL_HEADS))]
            masks_t = [batch[1 + len(ALL_HEADS) + i].to(device, non_blocking=True) for i in range(len(ALL_HEADS))]
            with autocast(device_type=device.type, dtype=torch.bfloat16, enabled=(device.type == 'cuda')):
                out = model(X)
                loss = _multi_task_loss(out, labels_t, masks_t, label_smoothing)
            total_loss += loss.item() * X.size(0)
            n += X.size(0)
            for i, h in enumerate(ALL_HEADS):
                head_logits[h].append(out[h].float().cpu().numpy())
                head_labels[h].append(labels_t[i].cpu().numpy())
                head_masks[h].append(masks_t[i].cpu().numpy())
    aucs = {}
    for h in ALL_HEADS:
        z = np.concatenate(head_logits[h])
        y = np.concatenate(head_labels[h])
        m = np.concatenate(head_masks[h])
        aucs[h] = _auc_from_logits(z, y, m)
    return {'loss': total_loss / max(n, 1), 'aucs': aucs, 'n': n}


def add_feature_noise(X: torch.Tensor, std: float = 0.05) -> torch.Tensor:
    """Add small noise to continuous features (columns 4-15) during training.
    Categoricals (0-3) are untouched."""
    if std <= 0:
        return X
    noise = torch.randn_like(X) * std
    noise[..., :4] = 0  # don't perturb categoricals
    return X + noise


def warmup_cosine_lr(step: int, total_steps: int, warmup_steps: int, base_lr: float, min_lr: float) -> float:
    if step < warmup_steps:
        return base_lr * step / max(warmup_steps, 1)
    progress = (step - warmup_steps) / max(total_steps - warmup_steps, 1)
    return min_lr + 0.5 * (base_lr - min_lr) * (1 + math.cos(math.pi * progress))


def train_fold(args):
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    log.info("device: %s", device)

    log.info("loading fold %d (train+val only; test deferred to save RAM)", args.fold)
    X_tr, lab_tr, _ = _load_fold_npz(args.data_dir / f'fold{args.fold}_train.npz')
    X_va, lab_va, _ = _load_fold_npz(args.data_dir / f'fold{args.fold}_val.npz')
    log.info("shapes — train %s val %s", X_tr.shape, X_va.shape)
    for h in ALL_HEADS:
        arr = lab_tr[h]
        valid = arr != -1
        up_pct = 100 * (arr[valid] == 1).mean() if valid.any() else float('nan')
        log.info("train balance — %s: up=%.1f%%  (valid=%d/%d)", h, up_pct, int(valid.sum()), len(arr))

    tr_loader = _to_dataloader(X_tr, lab_tr, args.batch, shuffle=True, device=device)
    va_loader = _to_dataloader(X_va, lab_va, args.batch, shuffle=False, device=device)

    model = make_default_model().to(device)
    if args.compile:
        try:
            model = torch.compile(model)
            log.info("torch.compile enabled")
        except Exception as e:
            log.warning("torch.compile failed: %s", e)
    log.info("model params: %d (~%.2f M)", count_parameters(model), count_parameters(model) / 1e6)

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4, fused=(device.type == 'cuda'))

    total_steps = len(tr_loader) * args.epochs
    warmup_steps = max(int(0.05 * total_steps), 200)
    log.info("total_steps=%d  warmup_steps=%d", total_steps, warmup_steps)

    out = args.out_dir / f'fold{args.fold}'
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / 'training.log'
    best_avg_auc = 0.0
    best_epoch = -1
    no_improve = 0

    step = 0
    for epoch in range(args.epochs):
        model.train()
        t0 = time.time()
        epoch_loss = 0.0
        n = 0
        for batch in tr_loader:
            X = batch[0].to(device, non_blocking=True).float()  # fp16 → fp32 on GPU
            X = add_feature_noise(X, std=args.feature_noise_std)
            labels_t = [batch[1 + i].to(device, non_blocking=True) for i in range(len(ALL_HEADS))]
            masks_t = [batch[1 + len(ALL_HEADS) + i].to(device, non_blocking=True) for i in range(len(ALL_HEADS))]
            # set lr
            lr = warmup_cosine_lr(step, total_steps, warmup_steps, args.lr, args.lr_min)
            for pg in optimizer.param_groups:
                pg['lr'] = lr
            with autocast(device_type=device.type, dtype=torch.bfloat16, enabled=(device.type == 'cuda')):
                outp = model(X)
                loss = _multi_task_loss(outp, labels_t, masks_t, args.label_smoothing)
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            epoch_loss += loss.item() * X.size(0)
            n += X.size(0)
            step += 1
        train_loss = epoch_loss / max(n, 1)
        va = evaluate(model, va_loader, device, args.label_smoothing)
        elapsed = time.time() - t0
        avg_va_auc = float(np.mean(list(va['aucs'].values())))
        auc_str = '  '.join(f'{h}={va["aucs"][h]:.4f}' for h in ALL_HEADS)
        log.info("epoch %d/%d  train_loss=%.4f  val_loss=%.4f  val_avg_auc=%.4f  %s  elapsed=%.1fs",
                 epoch + 1, args.epochs, train_loss, va['loss'], avg_va_auc, auc_str, elapsed)
        with open(log_path, 'a') as f:
            json.dump({
                'epoch': epoch + 1, 'train_loss': train_loss,
                'val_loss': va['loss'], 'val_aucs': va['aucs'],
                'val_avg_auc': avg_va_auc, 'elapsed_s': elapsed, 'lr': lr,
            }, f); f.write('\n')

        if avg_va_auc > best_avg_auc:
            best_avg_auc = avg_va_auc
            best_epoch = epoch + 1
            no_improve = 0
            torch.save({
                'epoch': epoch + 1, 'state_dict': model.state_dict(),
                'val_aucs': va['aucs'], 'avg_val_auc': avg_va_auc,
            }, out / 'best.pt')
            log.info("  saved best.pt (avg val AUC %.4f)", best_avg_auc)
        else:
            no_improve += 1
            if no_improve >= args.patience:
                log.info("early-stop: no improvement for %d epochs", args.patience)
                break

    # ─── Free train/val tensors, then load test ───────────────────
    log.info("freeing train+val tensors, loading test...")
    del X_tr, lab_tr, X_va, lab_va, tr_loader, va_loader
    import gc as _gc
    _gc.collect()
    if device.type == 'cuda':
        torch.cuda.empty_cache()
    X_te, lab_te, ts_te = _load_fold_npz(args.data_dir / f'fold{args.fold}_test.npz')
    log.info("test shape %s", X_te.shape)
    te_loader = _to_dataloader(X_te, lab_te, args.batch, shuffle=False, device=device)

    # ─── OOS test evaluation ─────────────────────────────────────
    log.info("loading best checkpoint (epoch %d) for OOS test", best_epoch)
    state = torch.load(out / 'best.pt', map_location=device, weights_only=True)
    # handle torch.compile prefixed state_dict
    sd = state['state_dict']
    if any(k.startswith('_orig_mod.') for k in sd):
        sd = {k.replace('_orig_mod.', ''): v for k, v in sd.items()}
    if hasattr(model, '_orig_mod'):
        model._orig_mod.load_state_dict(sd)
    else:
        model.load_state_dict(sd)
    te = evaluate(model, te_loader, device, args.label_smoothing)
    log.info("TEST  loss=%.4f  avg_auc=%.4f  %s  n=%d", te['loss'],
             float(np.mean(list(te['aucs'].values()))),
             '  '.join(f'{h}={te["aucs"][h]:.4f}' for h in ALL_HEADS), te['n'])
    with open(log_path, 'a') as f:
        json.dump({'phase': 'test', **te}, f); f.write('\n')

    # ─── OOS predictions parquet ─────────────────────────────────
    model.eval()
    all_logits = {h: [] for h in ALL_HEADS}
    with torch.no_grad():
        for batch in te_loader:
            X = batch[0].to(device, non_blocking=True).float()  # fp16 → fp32 on GPU
            with autocast(device_type=device.type, dtype=torch.bfloat16, enabled=(device.type == 'cuda')):
                outp = model(X)
            for h in ALL_HEADS:
                all_logits[h].append(outp[h].float().cpu().numpy())
    import pandas as pd
    n_out = sum(len(a) for a in all_logits[ALL_HEADS[0]])
    pred_df = pd.DataFrame({'ts_ns': ts_te[:n_out]})
    for h in ALL_HEADS:
        z = np.concatenate(all_logits[h])
        p = 1.0 / (1.0 + np.exp(-z))
        pred_df[f'logit_{h}'] = z
        pred_df[f'p_{h}'] = p
    # composite obj-1 score (per OBJ1_PLAN.md, generalized over more horizons)
    pred_df['score'] = (0.2 * pred_df['p_5s'] + 0.3 * pred_df['p_30s']
                       + 0.3 * pred_df['p_2min'] + 0.2 * pred_df['p_10min']) - 0.5
    pred_df.to_parquet(out / 'predictions.parquet', index=False)
    log.info("OOS predictions written: %s (%d rows)", out / 'predictions.parquet', len(pred_df))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fold', type=int, required=True)
    ap.add_argument('--data-dir', type=Path, required=True)
    ap.add_argument('--out-dir', type=Path, required=True)
    ap.add_argument('--epochs', type=int, default=10)
    ap.add_argument('--batch', type=int, default=32)
    ap.add_argument('--lr', type=float, default=1e-4)
    ap.add_argument('--lr-min', type=float, default=1e-6)
    ap.add_argument('--patience', type=int, default=3)
    ap.add_argument('--label-smoothing', type=float, default=0.05)
    ap.add_argument('--feature-noise-std', type=float, default=0.02)
    ap.add_argument('--compile', action='store_true', help='torch.compile (PyTorch 2+)')
    ap.add_argument('--log-level', default='INFO')
    args = ap.parse_args()
    logging.basicConfig(level=args.log_level,
                        format='%(asctime)s %(levelname)s %(message)s')
    train_fold(args)


if __name__ == '__main__':
    main()
