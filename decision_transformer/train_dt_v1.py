#!/usr/bin/env python3
"""Train DT-v1 from offline sequence windows, optionally with held-out validation.

Metrics use recorded previous-time-step actions, not closed-loop simulator
rollouts. Model selection is by validation teacher-forced negative log-likelihood.
Without --validation-npz this is a smoke test only (no scientific model selection).
"""
from __future__ import annotations
import argparse
import json
import math
import random
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

from dt_dataset_v1 import DTTrajectoryDataset
from multihead_bc_v1 import HEAD_NAMES, HEAD_SIZES
from multihead_dt_v1 import DTModelConfig, MultiHeadDecisionTransformer, parameter_count


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument('--train-npz', type=Path, required=True)
    p.add_argument('--validation-npz', type=Path, default=None)
    p.add_argument('--output-dir', type=Path, required=True)
    p.add_argument('--context-len', type=int, default=5)
    p.add_argument('--rtg-scale', type=float, default=0.1,
                   help='Fixed scale divisor applied to return in seconds; no validation fitting')
    p.add_argument('--epochs', type=int, default=200)
    p.add_argument('--batch-size', type=int, default=16)
    p.add_argument('--learning-rate', type=float, default=3e-4)
    p.add_argument('--weight-decay', type=float, default=1e-4)
    p.add_argument('--gradient-clip-norm', type=float, default=1.0)
    p.add_argument('--hidden-dim', type=int, default=128)
    p.add_argument('--n-layer', type=int, default=3)
    p.add_argument('--n-head', type=int, default=4)
    p.add_argument('--max-ep-len', type=int, default=4096)
    p.add_argument('--dropout', type=float, default=0.1)
    p.add_argument('--decoder-hidden-dim', type=int, default=128)
    p.add_argument('--action-embedding-dim', type=int, default=32)
    p.add_argument('--patience', type=int, default=30)
    p.add_argument('--min-delta', type=float, default=1e-5)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--device', default='auto')
    p.add_argument('--num-workers', type=int, default=0)
    p.add_argument('--log-every', type=int, default=10)
    p.add_argument('--deterministic', action='store_true')
    return p.parse_args()


def seed_everything(seed, deterministic):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
    if deterministic:
        torch.use_deterministic_algorithms(True)
        if torch.cuda.is_available():
            torch.backends.cudnn.benchmark = False
            torch.backends.cudnn.deterministic = True


def select_device(name):
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu') if name == 'auto' else torch.device(name)
    if device.type == 'cuda' and not torch.cuda.is_available():
        raise ValueError('CUDA not available')
    return device


def masked_head_loss(logits_all, actions, mask):
    """Equal weight for each head; then uniform weight for valid timesteps."""
    flat_actions = actions.reshape(-1, 4)
    flat_mask = mask.reshape(-1).float()
    denom = flat_mask.sum().clamp_min(1.)
    head_losses = []
    for i, logits in enumerate(logits_all):
        loss_per_position = F.cross_entropy(logits, flat_actions[:, i], reduction='none')
        head_losses.append((loss_per_position * flat_mask).sum() / denom)
    return torch.stack(head_losses).mean(), head_losses


@torch.no_grad()
def evaluate(model, loader, device):
    model.eval()
    head_loss_sum = np.zeros(4, dtype=np.float64)
    tf_correct = np.zeros(4, dtype=np.int64)
    ar_correct = np.zeros(4, dtype=np.int64)
    tf_joint = 0
    ar_joint = 0
    n_valid = 0
    for items in loader:
        states, actions, rtgs, timesteps, mask = [x.to(device) for x in items]
        b, t, _ = states.shape
        ctx = model._encode(states, actions, rtgs, timesteps, mask)
        # Teacher forcing across both time and within current placement action.
        tf_logits = model.decoder.teacher_forced_logits(ctx.reshape(b*t, -1), actions.reshape(b*t, 4))
        tf_preds = torch.stack([x.argmax(dim=-1) for x in tf_logits], dim=-1).reshape(b,t,4)
        # Ground-truth history through time; autoregressive GREEDY within action.
        ar_preds, _ = model.decoder.greedy_decode(ctx.reshape(b*t, -1))
        ar_preds = ar_preds.reshape(b,t,4)
        valid = mask.bool()
        n_valid += int(valid.sum().item())
        for i, logits in enumerate(tf_logits):
            labels = actions[...,i].reshape(-1)
            per_token = F.cross_entropy(logits, labels, reduction='none').reshape(b,t)
            head_loss_sum[i] += float(per_token[valid].sum().item())
            tf_correct[i] += int((tf_preds[...,i][valid] == actions[...,i][valid]).sum().item())
            ar_correct[i] += int((ar_preds[...,i][valid] == actions[...,i][valid]).sum().item())
        tf_joint += int(((tf_preds == actions).all(dim=-1) & valid).sum().item())
        ar_joint += int(((ar_preds == actions).all(dim=-1) & valid).sum().item())
    if not n_valid:
        raise ValueError('Cannot evaluate empty dataset')
    results = {'loss': float((head_loss_sum / n_valid).mean()),
               'tf_joint_acc': tf_joint/n_valid,
               'ar_joint_acc_logged_history': ar_joint/n_valid,
               'valid_timestep_samples': int(n_valid)}
    for i, name in enumerate(HEAD_NAMES):
        name = name.lower()
        results[f'nll_{name}'] = float(head_loss_sum[i] / n_valid)
        results[f'tf_acc_{name}'] = float(tf_correct[i] / n_valid)
        results[f'ar_acc_logged_history_{name}'] = float(ar_correct[i] / n_valid)
    return results


def checkpoint(path, model, optimizer, epoch, config, args, train_metrics, val_metrics):
    torch.save({
        'algorithm':'multihead_dt_v1', 'epoch':int(epoch),
        'model_state_dict':model.state_dict(),
        'optimizer_state_dict':optimizer.state_dict(),
        'model_config':config.to_dict(),
        'training_config':vars(args),
        'train_metrics':train_metrics,
        'validation_metrics':val_metrics,
        'head_names':list(HEAD_NAMES), 'head_sizes':list(HEAD_SIZES),
    }, path)


def main():
    args = parse_args()
    if args.epochs <= 0 or args.batch_size <= 0 or args.learning_rate <= 0:
        raise ValueError('epochs, batch_size, learning_rate must be positive')
    seed_everything(args.seed,args.deterministic)
    device = select_device(args.device)
    train_set = DTTrajectoryDataset(args.train_npz, args.context_len, args.rtg_scale)
    val_set = DTTrajectoryDataset(args.validation_npz, args.context_len, args.rtg_scale) if args.validation_npz else None
    generator = torch.Generator().manual_seed(args.seed)
    train_loader = DataLoader(train_set, batch_size=min(args.batch_size,len(train_set)),
                              shuffle=True, generator=generator, num_workers=args.num_workers)
    train_eval = DataLoader(train_set, batch_size=min(64,len(train_set)), num_workers=args.num_workers)
    val_eval = DataLoader(val_set, batch_size=min(64,len(val_set)), num_workers=args.num_workers) if val_set else None
    config = DTModelConfig(hidden_dim=args.hidden_dim, n_layer=args.n_layer,
         n_head=args.n_head, context_len=args.context_len,
         max_ep_len=args.max_ep_len, dropout=args.dropout,
         decoder_hidden_dim=args.decoder_hidden_dim,
         action_embedding_dim=args.action_embedding_dim)
    model = MultiHeadDecisionTransformer(config).to(device)
    optimizer = torch.optim.AdamW(model.parameters(),lr=args.learning_rate,weight_decay=args.weight_decay)
    args.output_dir.mkdir(parents=True,exist_ok=True)
    history=[]; best_value=math.inf; best_epoch=None; no_improvement=0
    wall_start=time.perf_counter()
    for epoch in range(1,args.epochs+1):
        model.train()
        running_loss=0.; seen=0
        for items in train_loader:
            states, actions, rtgs, timesteps, mask = [x.to(device) for x in items]
            optimizer.zero_grad(set_to_none=True)
            logits=model(states, actions, rtgs, timesteps, mask)
            loss,_ = masked_head_loss(logits, actions, mask)
            loss.backward()
            if args.gradient_clip_norm > 0:
                torch.nn.utils.clip_grad_norm_(model.parameters(),args.gradient_clip_norm)
            optimizer.step()
            n = int(mask.sum().item())
            running_loss += float(loss.item())*n
            seen += n
        train_metrics=evaluate(model,train_eval,device)
        val_metrics=evaluate(model,val_eval,device) if val_eval else None
        row={'epoch':epoch,'optimization_loss':running_loss/max(1,seen),
             **{'train_'+k:v for k,v in train_metrics.items()}}
        if val_metrics:
            row.update({'val_'+k:v for k,v in val_metrics.items()})
        history.append(row)
        monitored=val_metrics['loss'] if val_metrics else train_metrics['loss']
        if monitored < best_value-args.min_delta:
            best_value=monitored; best_epoch=epoch; no_improvement=0
            checkpoint(args.output_dir / ('best.pt' if val_set else 'best_train.pt'),
                       model,optimizer,epoch,config,args,train_metrics,val_metrics)
        else:
            no_improvement += 1
        if epoch==1 or epoch%args.log_every==0 or epoch==args.epochs:
            print(f'epoch={epoch:04d} train_nll={train_metrics["loss"]:.5f}' +
                  (f' val_nll={val_metrics["loss"]:.5f}' if val_metrics else ''), flush=True)
        if val_set and args.patience>0 and no_improvement>=args.patience:
            print(f'early_stop={epoch} best_epoch={best_epoch}',flush=True)
            break
    final_train=evaluate(model,train_eval,device)
    final_val=evaluate(model,val_eval,device) if val_eval else None
    checkpoint(args.output_dir/'last.pt',model,optimizer,history[-1]['epoch'],
               config,args,final_train,final_val)
    pd.DataFrame(history).to_csv(args.output_dir/'training_history.csv',index=False)
    summary={
        'name':'multihead_dt_v1',
        'mode':'train_validation_model_selection' if val_set else 'train_only_smoke_no_model_selection',
        'train_npz':str(args.train_npz),
        'validation_npz':str(args.validation_npz) if val_set else None,
        'device':str(device), 'seed':args.seed,
        'epochs_requested':args.epochs,'epochs_completed':history[-1]['epoch'],
        'best_epoch':best_epoch,'best_monitored_loss':best_value,
        'monitor':'validation_loss' if val_set else 'training_loss',
        'elapsed_seconds':time.perf_counter()-wall_start,
        'train_windows':len(train_set), 'validation_windows':len(val_set) if val_set else 0,
        'trainable_parameters':parameter_count(model),
        'model_config':config.to_dict(), 'rtg_scale':args.rtg_scale,
        'final_train_metrics':final_train,'final_validation_metrics':final_val,
        'metric_warning':'Autoregressive action metrics condition on logged history; not simulator rollout.',
        'selection_warning':None if val_set else 'No validation; never use these runs for selection.',
    }
    (args.output_dir/'training_summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
    print('DT-v1 training OK; mode:',summary['mode'], 'saved:',args.output_dir)

if __name__ == '__main__':
    main()
