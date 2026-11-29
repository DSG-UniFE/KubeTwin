"""Serve v2b policy requests over KubeTwin's JSON-lines protocol."""

from __future__ import annotations

import argparse
import json
import sys
import traceback

from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import itertools
import math
import random

from noms_2027_scripts._placement import (
    SERVICES, DOMAINS, ConditionalFeasibility, catalogs_for, greedy_allocation,
    migration_count, validate_allocation,
)

COST_RATES = {'edge': .20, 'fog': .12, 'cloud': .08}
NETWORK_MS = {'edge': 0.0, 'fog': 20.0, 'cloud': 80.0}


def validate_preference(p):
    if len(p) != 3 or any(not isinstance(v, (float,int)) or isinstance(v,bool)
                            or not math.isfinite(v) or v < 0 for v in p):
        raise ValueError('Preference must be three finite nonnegative weights')
    if abs(sum(p)-1.) > 1e-6:
        raise ValueError('Preference weights must sum to 1')
    return [float(x) for x in p]


class PreferenceBehavior:
    def __init__(self, config):
        self.conf = config
        self.algorithm = 'pref_feasible'
        self.preferences = validate_preference(config['preference'])
        self.replicas = {s:int(config['replicas'][s]) for s in SERVICES}
        self.requests = {s:config['requests'][s] for s in SERVICES}
        self.capacities = {d:config['capacities'][d] for d in DOMAINS}
        self.cats = catalogs_for(self.replicas)
        self.masker = ConditionalFeasibility(self.replicas,self.requests,self.capacities)
        self.rng = random.Random(int(config['behavior_seed']))
        self.n_candidates = int(config.get('candidates',48))
        self.epsilon = float(config.get('exploration_probability',.15))
        self.temperature = float(config.get('temperature',.03))
        self.expected_step = 0
        self.previous_target = None
        if not (1<=self.n_candidates<=512 and 0<=self.epsilon<=1 and self.temperature>=0):
            raise ValueError('Invalid exploration settings')
        if not self.masker._solve(0,self.masker.capacity_tuple):
            raise ValueError('No capacity-feasible joint allocation')
        self.lookup = {s:{tuple(a[d] for d in DOMAINS):i for i,a in enumerate(self.cats[s])}
                       for s in SERVICES}

    def _sample(self):
        ids = []
        for s in SERVICES:
            mask = self.masker.mask(ids)
            valid = [i for i,v in enumerate(mask) if v]
            if not valid: raise RuntimeError('No suffix-feasible placement action')
            ids.append(self.rng.choice(valid))
        return {s:dict(self.cats[s][ids[i]]) for i,s in enumerate(SERVICES)}

    def _scores(self, a, cur, scores):
        total = sum(scores.values())
        weighted = sum(scores[s] * sum(NETWORK_MS[d]*a[s][d]/self.replicas[s]
                                         for d in DOMAINS) for s in SERVICES)/max(total,1e-9)
        # Identical relative CU logic to v2b Stage1; measured cost later uses exact dt.
        rate = sum(COST_RATES[d]*(a[s][d]*float(self.requests[s]['cpu'])/1000
                                     +a[s][d]*float(self.requests[s]['memory'])/1024)
                   for s in SERVICES for d in DOMAINS)
        proxy_cost_60s = rate / 60
        moves = migration_count(cur,a)
        features = (weighted/80., proxy_cost_60s/.012, moves/sum(self.replicas.values()))
        val = sum(w*x for w,x in zip(self.preferences,features))
        return val, {'latency_routing_proxy_ms':weighted,
                     'estimated_60s_cost_cu':proxy_cost_60s,
                     'migrations':moves,'normalized_proxy_components':list(features)}

    def infer(self, obs):
        step = int(obs['step'])
        if step != self.expected_step: raise ValueError(f'Unexpected step {step}, expected {self.expected_step}')
        cur = obs['allocation_before']
        validate_allocation(cur,self.replicas,self.requests,self.capacities)
        if self.previous_target is not None and cur != self.previous_target:
            raise ValueError('Observed placement differs from previous requested placement')
        scores = {}
        for s in SERVICES:
            st = obs['state'][s]
            if int(st['replicas'])!=self.replicas[s]: raise ValueError(f'Replicas changed for {s}')
            rps=float(st['current_rps_mean']); queue=float(st['queue_length_total'])
            if not all(math.isfinite(v) and v>=0 for v in (rps,queue)):
                raise ValueError(f'Invalid live features for {s}')
            scores[s] = self.replicas[s]*rps + .01*queue
        order = sorted(SERVICES,key=lambda s:-scores[s])
        candidates = {}
        def add(a):
            validate_allocation(a,self.replicas,self.requests,self.capacities)
            key = tuple(tuple(a[s][d] for d in DOMAINS) for s in SERVICES)
            candidates[key] = a
        add(cur)
        for order_ in [order,list(reversed(order)),list(SERVICES)]:
            for domains in [DOMAINS,tuple(reversed(DOMAINS))]:
                add(greedy_allocation(self.replicas,self.requests,self.capacities,order_,domains))
        # Guided exploration of permutations and globally feasible random sequences.
        for p in itertools.permutations(SERVICES):
            add(greedy_allocation(self.replicas,self.requests,self.capacities,p,DOMAINS))
            add(greedy_allocation(self.replicas,self.requests,self.capacities,p,tuple(reversed(DOMAINS))))
        for _ in range(self.n_candidates): add(self._sample())
        ranked = sorted(((self._scores(a,cur,scores)[0],key,a) for key,a in candidates.items()),
                        key=lambda x:(x[0],x[1]))
        explore = self.rng.random() < self.epsilon
        if explore:
            # Softmax over proxy scores; numerical stabilization matters.
            if self.temperature > 0:
                minimum=ranked[0][0]
                probs=[math.exp(-(r[0]-minimum)/self.temperature) for r in ranked]
                chosen=self.rng.choices(ranked,weights=probs,k=1)[0]
            else:
                chosen=self.rng.choice(ranked)
        else:
            chosen=ranked[0]
        action=chosen[2]
        ids=[self.lookup[s][tuple(action[s][d] for d in DOMAINS)] for s in SERVICES]
        assert self.masker.check_joint(ids)
        self.previous_target=action
        self.expected_step+=1
        _,components=self._scores(action,cur,scores)
        return {'ok':True,'step':step,'algorithm':self.algorithm,'allocation':action,
                'diagnostics':{'preference':self.preferences,'preference_label':self.conf['preference_label'],
                 'behavior_seed':self.conf['behavior_seed'],'joint_action_ids':ids,
                 'candidate_count':len(ranked),'exploration_chosen':explore,
                 'proxy_score':chosen[0],'proxy':components,'observed_load_scores':scores}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf8"))
    if config.get("algorithm") == "pref_feasible":
        policy = PreferenceBehavior(config)
        ready = {"algorithm": policy.algorithm}
    else:
        from noms_2027_scripts._learned_policy import PairedGoalSwitchingPolicy

        policy = PairedGoalSwitchingPolicy(config)
        ready = {"algorithm": policy.kind, "stage": "5.9b-closed-loop-abc"}
    print(json.dumps({"ok": True, "ready": True, **ready}), flush=True)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
            if request.get("command") == "close":
                return
            print(json.dumps(policy.infer(request), allow_nan=False), flush=True)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
            return


if __name__ == "__main__":
    main()
