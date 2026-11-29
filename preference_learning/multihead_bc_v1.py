#!/usr/bin/env python3
"""Multi-head autoregressive Behavior Cloning model for Placement Action-v1.

The module intentionally separates the reusable autoregressive placement decoder
from the state encoder. The decoder can therefore be reused later with a
Decision Transformer hidden representation without changing the action
parameterization.

Action factorization
--------------------
P(a|h) = P(a_S0|h)
         P(a_S1|h,a_S0)
         P(a_S3|h,a_S0,a_S1)
         P(a_S4|h,a_S0,a_S1,a_S3)

Head sizes are fixed by Action-v1:
    S0=10, S1=15, S3=45, S4=28.

During BC training, teacher forcing conditions each later head on the ground-
truth previous service placements. During inference, greedy decoding feeds back
predicted placements autoregressively.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Iterable, List, Optional, Sequence, Tuple

import torch
from torch import Tensor, nn


HEAD_NAMES: Tuple[str, ...] = ("S0", "S1", "S3", "S4")
HEAD_SIZES: Tuple[int, ...] = (10, 15, 45, 28)
STATE_DIM_V1 = 28


@dataclass(frozen=True)
class BCModelConfig:
    state_dim: int = STATE_DIM_V1
    encoder_hidden_dim: int = 128
    context_dim: int = 128
    decoder_hidden_dim: int = 128
    action_embedding_dim: int = 32
    dropout: float = 0.1
    head_names: Tuple[str, ...] = HEAD_NAMES
    head_sizes: Tuple[int, ...] = HEAD_SIZES

    def to_dict(self):
        data = asdict(self)
        data["head_names"] = list(self.head_names)
        data["head_sizes"] = list(self.head_sizes)
        return data


class StateEncoder(nn.Module):
    """Compact MLP encoder for normalized State-v1 vectors."""

    def __init__(
        self,
        state_dim: int,
        hidden_dim: int,
        context_dim: int,
        dropout: float,
    ) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(state_dim, hidden_dim),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim, context_dim),
            nn.ReLU(),
        )

    def forward(self, states: Tensor) -> Tensor:
        if states.ndim != 2:
            raise ValueError(
                f"Expected states [batch,state_dim], got shape {tuple(states.shape)}"
            )
        return self.net(states)


class AutoregressivePlacementDecoder(nn.Module):
    """Reusable autoregressive categorical decoder for placement heads.

    Each head sees the common context plus embeddings of every previously
    selected service placement. This preserves the desired conditional
    factorization and leaves a natural insertion point for feasibility masks in
    future resource-constrained versions.
    """

    def __init__(
        self,
        context_dim: int,
        head_sizes: Sequence[int] = HEAD_SIZES,
        hidden_dim: int = 128,
        action_embedding_dim: int = 32,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()

        self.context_dim = int(context_dim)
        self.head_sizes = tuple(int(x) for x in head_sizes)
        self.action_embedding_dim = int(action_embedding_dim)

        if len(self.head_sizes) != 4:
            raise ValueError("Placement Action-v1 requires exactly four heads.")
        if any(size <= 1 for size in self.head_sizes):
            raise ValueError("Every categorical head must have at least two classes.")

        # One embedding table per head. Embedding i is consumed only by heads
        # after i, so the final embedding is retained for architectural symmetry
        # and future reuse but is not consumed in v1 decoding.
        self.action_embeddings = nn.ModuleList(
            [nn.Embedding(size, action_embedding_dim) for size in self.head_sizes]
        )

        heads = []
        for head_index, size in enumerate(self.head_sizes):
            input_dim = context_dim + head_index * action_embedding_dim
            heads.append(
                nn.Sequential(
                    nn.Linear(input_dim, hidden_dim),
                    nn.ReLU(),
                    nn.Dropout(dropout),
                    nn.Linear(hidden_dim, size),
                )
            )
        self.heads = nn.ModuleList(heads)

    @staticmethod
    def _apply_mask(logits: Tensor, mask: Optional[Tensor]) -> Tensor:
        if mask is None:
            return logits
        if mask.dtype != torch.bool:
            mask = mask.to(dtype=torch.bool)
        if mask.shape != logits.shape:
            raise ValueError(
                f"Mask shape {tuple(mask.shape)} != logits shape {tuple(logits.shape)}"
            )
        if (~mask).all(dim=1).any():
            raise ValueError("At least one sample has no feasible action for a head.")
        return logits.masked_fill(~mask, torch.finfo(logits.dtype).min)

    def _head_input(self, context: Tensor, previous_actions: Sequence[Tensor]) -> Tensor:
        if not previous_actions:
            return context
        embeddings = [
            self.action_embeddings[i](action)
            for i, action in enumerate(previous_actions)
        ]
        return torch.cat([context, *embeddings], dim=-1)

    def teacher_forced_logits(
        self,
        context: Tensor,
        target_actions: Tensor,
        masks: Optional[Sequence[Optional[Tensor]]] = None,
    ) -> List[Tensor]:
        """Return logits for all heads using ground-truth previous actions."""
        if target_actions.ndim != 2 or target_actions.shape[1] != len(self.head_sizes):
            raise ValueError(
                "target_actions must have shape [batch,4], got "
                f"{tuple(target_actions.shape)}"
            )
        if context.shape[0] != target_actions.shape[0]:
            raise ValueError("Context and target batch sizes differ.")

        if masks is None:
            masks = [None] * len(self.head_sizes)
        if len(masks) != len(self.head_sizes):
            raise ValueError("masks must contain one entry per action head.")

        logits_all: List[Tensor] = []
        previous: List[Tensor] = []

        for i, head in enumerate(self.heads):
            head_input = self._head_input(context, previous)
            logits = head(head_input)
            logits = self._apply_mask(logits, masks[i])
            logits_all.append(logits)
            previous.append(target_actions[:, i].long())

        return logits_all

    @torch.no_grad()
    def greedy_decode(
        self,
        context: Tensor,
        masks: Optional[Sequence[Optional[Tensor]]] = None,
    ) -> Tuple[Tensor, List[Tensor]]:
        """Greedy autoregressive decoding using previously predicted actions."""
        if masks is None:
            masks = [None] * len(self.head_sizes)
        if len(masks) != len(self.head_sizes):
            raise ValueError("masks must contain one entry per action head.")

        predictions: List[Tensor] = []
        logits_all: List[Tensor] = []

        for i, head in enumerate(self.heads):
            head_input = self._head_input(context, predictions)
            logits = head(head_input)
            logits = self._apply_mask(logits, masks[i])
            pred = logits.argmax(dim=-1)
            logits_all.append(logits)
            predictions.append(pred)

        return torch.stack(predictions, dim=1), logits_all


class MultiHeadBehaviorCloning(nn.Module):
    """State-v1 encoder + reusable autoregressive placement decoder."""

    def __init__(self, config: BCModelConfig = BCModelConfig()) -> None:
        super().__init__()
        self.config = config

        self.encoder = StateEncoder(
            state_dim=config.state_dim,
            hidden_dim=config.encoder_hidden_dim,
            context_dim=config.context_dim,
            dropout=config.dropout,
        )

        self.decoder = AutoregressivePlacementDecoder(
            context_dim=config.context_dim,
            head_sizes=config.head_sizes,
            hidden_dim=config.decoder_hidden_dim,
            action_embedding_dim=config.action_embedding_dim,
            dropout=config.dropout,
        )

    def encode(self, states: Tensor) -> Tensor:
        return self.encoder(states)

    def forward(self, states: Tensor, target_actions: Tensor) -> List[Tensor]:
        context = self.encode(states)
        return self.decoder.teacher_forced_logits(context, target_actions)

    @torch.no_grad()
    def act(self, states: Tensor) -> Tensor:
        context = self.encode(states)
        actions, _ = self.decoder.greedy_decode(context)
        return actions


def parameter_count(module: nn.Module) -> int:
    return sum(p.numel() for p in module.parameters() if p.requires_grad)


if __name__ == "__main__":
    # Lightweight shape sanity check when run directly.
    model = MultiHeadBehaviorCloning()
    states = torch.zeros(8, STATE_DIM_V1)
    targets = torch.stack(
        [
            torch.randint(0, HEAD_SIZES[i], (8,))
            for i in range(4)
        ],
        dim=1,
    )
    logits = model(states, targets)
    decoded = model.act(states)
    assert [tuple(x.shape) for x in logits] == [(8, 10), (8, 15), (8, 45), (8, 28)]
    assert tuple(decoded.shape) == (8, 4)
    print("multihead_bc_v1: OK")
    print("trainable_parameters:", parameter_count(model))
