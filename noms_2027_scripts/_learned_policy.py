"""Learned KubeTwin policies with decision-time preference and RTG switching."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import torch

from noms_2027_scripts._common import digest as sha256
from noms_2027_scripts._metrics import calc_cost
from noms_2027_scripts._placement import SERVICES, DOMAINS, migration_count, catalogs_for, validate_allocation

from preference_learning.feasibility import ExactFeasibility
from preference_learning.models import PreferenceBC, PreferenceDT


def validate_weights(p):
    if len(p) != 3 or any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 for v in p):
        raise ValueError('Preference must have three finite nonnegative weights')
    if abs(sum(p)-1.) > 1e-6:
        raise ValueError('Preference weights must sum to 1')
    return np.asarray(p,dtype=np.float32)


def build_state_v1(req, replicas):
    """Exactly the State-v1 order from the original KubeTwin online policy."""
    state, allocation, previous = req['state'], req['allocation_before'], req['previous_interval']
    vec=[]
    for s in SERVICES:
        v=state[s]
        if int(v['replicas'])!=int(replicas[s]):
            raise ValueError(f'Observed replica count changed for {s}')
        avg=float(v['current_rps_mean'])
        imbalance=(float(v['current_rps_max'])-float(v['current_rps_min']))/avg if abs(avg)>1e-12 else 0.0
        vec += [avg,imbalance,float(v['utilization_mean']),float(v['queue_length_total'])]
    for s in SERVICES:
        alloc=allocation[s]
        if sum(int(alloc[d]) for d in DOMAINS)!=int(replicas[s]):
            raise ValueError(f'Invalid replica total in observation for {s}')
        vec += [int(alloc['edge'])/int(replicas[s]), int(alloc['fog'])/int(replicas[s])]
    vec += [float(previous[k]) for k in ('mean_ttr_s','p95_ttr_s','p99_ttr_s','mean_queue_time_s')]
    arr=np.asarray(vec,dtype=np.float32)
    if arr.shape!=(28,) or not np.isfinite(arr).all():
        raise ValueError('Non-finite/incorrect State-v1 vector')
    return arr


def episode_goal_from_training(train_npz, weights):
    """One *achieved* joint three-objective RTG from TRAIN; never componentwise maxima.

    Prefer matching logged behavior weights; otherwise nearest logged preference.
    Among those episodes select minimum preference-weighted, train-range-scaled
    cost vector. Ties are deterministic by trajectory ID.
    """
    with np.load(train_npz,allow_pickle=False) as npz:
        required={'trajectory_ids','timesteps','preferences','returns_to_go'}
        if not required <= set(npz.files):
            raise ValueError(f'Train NPZ missing {sorted(required-set(npz.files))}')
        ids=npz['trajectory_ids'].astype(str)
        ts=npz['timesteps'].astype(int)
        prefs=np.asarray(npz['preferences'],dtype=float)
        returns=np.asarray(npz['returns_to_go'],dtype=float)
    first=np.flatnonzero(ts==0)
    if not len(first):raise ValueError('No first timestep in train NPZ')
    if len(set(ids[first]))!=len(first):raise ValueError('Duplicated training episode IDs')
    goals=returns[first]
    p=prefs[first]
    if not np.isfinite(goals).all() or not np.isfinite(p).all():raise ValueError('Bad train targets')
    distances=np.max(np.abs(p - weights.astype(float)),axis=1)
    choices=np.flatnonzero(distances<=distances.min()+1e-7)
    losses=-goals  # positive TTR seconds, cost CU, migration count
    mn=losses.min(axis=0);span=losses.max(axis=0)-mn
    scale=np.where(span>1e-12,span,1.)
    scores=np.sum(weights.astype(float)*(losses-mn)/scale,axis=1)
    best=min(choices,key=lambda k:(float(scores[k]),str(ids[first[k]])))
    return goals[best].astype(np.float64), {'source_trajectory':str(ids[first[best]]),
        'source_preference':p[best].tolist(),'weighted_normalized_loss':float(scores[best]),
        'nearest_preference_maxdiff':float(distances[best]),'train_episodes':len(first)}


class TrainingGoalSupport:
    """Only achieved vector suffix returns from the sealed TRAIN NPZ.

    A target observed on a training trajectory is not guaranteed achievable from
    another current placement. This class never claims otherwise.
    """
    def __init__(self, path):
        with np.load(path, allow_pickle=False) as data:
            self.ids=np.asarray(data['trajectory_ids']).astype(str)
            self.timesteps=np.asarray(data['timesteps'],dtype=int)
            self.preferences=np.asarray(data['preferences'],dtype=np.float64)
            self.goals=np.asarray(data['returns_to_go'],dtype=np.float64)
        n=len(self.ids)
        if self.timesteps.shape!=(n,) or self.preferences.shape!=(n,3) or self.goals.shape!=(n,3):
            raise ValueError('Malformed training goal support arrays')
        if n==0 or not np.isfinite(self.goals).all() or not np.isfinite(self.preferences).all():
            raise ValueError('Empty or non-finite training goal support')
        if np.any(self.goals>1e-6):
            raise ValueError('A training RTG has positive reward despite nonpositive vector objectives')
        if np.any(self.timesteps<0):
            raise ValueError('Negative training timesteps')

    def recorded_initial_goal(self, source_id, target):
        ix=np.flatnonzero((self.ids==str(source_id)) & (self.timesteps==0))
        if len(ix)!=1 or not np.allclose(self.goals[ix[0]],target,rtol=0,atol=1e-6):
            raise ValueError('Goal override is not an observed initial train RTG')
        return self.goals[ix[0]].copy()

    def choose_suffix(self, step, preference, requested):
        ix=np.flatnonzero(self.timesteps==int(step))
        if not len(ix):
            raise ValueError(f'No achieved TRAIN suffix RTG available at timestep {step}')
        prefs=self.preferences[ix]
        nearest=np.max(np.abs(prefs-preference.astype(float)),axis=1)
        ix=ix[nearest<=nearest.min()+1e-7]
        goals=self.goals[ix]
        # The proposal requested by the controller is projected to the domain
        # of nonpositive rewards FOR RANKING ONLY. The emitted vector is an
        # entire achieved training suffix (not componentwise clipping).
        proposal=np.minimum(np.asarray(requested,dtype=np.float64),0.)
        # Use train-only dispersion to avoid latency/cost/migration scale bias.
        all_goals=self.goals[self.timesteps==int(step)]
        scale=np.maximum(np.ptp(all_goals,axis=0),np.array([1e-3,1e-3,1.0]))
        distances=np.sum(np.abs(goals-proposal)/scale,axis=1)
        best=min(range(len(ix)),key=lambda k:(float(distances[k]),str(self.ids[ix[k]])))
        idx=int(ix[best])
        return self.goals[idx].copy(), {
            'source_trajectory':str(self.ids[idx]),'source_timestep':int(self.timesteps[idx]),
            'nearest_preference_maxdiff':float(np.max(np.abs(self.preferences[idx]-preference.astype(float)))),
            'scaled_distance_to_requested':float(distances[best]),
            'joint_vector_observed_in_train':True,
        }


class LearnedOnlinePolicy:
    def __init__(self, config):
        self.config=config
        self.kind=config['algorithm']
        if self.kind not in ('bc','goal_bc','dt'):
            raise ValueError('algorithm must be bc, goal_bc or dt')
        self.preference=validate_weights(config['preference'])
        self.device=torch.device('cuda' if config.get('device','cpu')=='auto' and torch.cuda.is_available()
                                 else ('cpu' if config.get('device','cpu')=='auto' else config.get('device','cpu')))
        if self.device.type=='cuda' and not torch.cuda.is_available():raise ValueError('CUDA unavailable')
        self.train_npz=Path(config['train_npz'])
        self.checkpoint=Path(config['checkpoint'])
        # weights_only excludes arbitrary Python object unpickling; checkpoints are local trusted artifacts.
        payload=torch.load(self.checkpoint,map_location='cpu',weights_only=True)
        expected_algo = 'preference_dt_stage52' if self.kind=='dt' else 'preference_bc_stage52'
        if payload['algorithm']!=expected_algo:
            raise ValueError(f'Checkpoint algorithm mismatch: {payload["algorithm"]} != {expected_algo}')
        if self.kind!='dt' and bool(payload['hyperparameters']['bc_use_rtg']) != (self.kind=='goal_bc'):
            raise ValueError('Goal-BC/BC RTG-conditioning mismatch')
        self.spec=payload['feasibility_spec']
        if self.spec != config['feasibility_spec']:
            raise ValueError('Runtime feasibility differs from training feasibility')
        if sha256(self.train_npz)!=payload['dataset_sha256']['train']:
            raise ValueError('Train NPZ checksum differs from checkpoint training data')
        self.scaler=payload['train_fitted_scaler']
        if not isinstance(self.scaler,dict):raise ValueError('Checkpoint missing train-only scaler')
        self.mean=np.asarray(self.scaler['state_mean'],dtype=np.float64)
        self.scale=np.asarray(self.scaler['state_scale'],dtype=np.float64)
        self.rtg_mean=np.asarray(self.scaler['rtg_mean'],dtype=np.float64)
        self.rtg_scale=np.asarray(self.scaler['rtg_scale'],dtype=np.float64)
        for a,shape in ((self.mean,(28,)),(self.scale,(28,)),(self.rtg_mean,(3,)),(self.rtg_scale,(3,))):
            if a.shape!=shape or not np.isfinite(a).all():raise ValueError('Invalid train-fitted scaler')
        if np.any(self.scale<=0) or np.any(self.rtg_scale<=0):raise ValueError('Invalid scaler divisor')
        self.masker=ExactFeasibility(config['feasibility_config'])
        if self.masker.spec!=self.spec:raise ValueError('Feasibility config does not match checkpoint')
        self.catalogs=catalogs_for(self.spec['replicas'])
        self.replicas=self.spec['replicas']
        self.cost_spec=config['cost_spec']
        # The cost formula and coefficients must match the v2b dataset generator.
        if self.cost_spec['requests']!=self.spec['requests'] or self.cost_spec['capacities']!=self.spec['capacities']:
            raise ValueError('Cost accounting config does not match trained resources/capacities')
        if set(self.cost_spec['rates'])!=set(DOMAINS):raise ValueError('Missing cost rates')
        hp=payload['hyperparameters']
        if self.kind=='dt':
            self.model=PreferenceDT(self.masker,context_len=int(hp['context_len']),hidden=int(hp['hidden']),
                         n_layer=int(hp['n_layer']),n_head=int(hp['n_head']),dropout=float(hp['dropout']))
        else:
            self.model=PreferenceBC(self.masker,hidden=int(hp['hidden']),dropout=float(hp['dropout']),
                                    condition_rtg=(self.kind=='goal_bc'))
        self.model.load_state_dict(payload['state_dict'],strict=True)
        self.model=self.model.to(self.device).eval()
        self.context_len=int(hp['context_len'])
        self.expected_step=0; self.previous_target=None;self.previous_migrations=None
        self.last_time=None
        self.history_states=[];self.history_prefs=[];self.history_rtgs=[];self.history_actions=[];self.history_times=[]
        self.desired_rtg,self.goal_metadata=episode_goal_from_training(self.train_npz,self.preference)
        self.support=TrainingGoalSupport(self.train_npz)
        self.goal_protocol=config.get('goal_protocol','support_reanchor_v1')
        if self.goal_protocol not in ('support_reanchor_v1','legacy'):
            raise ValueError('Unknown goal protocol')
        # Explicit override is diagnostics-only: must be a complete, observed
        # first-step joint RTG from the TRAIN set. No arbitrary synthetic goals.
        if 'goal_vector_override' in config:
            origin=config.get('goal_vector_override_source_training_trajectory')
            if not origin:raise ValueError('Goal override needs observed TRAIN source')
            target=np.asarray(config['goal_vector_override'],dtype=np.float64)
            if target.shape!=(3,) or not np.isfinite(target).all():
                raise ValueError('Bad goal override vector')
            self.desired_rtg=self.support.recorded_initial_goal(origin,target)
            self.goal_metadata={'source_trajectory':str(origin),'nearest_preference_maxdiff':None,
                                'diagnostic_goal_override':True}
        self.remaining=self.desired_rtg.copy()
        self.cumulative_observed_reward=np.zeros(3,dtype=np.float64)
        self.goal_reanchor_events=[]

    def _previous_reward(self, request, current_time):
        if self.last_time is None:return None
        elapsed=current_time-self.last_time
        if not math.isfinite(elapsed) or elapsed<=0:raise ValueError('Invalid decision interval duration')
        previous_ttr=float(request['previous_interval']['mean_ttr_s'])
        if not math.isfinite(previous_ttr) or previous_ttr<0:raise ValueError('Invalid previous measured latency')
        cost=calc_cost(self.previous_target,self.cost_spec,elapsed,1000.,1024.)['cost_cu']
        return np.array([-previous_ttr,-cost,-int(self.previous_migrations)],dtype=np.float64)

    @torch.no_grad()
    def infer(self, request):
        step=int(request['step'])
        if step!=self.expected_step:raise ValueError(f'Unexpected step: {step}, expected {self.expected_step}')
        t=float(request['simulation_time_s'])
        if not math.isfinite(t):raise ValueError('Invalid simulation time')
        allocation=request['allocation_before']
        validate_allocation(allocation,self.spec['replicas'],self.spec['requests'],self.spec['capacities'])
        if self.previous_target is not None and allocation!=self.previous_target:
            raise ValueError('Observed allocation differs from previous learned action')
        raw=build_state_v1(request,self.replicas)
        norm=((raw.astype(float)-self.mean)/self.scale).astype(np.float32)
        if not np.isfinite(norm).all():raise ValueError('Nonfinite normalized state')
        prior_reward=self._previous_reward(request,t)
        if prior_reward is not None:
            self.cumulative_observed_reward+=prior_reward
            # Raw residual is the exact causal arithmetic target. The model
            # never sees future test/validation outcomes.
            raw_remaining=self.remaining-prior_reward
        else:
            raw_remaining=self.remaining.copy()
        exceed=np.maximum(raw_remaining,0.)
        exceeded_components=[name for name,value in zip(('latency','cost','migrations'),exceed) if value>1e-8]
        reanchor=None
        if exceeded_components and self.goal_protocol=='support_reanchor_v1':
            self.remaining,reanchor=self.support.choose_suffix(step,self.preference,raw_remaining)
            reanchor={'trigger_components':exceeded_components,'raw_positive_excess':exceed.tolist(),**reanchor}
            self.goal_reanchor_events.append({'step':step,**reanchor})
        else:
            self.remaining=raw_remaining
        normalized_rtg=((self.remaining-self.rtg_mean)/self.rtg_scale).astype(np.float32)
        if not np.isfinite(normalized_rtg).all():raise ValueError('Nonfinite normalized desired RTG')
        st=torch.tensor(norm[None],device=self.device,dtype=torch.float32)
        pref=torch.tensor(self.preference[None],device=self.device,dtype=torch.float32)
        rtg=torch.tensor(normalized_rtg[None],device=self.device,dtype=torch.float32)
        if self.kind=='bc':action_ids=self.model.act(st,pref)[0].tolist()
        elif self.kind=='goal_bc':action_ids=self.model.act(st,pref,rtg)[0].tolist()
        else:
            self.history_states.append(norm)
            self.history_prefs.append(self.preference.copy())
            self.history_rtgs.append(normalized_rtg)
            self.history_times.append(step)
            # State_t hidden token never attends to its placeholder Action_t token.
            n=min(self.context_len,len(self.history_states))
            history=(self.history_actions[-(n-1):] if n>1 else []) + [list(self.masker.padding_action)]
            ids_tensor=torch.tensor(np.asarray(history),dtype=torch.long,device=self.device)[None]
            state_tensor=torch.tensor(np.asarray(self.history_states[-n:]),dtype=torch.float32,device=self.device)[None]
            pref_tensor=torch.tensor(np.asarray(self.history_prefs[-n:]),dtype=torch.float32,device=self.device)[None]
            rtg_tensor=torch.tensor(np.asarray(self.history_rtgs[-n:]),dtype=torch.float32,device=self.device)[None]
            time_tensor=torch.tensor(np.asarray(self.history_times[-n:]),dtype=torch.long,device=self.device)[None]
            attn=torch.ones((1,n),dtype=torch.long,device=self.device)
            action_ids=self.model.act(state_tensor,pref_tensor,ids_tensor,rtg_tensor,time_tensor,attn)[0].tolist()
            self.history_actions.append([int(x) for x in action_ids])
        action_ids=[int(x) for x in action_ids]
        if not self.masker.helper.check_joint(action_ids):raise RuntimeError('Model returned infeasible placement')
        chosen={s:dict(self.catalogs[s][action_ids[i]]) for i,s in enumerate(SERVICES)}
        migrations=migration_count(allocation,chosen)
        self.previous_target=chosen
        self.previous_migrations=migrations
        self.last_time=t
        self.expected_step+=1
        return {'ok':True,'step':step,'algorithm':self.kind,'allocation':chosen,
                'diagnostics':{'preference':self.preference.tolist(),'joint_action_ids':action_ids,
                'initial_goal_rtg':self.desired_rtg.tolist(),
                'remaining_goal_rtg_before_action':self.remaining.tolist(),
                'raw_remaining_goal_rtg_before_reanchor':raw_remaining.tolist(),
                'raw_positive_excess':exceed.tolist(),
                'goal_reanchor':reanchor,
                'goal_reanchor_event_count':len(self.goal_reanchor_events),
                'goal_protocol':self.goal_protocol,
                'goal_source_is_achieved_train_suffix':bool(step==0 or reanchor is not None),
                'goal_componentwise_nonpositive':bool(np.all(self.remaining<=1e-8)),
                'goal_current_state_reachability_guaranteed':False,
                'cumulative_observed_reward':self.cumulative_observed_reward.tolist(),
                'previous_observed_reward':prior_reward.tolist() if prior_reward is not None else None,
                'goal_source_training_trajectory':self.goal_metadata['source_trajectory'],
                'goal_nearest_preference_maxdiff':self.goal_metadata['nearest_preference_maxdiff'],
                'predicted_migrations':migrations,
                'max_abs_normalized_state':float(np.abs(norm).max())}}


PREF_LABELS = ('latency', 'cost', 'balanced', 'ood_lc', 'ood_cm')


def prefer_achieved_training_suffix(support, step: int, weights: np.ndarray):
    """Select an entire observed TRAIN RTG suffix using a normalized weighted loss.

    Matches episode_goal_from_training's preference-nearest-first and deterministic
    scalarized ranking, but uses achieved suffixes for the *remaining* horizon.
    Training-only objective span prevents unit dominance, without mixing RTG
    components from different trajectories.
    """
    idx_all = np.flatnonzero(support.timesteps == int(step))
    if not len(idx_all):
        raise ValueError(f'No TRAIN RTG suffix at decision step {step}')
    observed = support.goals[idx_all].astype(np.float64)
    prefs = support.preferences[idx_all].astype(np.float64)
    if observed.ndim != 2 or observed.shape[1] != 3 or not np.isfinite(observed).all():
        raise ValueError('Malformed training suffix RTGs')
    if np.any(observed > 1e-6):
        raise ValueError('Training suffix has a positive reward component')
    distances = np.max(np.abs(prefs - weights.astype(np.float64)), axis=1)
    min_dist = float(distances.min())
    candidate_local = np.flatnonzero(distances <= min_dist + 1e-7)
    # Normalize using all TRAIN achieved suffix outcomes at this step, not only
    # candidates from the target preference (which could have a tiny span).
    losses = -observed
    spread = np.ptp(losses, axis=0)
    scale = np.where(spread > 1e-12, spread, 1.0)
    scores = np.sum(weights.astype(np.float64) * ((losses - losses.min(axis=0)) / scale), axis=1)
    local = min(candidate_local, key=lambda i: (float(scores[i]), str(support.ids[idx_all[i]])))
    global_i = int(idx_all[local])
    goal = support.goals[global_i].copy()
    if goal.shape != (3,) or not np.isfinite(goal).all():
        raise ValueError('Invalid selected goal')
    return goal, {
        'source_trajectory': str(support.ids[global_i]),
        'source_timestep': int(support.timesteps[global_i]),
        'source_preference': support.preferences[global_i].tolist(),
        'nearest_preference_maxdiff': min_dist,
        'weighted_normalized_loss': float(scores[local]),
        'train_suffix_candidates': int(len(candidate_local)),
        'train_suffix_total_at_step': int(len(idx_all)),
        'joint_vector_observed_in_train': True,
        'reachability_from_current_state_guaranteed': False,
    }


def parse_switches(config):
    switches = {}
    for raw in config.get('preference_switch_schedule', []):
        step = int(raw['step'])
        if step < 1:
            raise ValueError('Schedule changes must occur after step 0')
        if step in switches:
            raise ValueError(f'Duplicate preference switch at step {step}')
        label = str(raw['preference_label'])
        if label not in PREF_LABELS:
            raise ValueError(f'Unknown preference label: {label}')
        pref = validate_weights(raw['preference'])
        switches[step] = (label, pref)
    return switches


class SwitchingOnlinePolicy(LearnedOnlinePolicy):
    """Extend only the runtime goal/preference state, preserving model inference."""

    def __init__(self, config):
        super().__init__(config)
        self.switches = parse_switches(config)
        self.active_preference_label = str(config.get('preference_label', 'initial'))
        self.initial_episode_goal = self.desired_rtg.copy()
        self.active_goal_source_step = 0
        self.preference_switch_events = []
        # Current worker implementation expects the fixed Stage 5.3.1 goal
        # protocol. The intervention modifies its *inputs*, not its mechanics.
        if self.goal_protocol != 'support_reanchor_v1':
            raise ValueError('Stage 5.6 requires support_reanchor_v1')

    def infer(self, request):
        step = int(request['step'])
        event = None
        if step in self.switches:
            if step != self.expected_step:
                raise ValueError(f'Unexpected step {step}, expected {self.expected_step}')
            label, new_weights = self.switches[step]
            old_label = self.active_preference_label
            old_preference = self.preference.copy()
            old_remaining = self.remaining.copy()
            now = float(request['simulation_time_s'])
            if not math.isfinite(now):
                raise ValueError('Invalid simulation time')
            # The base worker subtracts the previous interval's observed reward
            # before constructing RTG_t. Compensate *once* so that it will see
            # exactly the new TRAIN suffix RTG_t, rather than G_t - r_(t-1).
            prev_reward = self._previous_reward(request, now)
            if prev_reward is None:
                raise RuntimeError('Cannot switch without a prior completed interval')
            goal, meta = prefer_achieved_training_suffix(self.support, step, new_weights)
            self.preference = new_weights.copy()
            self.active_preference_label = label
            self.desired_rtg = goal.copy()       # new goal for the residual horizon
            self.remaining = goal + prev_reward  # base infer subtracts prev_reward
            self.goal_metadata = {
                'source_trajectory': meta['source_trajectory'],
                'nearest_preference_maxdiff': meta['nearest_preference_maxdiff'],
                'diagnostic_goal_override': False,
            }
            self.active_goal_source_step = step
            event = {
                'step': step, 'simulation_time_s': now,
                'old_preference_label': old_label,
                'new_preference_label': label,
                'old_preference': old_preference.tolist(),
                'new_preference': new_weights.tolist(),
                'old_remaining_rtg_before_reward': old_remaining.tolist(),
                'previous_interval_reward': prev_reward.tolist(),
                'new_achieved_train_suffix_rtg': goal.tolist(),
                'goal_selection': meta,
            }
        result = super().infer(request)
        d = result['diagnostics']
        if event is not None:
            # Validate that the base worker saw precisely the selected suffix.
            expected = np.asarray(event['new_achieved_train_suffix_rtg'])
            observed = np.asarray(d['remaining_goal_rtg_before_action'])
            if not np.allclose(observed, expected, atol=1e-7, rtol=0):
                raise AssertionError('Switch goal differs from selected TRAIN suffix')
            if d['goal_reanchor'] is not None:
                raise AssertionError('Switch triggered an immediate unintended RTG reanchor')
            self.preference_switch_events.append(event)
            d['goal_source_is_achieved_train_suffix'] = True
        d['stage56_exploratory_preference_switch'] = True
        d['active_preference_label'] = self.active_preference_label
        d['active_goal_source_timestep'] = self.active_goal_source_step
        d['episode_initial_goal_rtg'] = self.initial_episode_goal.tolist()
        d['switch_event'] = event
        d['preference_switch_event_count'] = len(self.preference_switch_events)
        return result


class PairedGoalSwitchingPolicy(SwitchingOnlinePolicy):
    def __init__(self, config):
        super().__init__(config)
        common = Path(config['stage59b_common_train_npz'])
        expected = str(config['stage59b_common_train_sha256'])
        if not common.is_file() or sha256(common) != expected:
            raise RuntimeError('Shared A_original goal-support NPZ is missing or altered')
        if config['goal_protocol'] != 'support_reanchor_v1':
            raise ValueError('Stage 5.9b requires support_reanchor_v1')
        if any(key in config for key in ('goal_vector_override', 'goal_vector_override_source_training_trajectory')):
            raise ValueError('Stage 5.9b does not use synthetic/diagnostic goal overrides')
        # The parent has already verified checkpoint <-> OWN train NPZ SHA-256.
        # Change only train-derived *goal selection* to use the same A support.
        self.support = TrainingGoalSupport(common)
        self.desired_rtg, self.goal_metadata = episode_goal_from_training(common, self.preference)
        self.remaining = self.desired_rtg.copy()
        self.initial_episode_goal = self.desired_rtg.copy()
        self.active_goal_source_step = 0
        self.common_goal_sha = expected
        self.case = str(config['stage59b_case'])

    def infer(self, request):
        response = super().infer(request)
        diagnostics = response['diagnostics']
        diagnostics['stage59b_closed_loop_abc'] = True
        diagnostics['stage59b_case'] = self.case
        diagnostics['stage59b_common_train_sha256'] = self.common_goal_sha
        return response
