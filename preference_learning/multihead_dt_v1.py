#!/usr/bin/env python3
"""Decision Transformer v1: HF causal backbone + shared categorical placement decoder.

Token order: (RTG_t, state_t, action_t) repeated over time. The prediction for
A_t uses the hidden representation at the STATE_t token, before the ACTION_t
input token. In the attention mask, causal self-attention therefore excludes
A_t and every subsequent token from that prediction.

A_t is encoded for conditioning later timesteps ONLY; within each timestep the
existing AutoregressivePlacementDecoder models the four categorical heads.
"""
from __future__ import annotations
from dataclasses import asdict, dataclass
from typing import List, Optional, Tuple

import torch
from torch import Tensor, nn

from .multihead_bc_v1 import AutoregressivePlacementDecoder, HEAD_SIZES, STATE_DIM_V1


@dataclass(frozen=True)
class DTModelConfig:
    state_dim: int = STATE_DIM_V1
    hidden_dim: int = 128
    n_layer: int = 3
    n_head: int = 4
    context_len: int = 5  # number of decisions, not transformer tokens
    max_ep_len: int = 4096
    dropout: float = 0.1
    decoder_hidden_dim: int = 128
    action_embedding_dim: int = 32
    head_sizes: Tuple[int, ...] = HEAD_SIZES

    def to_dict(self):
        data = asdict(self)
        data["head_sizes"] = list(self.head_sizes)
        return data


class MultiHeadDecisionTransformer(nn.Module):
    """Train from scratch, i.e., randomly initialized Hugging Face DT backbone."""

    def __init__(self, config: DTModelConfig = DTModelConfig()):
        super().__init__()
        if config.hidden_dim % config.n_head:
            raise ValueError("hidden_dim must be divisible by n_head")
        if config.context_len < 1 or config.max_ep_len < 1:
            raise ValueError("context_len and max_ep_len must be positive")
        if tuple(config.head_sizes) != HEAD_SIZES:
            raise ValueError("This v1 expects the BC action catalogs (10/15/45/28).")
        self.config = config

        try:
            from transformers import DecisionTransformerConfig, DecisionTransformerGPT2Model
        except ImportError as exc:
            raise ImportError(
                "Hugging Face Transformers is required: pip install 'transformers==4.57.3'"
            ) from exc

        backbone_config = DecisionTransformerConfig(
            state_dim=config.state_dim,
            act_dim=len(config.head_sizes),
            hidden_size=config.hidden_dim,
            max_ep_len=config.max_ep_len,
            vocab_size=1,
            n_positions=3 * config.context_len + 3,
            n_layer=config.n_layer,
            n_head=config.n_head,
            resid_pdrop=config.dropout,
            embd_pdrop=config.dropout,
            attn_pdrop=config.dropout,
            action_tanh=False,
            use_cache=False,
        )
        self.backbone = DecisionTransformerGPT2Model(backbone_config)
        self.embed_timestep = nn.Embedding(config.max_ep_len, config.hidden_dim)
        self.embed_rtg = nn.Linear(1, config.hidden_dim)
        self.embed_state = nn.Linear(config.state_dim, config.hidden_dim)
        # Action catalog IDs are categorical (not continuous vectors).
        self.embed_action_heads = nn.ModuleList(
            [nn.Embedding(size, config.action_embedding_dim) for size in config.head_sizes]
        )
        self.project_action = nn.Linear(
            len(config.head_sizes) * config.action_embedding_dim, config.hidden_dim
        )
        self.embed_type = nn.Embedding(3, config.hidden_dim)
        self.embed_ln = nn.LayerNorm(config.hidden_dim)
        self.decoder = AutoregressivePlacementDecoder(
            context_dim=config.hidden_dim,
            head_sizes=config.head_sizes,
            hidden_dim=config.decoder_hidden_dim,
            action_embedding_dim=config.action_embedding_dim,
            dropout=config.dropout,
        )

    def _encode(self, states: Tensor, actions: Tensor, rtgs: Tensor,
                timesteps: Tensor, attention_mask: Tensor) -> Tensor:
        if states.ndim != 3 or states.shape[-1] != self.config.state_dim:
            raise ValueError("states must have shape [B,T,28]")
        b, t, _ = states.shape
        if t > self.config.context_len:
            raise ValueError("T exceeds configured context_len; crop context before invoking model")
        if actions.shape != (b, t, 4) or rtgs.shape != (b, t, 1):
            raise ValueError("actions [B,T,4] and rtgs [B,T,1] are required")
        if timesteps.shape != (b, t) or attention_mask.shape != (b, t):
            raise ValueError("timesteps and attention_mask must have shape [B,T]")
        if ((timesteps < 0) | (timesteps >= self.config.max_ep_len)).any():
            raise ValueError("timestep outside [0,max_ep_len)")
        for i, size in enumerate(self.config.head_sizes):
            if ((actions[..., i] < 0) | (actions[..., i] >= size)).any():
                raise ValueError(f"Invalid action ID in head {i}")
        time_embed = self.embed_timestep(timesteps.long())
        rtg_emb = self.embed_rtg(rtgs.float()) + time_embed + self.embed_type.weight[0]
        state_emb = self.embed_state(states.float()) + time_embed + self.embed_type.weight[1]
        action_cat = torch.cat(
            [embedding(actions[..., i].long())
             for i, embedding in enumerate(self.embed_action_heads)], dim=-1
        )
        action_emb = self.project_action(action_cat) + time_embed + self.embed_type.weight[2]

        # [B,T,3,H] -> [B,3T,H], crucially ordered R_t, S_t, A_t.
        tokens = self.embed_ln(torch.stack((rtg_emb, state_emb, action_emb), dim=2))
        token_mask = attention_mask.long().unsqueeze(-1).expand(b, t, 3)
        tokens = tokens.reshape(b, 3 * t, self.config.hidden_dim)
        token_mask = token_mask.reshape(b, 3 * t)
        # Disable backbone's generic absolute position embeddings. The timestep
        # embedding above preserves the DT's environment-timestep semantics.
        output = self.backbone(
            inputs_embeds=tokens,
            attention_mask=token_mask,
            position_ids=torch.zeros((b, 3 * t), dtype=torch.long, device=states.device),
            use_cache=False,
            return_dict=True,
        )
        hidden = output.last_hidden_state.reshape(b, t, 3, self.config.hidden_dim)
        return hidden[:, :, 1, :]  # STATE token: never sees current ACTION token

    def forward(self, states: Tensor, actions: Tensor, rtgs: Tensor,
                timesteps: Tensor, attention_mask: Tensor) -> List[Tensor]:
        context = self._encode(states, actions, rtgs, timesteps, attention_mask)
        b, t, h = context.shape
        return self.decoder.teacher_forced_logits(
            context.reshape(b * t, h), actions.reshape(b * t, 4)
        )  # each head [B*T,head_size], including padded positions (mask in loss)

    @torch.no_grad()
    def act(self, states: Tensor, history_actions: Tensor, rtgs: Tensor,
            timesteps: Tensor, attention_mask: Tensor) -> Tensor:
        """Predict the action at the last valid step of each supplied context.

        Set history_actions for the queried step to any valid placeholder IDs;
        thanks to causality this token cannot affect its own prediction. For
        next step, supply the actually selected action in history_actions.
        """
        context = self._encode(states, history_actions, rtgs, timesteps, attention_mask)
        n_valid = attention_mask.long().sum(dim=1)
        if (n_valid <= 0).any():
            raise ValueError("Every batch item must have a valid timestep")
        # Identify final valid index (typically right-padded batch).
        positions = torch.arange(attention_mask.shape[1], device=attention_mask.device)
        last_indices = (positions[None] * attention_mask.long()).max(dim=1).values
        selected = context[torch.arange(context.shape[0], device=context.device), last_indices]
        predictions, _ = self.decoder.greedy_decode(selected)
        return predictions


def parameter_count(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters() if p.requires_grad)
