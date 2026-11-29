#!/usr/bin/env python3
"""Train reusable preference BC or vector-RTG Preference DT on Stage 5.2 NPZ.

No validation => smoke-only, checkpoint best_train.pt; NEVER model selection.
With validation => best.pt by validation NLL. No test data involved.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import random
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from torch.utils.data import DataLoader

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preference_learning.dataset import PreferenceBCDataset, PreferenceDTDataset
from preference_learning.feasibility import ExactFeasibility
from preference_learning.models import PreferenceBC, PreferenceDT


def arguments():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--algorithm',choices=['bc','dt'],required=True)
    p.add_argument('--bc-use-rtg',action='store_true',
                   help='For a goal-conditioned BC baseline with identical RTG inputs to DT')
    p.add_argument('--train-npz',type=Path,required=True)
    p.add_argument('--validation-npz',type=Path)
    p.add_argument('--feasibility-config',type=Path,required=True,
                   help='A Stage 5.1 configs/*.json defining replicas, CPU/RAM and capacities')
    p.add_argument('--output-dir',type=Path,required=True)
    p.add_argument('--epochs',type=int,default=120)
    p.add_argument('--batch-size',type=int,default=32)
    p.add_argument('--lr',type=float,default=3e-4)
    p.add_argument('--patience',type=int,default=20)
    p.add_argument('--seed',type=int,default=42)
    p.add_argument('--hidden',type=int,default=128)
    p.add_argument('--context-len',type=int,default=5)
    p.add_argument('--n-layer',type=int,default=2)
    p.add_argument('--n-head',type=int,default=4)
    p.add_argument('--dropout',type=float,default=0.1)
    p.add_argument('--device',default='auto')
    return p.parse_args()


def setup(seed):
    random.seed(seed);np.random.seed(seed);torch.manual_seed(seed)
    if torch.cuda.is_available():torch.cuda.manual_seed_all(seed)


def loss_and_accuracy(logits, actions, valid):
    labels=actions.reshape(-1,4)
    mask=valid.reshape(-1).float()
    denom=mask.sum().clamp_min(1.)
    head_losses=[(F.cross_entropy(logit,labels[:,i],reduction='none')*mask).sum()/denom
                 for i,logit in enumerate(logits)]
    loss=torch.stack(head_losses).mean()
    preds=torch.stack([x.argmax(dim=-1) for x in logits],dim=1)
    teacher_joint=((preds==labels).all(dim=1).float()*mask).sum()/denom
    return loss, teacher_joint


def compute(model, batch, algorithm):
    if algorithm=='bc':
        if len(batch)==4:
            s,p,a,g=batch
            logits=model(s,p,a,g)
        else:
            s,p,a=batch
            logits=model(s,p,a)
        valid=torch.ones(len(s),dtype=torch.bool,device=s.device)
        teacher_actions=a
    else:
        s,p,a,g,t,valid=batch
        logits=model(s,p,a,g,t,valid)
        teacher_actions=a
    loss,joint=loss_and_accuracy(logits,teacher_actions,valid)
    return loss,joint,int(valid.sum().item())


@torch.no_grad()
def evaluate(model,loader,algorithm,device):
    model.eval()
    totals=np.zeros(3,dtype=float)
    for batch in loader:
        batch=tuple(v.to(device) for v in batch)
        loss,joint,n=compute(model,batch,algorithm)
        totals += [float(loss.item())*n,float(joint.item())*n,n]
    if totals[2]<=0:raise ValueError('No valid evaluation tokens')
    return {'nll':float(totals[0]/totals[2]),'teacher_joint_accuracy':float(totals[1]/totals[2]),
            'samples':int(totals[2])}


def main():
    args=arguments()
    if args.epochs<1 or args.batch_size<1 or args.lr<=0 or args.patience<0:
        raise ValueError('Invalid training hyperparameters')
    if args.validation_npz and args.validation_npz.resolve()==args.train_npz.resolve():
        raise ValueError('Validation must be a separate NPZ from training')
    setup(args.seed)
    def sha(path):
        digest=hashlib.sha256()
        with Path(path).open('rb') as fh:
            for part in iter(lambda: fh.read(1<<20), b''):digest.update(part)
        return digest.hexdigest()
    data_sha={'train':sha(args.train_npz),
              'validation':sha(args.validation_npz) if args.validation_npz else None,
              'feasibility_config':sha(args.feasibility_config)}
    scalepath=args.train_npz.parent/'train_fitted_scaler.json'
    scaler=json.loads(scalepath.read_text()) if scalepath.is_file() else None
    device=torch.device('cuda' if torch.cuda.is_available() else 'cpu') if args.device=='auto' else torch.device(args.device)
    masker=ExactFeasibility(args.feasibility_config)
    if args.algorithm=='bc':
        train=PreferenceBCDataset(args.train_npz,include_rtg=args.bc_use_rtg)
        val=PreferenceBCDataset(args.validation_npz,include_rtg=args.bc_use_rtg) if args.validation_npz else None
        model=PreferenceBC(masker,hidden=args.hidden,dropout=args.dropout,
                           condition_rtg=args.bc_use_rtg)
    else:
        train=PreferenceDTDataset(args.train_npz,args.context_len,masker.padding_action)
        val=PreferenceDTDataset(args.validation_npz,args.context_len,masker.padding_action) if args.validation_npz else None
        model=PreferenceDT(masker,context_len=args.context_len,hidden=args.hidden,
                           n_layer=args.n_layer,n_head=args.n_head,dropout=args.dropout)
    if val and set(train.d['trajectory_ids']) & set(val.d['trajectory_ids']):
        raise ValueError('Train/validation trajectory ID collision')
    model=model.to(device)
    gen=torch.Generator().manual_seed(args.seed)
    loader=DataLoader(train,batch_size=min(len(train),args.batch_size),shuffle=True,generator=gen)
    train_eval=DataLoader(train,batch_size=min(len(train),64),shuffle=False)
    val_eval=DataLoader(val,batch_size=min(len(val),64),shuffle=False) if val else None
    optimizer=torch.optim.AdamW(model.parameters(),lr=args.lr,weight_decay=1e-4)
    args.output_dir.mkdir(parents=True,exist_ok=True)
    history=[];best=math.inf;best_epoch=None;stale=0;started=time.perf_counter()
    def save(path,epoch,train_metrics,val_metrics):
        torch.save({'algorithm':f'preference_{args.algorithm}_stage52',
                    'epoch':epoch,'state_dict':model.state_dict(),
                    'hyperparameters':{'hidden':args.hidden,'dropout':args.dropout,
                                       'n_layer':args.n_layer,'n_head':args.n_head,
                                       'context_len':args.context_len,'bc_use_rtg':args.bc_use_rtg},
                    'feasibility_spec':masker.spec,
                    'dataset_sha256':data_sha,
                    'train_fitted_scaler':scaler,
                    'train_metrics':train_metrics,'validation_metrics':val_metrics,
                    'conditioned_on':['states','preferences'] + (['vector_RTG'] if args.bc_use_rtg else []) if args.algorithm=='bc' else
                                    ['states','preferences','vector_RTG','history_actions'],
                    'train_npz':str(args.train_npz),'validation_npz':str(args.validation_npz) if args.validation_npz else None},path)
    for epoch in range(1,args.epochs+1):
        model.train();weighted=0.;seen=0
        for batch in loader:
            batch=tuple(v.to(device) for v in batch)
            optimizer.zero_grad(set_to_none=True)
            loss,_,n=compute(model,batch,args.algorithm)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(),1.0)
            optimizer.step()
            weighted+=float(loss.item())*n;seen+=n
        tr=evaluate(model,train_eval,args.algorithm,device)
        va=evaluate(model,val_eval,args.algorithm,device) if val_eval else None
        row={'epoch':epoch,'optimization_nll':weighted/seen,'train_nll':tr['nll'],
             'train_tf_joint':tr['teacher_joint_accuracy']}
        if va: row.update(val_nll=va['nll'],val_tf_joint=va['teacher_joint_accuracy'])
        history.append(row)
        monitor=va['nll'] if va else tr['nll']
        if monitor < best-1e-5:
            best=monitor;best_epoch=epoch;stale=0
            save(args.output_dir/('best.pt' if va else 'best_train.pt'),epoch,tr,va)
        else:stale+=1
        if epoch==1 or epoch%10==0 or epoch==args.epochs:
            print(f'{args.algorithm} epoch {epoch}: train NLL {tr["nll"]:.5f}'+
                  (f' val NLL {va["nll"]:.5f}' if va else ' (train-only smoke)'),flush=True)
        if va and args.patience and stale>=args.patience:break
    last=evaluate(model,train_eval,args.algorithm,device)
    last_val=evaluate(model,val_eval,args.algorithm,device) if val_eval else None
    save(args.output_dir/'last.pt',epoch,last,last_val)
    pd.DataFrame(history).to_csv(args.output_dir/'training_history.csv',index=False)
    (args.output_dir/'summary.json').write_text(json.dumps({
        'algorithm':args.algorithm,'bc_use_rtg':args.bc_use_rtg,'mode':'validation_selection' if val else 'train_only_smoke',
        'train_episodes':len(train.d['episodes']),
        'validation_episodes':len(val.d['episodes']) if val else None,
        'train_samples':len(train),'validation_samples':len(val) if val else None,
        'best_epoch':best_epoch,'best_monitor_nll':best,'last_epoch':epoch,
        'parameters':sum(p.numel() for p in model.parameters() if p.requires_grad),
        'duration_seconds':time.perf_counter()-started,
        'dataset_sha256':data_sha,
        'train_fitted_scaler_loaded':scaler is not None,
        'metrics_caveat':'Teacher-forced NLL is not closed-loop performance; DT observes logged history.',
        'selection_warning':None if val else 'No validation: never select final scientific checkpoint.',
    },indent=2))
    print('Saved:',args.output_dir)

if __name__=='__main__': main()
