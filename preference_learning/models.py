"""Models with preference and vector-RTG inputs and a four-head placement decoder.

DT preserves causal (RTG, state+preference, previous action) token ordering.
Both models use exactly the same globally feasible autoregressive placement decoder.
"""
from dataclasses import dataclass
from typing import Optional
import torch
from torch import nn
from .multihead_bc_v1 import StateEncoder, AutoregressivePlacementDecoder
from .multihead_dt_v1 import DTModelConfig, MultiHeadDecisionTransformer


class PreferenceBC(nn.Module):
    def __init__(self, masker, hidden=128, dropout=.1, action_embedding_dim=32, condition_rtg=False):
        super().__init__()
        self.masker=masker
        self.condition_rtg=bool(condition_rtg)
        self.hidden=hidden
        self.dropout=dropout
        self.action_embedding_dim=action_embedding_dim
        self.encoder=StateEncoder(state_dim=34 if self.condition_rtg else 31,hidden_dim=hidden,context_dim=hidden,dropout=dropout)
        self.decoder=AutoregressivePlacementDecoder(context_dim=hidden,hidden_dim=hidden,
                    action_embedding_dim=action_embedding_dim,dropout=dropout)

    def _encode_pref(self, states, prefs, rtgs=None):
        if states.ndim!=2 or states.shape[1]!=28 or prefs.shape!=(len(states),3):
            raise ValueError('BC needs states [N,28], preferences [N,3]')
        if self.condition_rtg:
            if rtgs is None or rtgs.shape!=(len(states),3):
                raise ValueError('Goal-conditioned BC also requires vector RTGs [N,3]')
            return self.encoder(torch.cat((states,prefs,rtgs),dim=-1))
        return self.encoder(torch.cat((states,prefs),dim=-1))

    def forward(self, states, prefs, targets, rtgs=None):
        h=self._encode_pref(states,prefs,rtgs)
        return self.masker.teacher_forced(self.decoder,h,targets)

    @torch.no_grad()
    def act(self, states, prefs, rtgs=None):
        h=self._encode_pref(states,prefs,rtgs)
        return self.masker.greedy(self.decoder,h)


class PreferenceDT(MultiHeadDecisionTransformer):
    """Reuse the original HF backbone and shared action decoder, add 3D RTG + preference.

    Preference is concatenated to STATE token; vector RTG is its own token.
    No future outcomes or future actions are available to the state prediction.
    """
    def __init__(self, masker, context_len=5, hidden=128, n_layer=2, n_head=4,
                 dropout=.1, action_embedding_dim=32):
        config=DTModelConfig(state_dim=31,hidden_dim=hidden,n_layer=n_layer,
                             n_head=n_head,context_len=context_len,dropout=dropout,
                             decoder_hidden_dim=hidden,action_embedding_dim=action_embedding_dim)
        super().__init__(config)
        self.embed_rtg = nn.Linear(3, hidden)  # v1 used scalar RTG
        self.masker=masker

    def _encode_pref(self, states, prefs, actions, rtgs, timesteps, attn):
        if states.ndim!=3 or states.shape[-1]!=28:
            raise ValueError('DT states must be [B,T,28]')
        b,t,_=states.shape
        if prefs.shape!=(b,t,3) or rtgs.shape!=(b,t,3) or actions.shape!=(b,t,4):
            raise ValueError('DT preferences/RTG must be [B,T,3]; actions [B,T,4]')
        if attn.shape!=(b,t) or timesteps.shape!=(b,t):
            raise ValueError('DT attention and timesteps must be [B,T]')
        if t>self.config.context_len or (timesteps<0).any() or (timesteps>=self.config.max_ep_len).any():
            raise ValueError('DT timestep/context out of bounds')
        times=self.embed_timestep(timesteps.long())
        rtg_emb=self.embed_rtg(rtgs.float())+times+self.embed_type.weight[0]
        state_emb=self.embed_state(torch.cat((states.float(),prefs.float()),dim=-1)) + times + self.embed_type.weight[1]
        action_embs=torch.cat([emb(actions[...,i].long())
                               for i,emb in enumerate(self.embed_action_heads)],dim=-1)
        action_emb=self.project_action(action_embs)+times+self.embed_type.weight[2]
        tokens=self.embed_ln(torch.stack((rtg_emb,state_emb,action_emb),dim=2)).reshape(b,3*t,self.config.hidden_dim)
        token_mask=attn.long().unsqueeze(-1).expand(b,t,3).reshape(b,3*t)
        output=self.backbone(inputs_embeds=tokens,attention_mask=token_mask,
                             position_ids=torch.zeros((b,3*t),device=states.device,dtype=torch.long),
                             use_cache=False,return_dict=True)
        return output.last_hidden_state.reshape(b,t,3,self.config.hidden_dim)[:,:,1,:]

    def forward(self, states, prefs, actions, rtgs, timesteps, attn):
        ctx=self._encode_pref(states,prefs,actions,rtgs,timesteps,attn)
        b,t,h=ctx.shape
        return self.masker.teacher_forced(self.decoder,ctx.reshape(b*t,h),actions.reshape(b*t,4))

    @torch.no_grad()
    def act(self, states, prefs, action_history, rtgs, timesteps, attn):
        ctx=self._encode_pref(states,prefs,action_history,rtgs,timesteps,attn)
        pos=torch.arange(attn.shape[1],device=attn.device)[None,:]
        if (attn.sum(dim=1)==0).any():raise ValueError('Empty DT context')
        last=(pos*attn.long()).max(dim=1).values
        current=ctx[torch.arange(len(ctx),device=ctx.device),last]
        return self.masker.greedy(self.decoder,current)
