#!/usr/bin/env python3
"""Execution, backward-pass and same-timestep action non-leakage smoke checks.

Requires Transformers installed. Does not use validation/test data or make any
scientific quality claims; synthetic observations only.
"""
import torch
from multihead_dt_v1 import DTModelConfig, MultiHeadDecisionTransformer, parameter_count
from train_dt_v1 import masked_head_loss


def main():
    torch.manual_seed(42)
    model = MultiHeadDecisionTransformer(DTModelConfig(
        context_len=5, n_layer=2, n_head=4, dropout=0.0
    ))
    model.train()
    states = torch.randn(2,5,28)
    actions = torch.stack([torch.randint(0,n,(2,5)) for n in (10,15,45,28)],dim=-1)
    rtgs = torch.randn(2,5,1)
    steps = torch.arange(5)[None].expand(2,-1)
    mask = torch.ones(2,5,dtype=torch.long)
    logits = model(states,actions,rtgs,steps,mask)
    assert [x.shape for x in logits] == [(10,10),(10,15),(10,45),(10,28)]
    loss,_= masked_head_loss(logits,actions,mask)
    assert torch.isfinite(loss)
    loss.backward()
    assert any(p.grad is not None for p in model.backbone.parameters())
    model.eval()
    with torch.no_grad():
        orig = model._encode(states,actions,rtgs,steps,mask)
        modified = actions.clone()
        modified[:,2,:] = 0
        new = model._encode(states,modified,rtgs,steps,mask)
        # Changing A_2 may change predictions at t>2, but NEVER at t<=2.
        assert torch.allclose(orig[:,:3,:],new[:,:3,:],atol=1e-5,rtol=1e-5), 'action token leakage'
        inferred = model.act(states,actions,rtgs,steps,mask)
        assert inferred.shape == (2,4)
    print('DT-v1 smoke OK, trainable params:',parameter_count(model))

if __name__ == '__main__':
    main()
