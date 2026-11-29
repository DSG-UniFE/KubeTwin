"""Exact dynamic prefix-feasibility masking, shared by BC and DT.

Delegates capacity semantics to the validated KubeTwin v2a ConditionalFeasibility.
Both teacher forcing and greedy decoding are masked. This is mandatory: a static
mask per head is insufficient because later-head legality depends on the prefix.
"""
from pathlib import Path
from functools import lru_cache
import json
import torch

from noms_2027_scripts._placement import ConditionalFeasibility, SERVICES


class ExactFeasibility:
    def __init__(self, config_path):
        cfg = json.loads(Path(config_path).read_text())
        required = {'replicas','requests','capacities'}
        if not required <= set(cfg):
            raise ValueError('Feasibility config lacks '+str(sorted(required-set(cfg))))
        self.spec = {k:cfg[k] for k in required}
        self.helper = ConditionalFeasibility(**self.spec)
        self.head_sizes = tuple(len(self.helper.catalogs[s]) for s in SERVICES)
        if self.head_sizes != (10,15,45,28):
            raise ValueError(f'Action catalog mismatch: {self.head_sizes}')
        self._cached = lru_cache(maxsize=100000)(self._mask_tuple)
        if not self.helper._solve(0, self.helper.capacity_tuple):
            raise ValueError('No globally feasible action for this configuration')
        self.padding_action = tuple(self._first_joint())

    def _mask_tuple(self, prefix):
        return tuple(bool(v) for v in self.helper.mask(list(prefix)))

    def _first_joint(self):
        prefix=[]
        for i in range(4):
            arr=self._cached(tuple(prefix))
            if not any(arr): raise RuntimeError('No feasible suffix')
            prefix.append(arr.index(True))
        return prefix

    def masks_for_targets(self, actions):
        if actions.ndim != 2 or actions.shape[1] != 4:
            raise ValueError('Expected action labels [N,4]')
        cpu = actions.detach().cpu().numpy()
        masks=[]
        for h in range(4):
            batch=[]
            for x in cpu:
                prefix=tuple(int(v) for v in x[:h])
                m=self._cached(prefix)
                if not m[int(x[h])]:
                    raise ValueError(f'Infeasible action head={h} prefix={prefix}, action={x[h]}')
                batch.append(m)
            masks.append(torch.tensor(batch,device=actions.device,dtype=torch.bool))
        return masks

    def _masks_for_prefix(self, previous_actions, batch, device):
        if not previous_actions:
            m = self._cached(())
            return torch.tensor([m]*batch, dtype=torch.bool, device=device)
        prefix = torch.stack(previous_actions,dim=1).detach().cpu().tolist()
        masks = [self._cached(tuple(int(v) for v in p)) for p in prefix]
        return torch.tensor(masks,dtype=torch.bool,device=device)

    def teacher_forced(self, decoder, context, target_actions):
        return decoder.teacher_forced_logits(context, target_actions,
                                              masks=self.masks_for_targets(target_actions))

    @torch.no_grad()
    def greedy(self, decoder, context):
        previous=[]
        for head in decoder.heads:
            inp=decoder._head_input(context,previous)
            logits=head(inp)
            mask=self._masks_for_prefix(previous,context.shape[0],context.device)
            logits=decoder._apply_mask(logits,mask)
            previous.append(logits.argmax(dim=-1))
        joint=torch.stack(previous,dim=1)
        assert all(self.helper.check_joint([int(v) for v in x]) for x in joint.detach().cpu().tolist())
        return joint
