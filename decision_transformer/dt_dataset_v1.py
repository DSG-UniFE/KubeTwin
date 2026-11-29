#!/usr/bin/env python3
"""Build causal sequence windows from Phase-II learner_dataset_v1.npz.

No data augmentation or refitting scalers. Uses states_norm from the upstream
training-only state scaler; 'returns_to_go' must be present (or explicit alias).
Separate train and validation NPZs must have the SAME state normalization.
"""
from __future__ import annotations
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import Dataset
from multihead_bc_v1 import HEAD_SIZES


class DTTrajectoryDataset(Dataset):
    def __init__(self, npz_path: Path, context_len: int = 5, rtg_scale: float = 0.1):
        if context_len < 1 or rtg_scale <= 0:
            raise ValueError("context_len and rtg_scale must be positive")
        with np.load(npz_path, allow_pickle=False) as d:
            required = {"states_norm", "action_labels", "trajectory_index", "trajectory_ids", "timesteps"}
            missing = required - set(d.files)
            if missing:
                raise ValueError(f"{npz_path}: missing arrays {sorted(missing)}")
            rtg_keys = [k for k in ("returns_to_go", "rtgs", "returns_to_go_v1") if k in d.files]
            if not rtg_keys:
                raise ValueError(f"{npz_path}: RTG array absent; expected 'returns_to_go'. Never infer it from normalized states.")
            self.states = np.asarray(d["states_norm"], dtype=np.float32)
            self.actions = np.asarray(d["action_labels"], dtype=np.int64)
            self.rtgs = np.asarray(d[rtg_keys[0]], dtype=np.float32).reshape(-1)
            self.traj_index = np.asarray(d["trajectory_index"], dtype=np.int64)
            self.traj_ids = np.asarray(d["trajectory_ids"]).astype(str)
            self.timesteps = np.asarray(d["timesteps"], dtype=np.int64)
        n = len(self.states)
        if self.states.shape != (n, 28) or self.actions.shape != (n, 4):
            raise ValueError("Expected states_norm [N,28] and action_labels [N,4]")
        if not (len(self.actions) == len(self.rtgs) == len(self.traj_index) == len(self.timesteps)):
            raise ValueError("Inconsistent number of transitions")
        if not np.isfinite(self.states).all() or not np.isfinite(self.rtgs).all():
            raise ValueError("NaN/inf states or RTG")
        for i, size in enumerate(HEAD_SIZES):
            if ((self.actions[:, i] < 0) | (self.actions[:, i] >= size)).any():
                raise ValueError(f"head {i}: action class out of bounds")
        if (self.timesteps < 0).any():
            raise ValueError("Negative timesteps")

        self.context_len = int(context_len)
        self.rtg_scale = float(rtg_scale)
        self.windows = []
        for idx, _ in enumerate(self.traj_ids):
            indices = np.flatnonzero(self.traj_index == idx)
            if not len(indices):
                raise ValueError(f"Empty trajectory index {idx}")
            indices = indices[np.argsort(self.timesteps[indices], kind="stable")]
            ts = self.timesteps[indices]
            if ts[0] != 0 or not np.array_equal(ts, np.arange(len(ts))):
                raise ValueError(f"Trajectory {idx} lacks contiguous 0-based timesteps")
            # Non-overlapping trajectory boundaries. Long trajectories use sliding
            # windows; short ones are left-padded to context_len.
            if len(indices) <= context_len:
                self.windows.append(indices)
            else:
                for start in range(len(indices) - context_len + 1):
                    self.windows.append(indices[start : start + context_len])
        if len(np.unique(self.traj_index)) != len(self.traj_ids):
            raise ValueError("trajectory_indices must match trajectory_ids")
        if not self.windows:
            raise ValueError("Empty training dataset")

    def __len__(self):
        return len(self.windows)

    def __getitem__(self, index):
        indices = self.windows[index]
        k, n = self.context_len, len(indices)
        # RIGHT-padding avoids all-masked early queries with causal attention.
        # Padded positions do not contribute to loss.
        states = np.zeros((k, 28), dtype=np.float32)
        actions = np.zeros((k, 4), dtype=np.int64)
        rtgs = np.zeros((k, 1), dtype=np.float32)
        timesteps = np.zeros(k, dtype=np.int64)
        attention_mask = np.zeros(k, dtype=np.int64)
        states[:n] = self.states[indices]
        actions[:n] = self.actions[indices]
        rtgs[:n, 0] = self.rtgs[indices] / self.rtg_scale
        timesteps[:n] = self.timesteps[indices]
        attention_mask[:n] = 1
        return (
            torch.from_numpy(states), torch.from_numpy(actions),
            torch.from_numpy(rtgs), torch.from_numpy(timesteps),
            torch.from_numpy(attention_mask),
        )
