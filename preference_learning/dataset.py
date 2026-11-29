"""Strict adapters for Stage 5.2 train/validation NPZs (NOT v1 learner NPZs).

Source Stage 5.2 format: trajectory_ids [N] per-transition strings; no trajectory_index.
States and vector RTGs are already z-scored by the train-fitted Stage 5.2 scaler.
"""
from pathlib import Path
import numpy as np
import torch
from torch.utils.data import Dataset

HEAD_SIZES = (10, 15, 45, 28)


def load_dataset(path):
    path = Path(path)
    with np.load(path, allow_pickle=False) as f:
        required = {'states_normalized', 'actions', 'preferences',
                    'returns_to_go_normalized', 'returns_to_go', 'rewards',
                    'trajectory_ids', 'timesteps', 'terminals'}
        missing = required - set(f.files)
        if missing:
            raise ValueError(f'{path}: missing Stage 5.2 arrays: {sorted(missing)}')
        d = {name: np.asarray(f[name]).copy() for name in required}

    s = d['states_normalized'].astype(np.float32)
    a = d['actions'].astype(np.int64)
    p = d['preferences'].astype(np.float32)
    g = d['returns_to_go_normalized'].astype(np.float32)
    r = d['rewards'].astype(np.float32)
    g_raw = d['returns_to_go'].astype(np.float32)
    tid = d['trajectory_ids'].astype(str)
    t = d['timesteps'].astype(np.int64)
    terminal = d['terminals'].astype(bool)
    n = len(s)
    for label, value, shape in [
        ('states_normalized', s, (n,28)), ('actions', a, (n,4)),
        ('preferences',p,(n,3)), ('returns_to_go_normalized',g,(n,3)),
        ('returns_to_go',g_raw,(n,3)), ('rewards',r,(n,3)),
        ('trajectory_ids',tid,(n,)), ('timesteps',t,(n,)),
        ('terminals',terminal,(n,))]:
        if value.shape != shape:
            raise ValueError(f'{path}: {label} must be {shape}, got {value.shape}')
    if n < 1 or any(not np.isfinite(x).all() for x in (s,p,g,r,g_raw)):
        raise ValueError(f'{path}: empty data or NaN/inf')
    if (p < -1e-6).any() or not np.allclose(p.sum(axis=1), 1., atol=1e-5):
        raise ValueError('Preference weights must lie on the probability simplex')
    for h,k in enumerate(HEAD_SIZES):
        if (a[:,h] < 0).any() or (a[:,h] >= k).any():
            raise ValueError(f'Action head {h} out of range 0..{k-1}')

    # The NPZ stores per-transition episode strings (different from v1 NPZ).
    # Group in order of first occurrence; never form windows across episodes.
    episodes = {}
    for i, x in enumerate(tid.tolist()):
        episodes.setdefault(x, []).append(i)
    if len(episodes) < 1:
        raise ValueError('No episodes found')
    groups = []
    for x, indices in episodes.items():
        ordered = np.asarray(indices, dtype=np.int64)
        ts = t[ordered]
        order = np.argsort(ts, kind='stable')
        ordered, ts = ordered[order], ts[order]
        if not np.array_equal(ts, np.arange(len(ts))):
            raise ValueError(f'{x}: non-contiguous timestep sequence')
        if terminal[ordered].tolist() != [False]*(len(ts)-1)+[True]:
            raise ValueError(f'{x}: terminal marker not confined to last timestep')
        if not np.allclose(p[ordered], p[ordered[0]], atol=1e-6):
            raise ValueError(f'{x}: fixed-episode preference changes inside episode')
        if not np.allclose(np.cumsum(r[ordered][::-1], axis=0)[::-1],
                           g_raw[ordered], atol=2e-5, rtol=2e-4):
            raise ValueError(f'{x}: vector RTG does not match undiscounted rewards')
        groups.append(ordered)
    d = dict(states=s, actions=a, preferences=p, rtgs=g,
             rtgs_raw=g_raw, rewards=r, trajectory_ids=tid,
             timesteps=t, terminals=terminal, episodes=groups)
    return d


class PreferenceBCDataset(Dataset):
    def __init__(self, path, include_rtg=False):
        self.d = load_dataset(path)
        self.include_rtg = bool(include_rtg)
    def __len__(self):
        return len(self.d['actions'])
    def __getitem__(self, i):
        d = self.d
        items = (torch.from_numpy(d['states'][i]),
                 torch.from_numpy(d['preferences'][i]),
                 torch.from_numpy(d['actions'][i]))
        return items + (torch.from_numpy(d['rtgs'][i]),) if self.include_rtg else items


class PreferenceDTDataset(Dataset):
    def __init__(self, path, context_len=5, padding_action=(0,0,0,0)):
        if context_len < 1: raise ValueError('context_len must be positive')
        self.d = load_dataset(path)
        self.context_len = int(context_len)
        self.padding_action = np.array(padding_action, dtype=np.int64)
        self.windows = []
        for episode in self.d['episodes']:
            # For a five-step episode and context_len=5, one full sequence.
            # For longer episodes, overlapping windows preserve boundaries.
            if len(episode) <= context_len:
                self.windows.append(episode)
            else:
                for start in range(len(episode)-context_len+1):
                    self.windows.append(episode[start:start+context_len])
    def __len__(self):
        return len(self.windows)
    def __getitem__(self, i):
        idx = self.windows[i]
        n, k, d = len(idx), self.context_len, self.d
        states = np.zeros((k,28), np.float32)
        prefs = np.zeros((k,3), np.float32)
        rtgs = np.zeros((k,3), np.float32)
        actions = np.tile(self.padding_action[None], (k,1))
        timesteps = np.zeros(k, np.int64)
        attn = np.zeros(k, np.int64)
        states[:n],prefs[:n],rtgs[:n] = d['states'][idx],d['preferences'][idx],d['rtgs'][idx]
        actions[:n],timesteps[:n],attn[:n] = d['actions'][idx],d['timesteps'][idx],1
        return tuple(torch.from_numpy(x) for x in (states,prefs,actions,rtgs,timesteps,attn))
