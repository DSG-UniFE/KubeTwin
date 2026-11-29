"""Screen A/B/C policy responses to preference and goal inputs at fixed states."""

from __future__ import annotations

import collections
import csv
import json
import math
from pathlib import Path

import numpy as np

from noms_2027_scripts._common import digest as sha256, read_json

DATASETS = ('A_original', 'B_scaled', 'C_diversified')
MODELS = ('preference_bc', 'goal_bc', 'dt_context5', 'dt_context1')
SEEDS = (42, 123, 777)
ARMS = ('baseline', 'diversified')
STYLES = ('edge_heavy', 'cloud_heavy')
SCENARIOS = ('cost_to_latency', 'latency_to_cost')
CONDITIONS = ('hold', 'switch', 'preference_only', 'goal_only')
PREFS = {'latency':np.asarray([.90,.05,.05]), 'cost':np.asarray([.05,.90,.05])}
STEP = 2


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + '\n', encoding='utf8')


def goals_at_step(train_npz, step=STEP):
    with np.load(train_npz, allow_pickle=False) as data:
        ts = np.asarray(data['timesteps'], dtype=np.int64)
        ids = np.asarray(data['trajectory_ids']).astype(str)
        prefs = np.asarray(data['preferences'], dtype=np.float64)
        goals = np.asarray(data['returns_to_go'], dtype=np.float64)
    if ts.shape != (len(ids),) or prefs.shape != (len(ids), 3) or goals.shape != (len(ids), 3):
        raise ValueError('Malformed training goal support')
    indices = np.flatnonzero(ts == step)
    if not len(indices) or not np.isfinite(goals[indices]).all():
        raise ValueError(f'No finite training goals for step {step}')
    if np.any(goals[indices] > 1e-5):
        raise ValueError('Training goals have positive reward components')
    return ids[indices], prefs[indices], goals[indices]


def select_achieved_suffix(ids, prefs, goals, weights):
    """Exact Stage 5.6 preference-nearest + weighted-normalized-loss selection."""
    w = np.asarray(weights, dtype=np.float64)
    d = np.max(np.abs(prefs - w), axis=1)
    nearest = np.flatnonzero(d <= float(d.min()) + 1e-7)
    losses = -goals
    span = np.ptp(losses, axis=0)
    scale = np.where(span > 1e-12, span, 1.0)
    scores = np.sum(w * ((losses - losses.min(axis=0)) / scale), axis=1)
    chosen = min(nearest, key=lambda k: (float(scores[k]), str(ids[k])))
    return np.asarray(goals[chosen], dtype=np.float64).copy(), {
        'source_trajectory': str(ids[chosen]),
        'source_preference': prefs[chosen].tolist(),
        'nearest_preference_maxdiff': float(d[chosen]),
        'weighted_normalized_loss': float(scores[chosen]),
        'training_suffix_candidates': int(len(nearest)),
    }


def read_context(stage56_dir, source_model, scenario):
    tid = f'v2b56_{source_model}_{scenario}_b0000'
    path = Path(stage56_dir) / 'runs' / tid / tid / 'placement_controller' / 'policy_inference.jsonl'
    if not path.is_file():
        raise FileNotFoundError(path)
    events = [json.loads(line) for line in path.read_text(encoding='utf8').splitlines() if line.strip()]
    if len(events) != 5:
        raise ValueError(f'{path}: expected five logged decisions')
    for i, event in enumerate(events):
        if int(event['request']['step']) != i or not event['response'].get('ok'):
            raise ValueError(f'{path}: malformed event at step {i}')
    for i in range(1, 3):
        if events[i]['request']['allocation_before'] != events[i-1]['response']['allocation']:
            raise ValueError(f'{path}: historical allocation chain broken at step {i}')
    switch = events[STEP]['response']['diagnostics'].get('switch_event')
    if not switch or int(switch['step']) != STEP:
        raise ValueError(f'{path}: missing step-2 switch')
    old = np.asarray(switch['old_preference'], dtype=np.float64)
    new = np.asarray(switch['new_preference'], dtype=np.float64)
    if old.shape != (3,) or new.shape != (3,) or not np.allclose(old.sum(), 1, atol=1e-5) or not np.allclose(new.sum(), 1, atol=1e-5):
        raise ValueError('Malformed logged preference switch')
    for i in (0, 1):
        observed = np.asarray(events[i]['response']['diagnostics']['preference'], dtype=np.float64)
        if not np.allclose(observed, old, atol=1e-6):
            raise ValueError('Historical prefix preference differs from before-switch vector')
    return dict(events=events, path=path, sha256=sha256(path), source_model=source_model,
                scenario=scenario, old=old, new=new, tid=tid)


def model_and_scaler(checkpoint, masker, device):
    import torch
    from noms_2027_scripts._learned_policy import PreferenceBC, PreferenceDT
    payload = torch.load(checkpoint, map_location='cpu', weights_only=True)
    hp = payload['hyperparameters']
    model_name = checkpoint.parent.name
    if payload['feasibility_spec'] != masker.spec:
        raise ValueError(f'Feasibility mismatch in {checkpoint}')
    if model_name == 'preference_bc':
        if payload['algorithm'] != 'preference_bc_stage52' or hp['bc_use_rtg']:
            raise ValueError('Preference-BC metadata mismatch')
        model = PreferenceBC(masker, hidden=hp['hidden'], dropout=hp['dropout'], condition_rtg=False)
    elif model_name == 'goal_bc':
        if payload['algorithm'] != 'preference_bc_stage52' or not hp['bc_use_rtg']:
            raise ValueError('Goal-BC metadata mismatch')
        model = PreferenceBC(masker, hidden=hp['hidden'], dropout=hp['dropout'], condition_rtg=True)
    elif model_name in ('dt_context1', 'dt_context5'):
        length = 1 if model_name == 'dt_context1' else 5
        if payload['algorithm'] != 'preference_dt_stage52' or int(hp['context_len']) != length:
            raise ValueError('DT metadata mismatch')
        model = PreferenceDT(masker, context_len=length, hidden=hp['hidden'],
                             n_layer=hp['n_layer'], n_head=hp['n_head'], dropout=hp['dropout'])
    else:
        raise ValueError(model_name)
    model.load_state_dict(payload['state_dict'], strict=True)
    model = model.to(device).eval()
    if payload['train_fitted_scaler'] is None:
        raise ValueError('Checkpoint missing train-only scaler')
    sc = payload['train_fitted_scaler']
    for name, size in [('state_mean', 28), ('state_scale', 28), ('rtg_mean', 3), ('rtg_scale', 3)]:
        arr = np.asarray(sc[name], dtype=np.float64)
        if arr.shape != (size,) or not np.isfinite(arr).all():
            raise ValueError(f'Bad scaler field {name}')
        if name.endswith('_scale') and not np.all(arr > 0):
            raise ValueError('Nonpositive scaler component')
    return model, sc, payload


def make_inputs(ctx, goal, active_pref, scaler, replicas, context_len, masker, device):
    import torch
    from noms_2027_scripts._learned_policy import build_state_v1
    events = ctx['events']
    prefix = events[:STEP + 1]
    mean = np.asarray(scaler['state_mean'], dtype=np.float64)
    scale = np.asarray(scaler['state_scale'], dtype=np.float64)
    gm = np.asarray(scaler['rtg_mean'], dtype=np.float64)
    gs = np.asarray(scaler['rtg_scale'], dtype=np.float64)
    raw_states = np.stack([build_state_v1(e['request'], replicas) for e in prefix]).astype(np.float64)
    norm_states = ((raw_states - mean) / scale).astype(np.float32)
    if not np.isfinite(norm_states).all():
        raise ValueError('Nonfinite normalized state')
    prefs = np.stack([ctx['old'], ctx['old'], active_pref]).astype(np.float32)
    goals_raw = np.stack([
        np.asarray(events[i]['response']['diagnostics']['remaining_goal_rtg_before_action'], dtype=np.float64)
        for i in range(STEP)] + [np.asarray(goal, dtype=np.float64)])
    norm_goals = ((goals_raw - gm) / gs).astype(np.float32)
    actions = [list(map(int, events[i]['response']['diagnostics']['joint_action_ids'])) for i in range(STEP)]
    actions.append(list(masker.padding_action))
    l = min(context_len, STEP+1)
    inputs = dict(states=torch.tensor(norm_states[-l:][None], device=device),
                  prefs=torch.tensor(prefs[-l:][None], device=device),
                  rtgs=torch.tensor(norm_goals[-l:][None], device=device),
                  actions=torch.tensor(np.asarray(actions[-l:]), dtype=torch.long, device=device)[None],
                  timesteps=torch.tensor(np.arange(STEP+1)[-l:][None], device=device, dtype=torch.long),
                  attn=torch.ones((1, l), device=device, dtype=torch.long))
    return inputs


def predict(model, model_name, inputs, masker):
    """Check recorded greedy prediction; record masked head distributions on its own prefix."""
    import torch
    with torch.no_grad():
        if model_name == 'preference_bc':
            context = model._encode_pref(inputs['states'][:, -1], inputs['prefs'][:, -1])
            predicted = model.act(inputs['states'][:, -1], inputs['prefs'][:, -1])
        elif model_name == 'goal_bc':
            context = model._encode_pref(inputs['states'][:, -1], inputs['prefs'][:, -1], inputs['rtgs'][:, -1])
            predicted = model.act(inputs['states'][:, -1], inputs['prefs'][:, -1], inputs['rtgs'][:, -1])
        else:
            history = model._encode_pref(inputs['states'], inputs['prefs'], inputs['actions'],
                                         inputs['rtgs'], inputs['timesteps'], inputs['attn'])
            context = history[:, -1, :]
            predicted = model.act(inputs['states'], inputs['prefs'], inputs['actions'],
                                  inputs['rtgs'], inputs['timesteps'], inputs['attn'])
        chosen = tuple(int(v) for v in predicted[0].tolist())
        heads, previous = [], []
        for head_index, head in enumerate(model.decoder.heads):
            raw_logits = head(model.decoder._head_input(context, previous))
            valid = masker._masks_for_prefix(previous, 1, context.device)
            masked = model.decoder._apply_mask(raw_logits, valid)
            action = int(masked.argmax(dim=-1)[0].item())
            if action != chosen[head_index]:
                raise AssertionError(f'Instrumented score differs from original greedy output, head {head_index}')
            probs = torch.softmax(masked.float(), dim=-1)[0].cpu().numpy().astype(np.float64)
            mask = valid[0].cpu().numpy().astype(bool)
            if abs(float(probs.sum()) - 1) > 1e-5 or not np.isfinite(probs).all() or np.any(probs[~mask] > 1e-7):
                raise AssertionError('Invalid masked probability distribution')
            order = np.argsort(-probs, kind='stable')
            runner_up = int(order[1]) if int(mask.sum()) > 1 else -1
            feasible_logits = masked[0].detach().cpu().numpy().astype(np.float64)[mask]
            gap = float(feasible_logits.max() - np.partition(feasible_logits, -2)[-2]) if len(feasible_logits) > 1 else None
            heads.append(dict(head_index=head_index, mask=mask, probs=probs,
                              action_id=action, chosen_probability=float(probs[action]),
                              runner_up_action_id=runner_up,
                              runner_up_probability=float(probs[runner_up]) if runner_up >= 0 else None,
                              top_margin=gap,
                              entropy=float(-sum(x*math.log(x) for x in probs if x > 0))))
            previous.append(masked.argmax(dim=-1))
    return chosen, heads


def compare_heads(ref, other, first_difference=-1):
    """TV is interpreted only while earlier autoregressive action prefixes match.

    At the first divergent head, both heads see the same prefix; later heads
    are conditioned on DIFFERENT previous actions and must not be directly
    compared even if their feasibility masks happen to coincide.
    """
    result = []
    for a, b in zip(ref, other):
        idx = int(a['head_index'])
        prefix_equal = first_difference == -1 or idx <= first_difference
        mask_equal = bool(np.array_equal(a['mask'], b['mask']))
        comparable = prefix_equal and mask_equal
        tv = float(0.5*np.abs(a['probs'] - b['probs']).sum()) if comparable else None
        result.append(dict(head_index=idx, prefix_equal=prefix_equal,
                           mask_equal=mask_equal, score_comparable=comparable,
                           same_action=a['action_id']==b['action_id'],
                           total_variation=tv,
                           delta_chosen_probability=(float(b['probs'][a['action_id']]-a['probs'][a['action_id']]) if comparable else None)))
    return result


def csv_output(path, rows, fieldnames):
    with path.open('w', newline='', encoding='utf8') as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def source_npz_lookup(npz_path):
    with np.load(npz_path, allow_pickle=False) as d:
        tid = d['trajectory_ids'].astype(str)
        steps = d['timesteps'].astype(int)
        state = d['states'].astype(np.float32)
        rtg = d['returns_to_go'].astype(np.float64)
        pref = d['preferences'].astype(np.float64)
        action = d['actions'].astype(int)
        reward = d['rewards'].astype(np.float64)
    result = collections.defaultdict(list)
    for i, key in enumerate(tid):
        result[key].append((int(steps[i]), state[i], rtg[i], pref[i], action[i], reward[i]))
    return result



def reanchor_achieved_a_suffix(support, step, preference, raw_remaining):
    """Mirror TrainingGoalSupport.choose_suffix from noms_2027_scripts._learned_policy."""
    ids,prefs,goals=support
    distances=np.max(np.abs(prefs-np.asarray(preference,dtype=np.float64)),axis=1)
    nearest=np.flatnonzero(distances<=float(distances.min())+1e-7)
    proposal=np.minimum(np.asarray(raw_remaining,dtype=np.float64),0.)
    scale=np.maximum(np.ptp(goals,axis=0),np.asarray([1e-3,1e-3,1.0]))
    scores=np.sum(np.abs(goals[nearest]-proposal)/scale,axis=1)
    chosen=min(range(len(nearest)),key=lambda k:(float(scores[k]),str(ids[nearest[k]])))
    k=int(nearest[chosen])
    if np.any(goals[k]>1e-8):raise ValueError('Reanchored A suffix is not a nonpositive vector')
    return goals[k].copy(), str(ids[k])

def add_stage510a_contexts(base, dataset_root, arms, styles, blocks, replica):
    """Build *recorded* step-2 contexts with causal, common-A goal prefixes.

    Stage 5.10a logged fixed preferences, but not deployment RTG targets.
    Initialize a common achieved whole-vector G_0 from training A and subtract
    only previously realized rewards before the current action. This prevents
    using hindsight achieved RTGs of the B/C training source episodes.
    """
    from noms_2027_scripts._learned_policy import build_state_v1
    plan = read_json(base / 'stage510a_plan.json')
    if plan.get('schema') != 'stage510a-initial-state-diversification-v1':
        raise ValueError('Stage 5.10a plan has unexpected schema')
    if any(int(block) not in plan['blocks'] for block in blocks):
        raise ValueError('Requested Stage 5.10a block is absent in plan')
    zero_support=goals_at_step(dataset_root/'A_original'/'train.npz',step=0)
    first_support=goals_at_step(dataset_root/'A_original'/'train.npz',step=1)
    lookups = {'baseline':source_npz_lookup(dataset_root/'B_scaled'/'train.npz'),
               'diversified':source_npz_lookup(dataset_root/'C_diversified'/'train.npz')}
    contexts=[]
    for arm in arms:
        for block in blocks:
            for style in styles:
                for label in ('cost', 'latency'):
                    tid = f'v2b51_pref_{label}_r{replica}_b{block:04d}'
                    log = (base/'suites'/arm/f'b{block:04d}_{style}'/'runs'/tid/tid/
                           'placement_controller'/'policy_inference.jsonl')
                    if not log.is_file():
                        raise FileNotFoundError(log)
                    events=[json.loads(ln) for ln in log.read_text().splitlines() if ln.strip()]
                    if len(events)!=5:
                        raise ValueError(f'{log}: expected five logged decisions')
                    key=f'stage510a_{arm}:block{block:04d}:{style}:{tid}'
                    if key not in lookups[arm]:
                        raise ValueError(f'Missing Stage 5.10b source episode {key}')
                    samples=sorted(lookups[arm][key], key=lambda x:x[0])
                    if [x[0] for x in samples] != list(range(5)):
                        raise ValueError(f'{key}: nonsequential or incomplete episode')
                    initial_goal,initial_info=select_achieved_suffix(*zero_support,PREFS[label])
                    remaining=initial_goal.copy()
                    reanchors=[]
                    for i,event in enumerate(events):
                        request, response=event['request'],event['response']
                        if int(request['step'])!=i or not response.get('ok') or response['step']!=i:
                            raise ValueError(f'{log}: malformed step {i}')
                        if i>0 and request['allocation_before'] != events[i-1]['response']['allocation']:
                            raise ValueError(f'{log}: broken placement history step {i}')
                        weights=np.asarray(response['diagnostics']['preference'],dtype=np.float64)
                        if not np.allclose(weights, PREFS[label],atol=1e-6):
                            raise ValueError(f'{log}: incorrect behavior preference')
                        if not np.allclose(samples[i][3],PREFS[label],atol=1e-6):
                            raise ValueError(f'{key}: NPZ preference differs from behavior log')
                        if list(map(int,response['diagnostics']['joint_action_ids'])) != samples[i][4].tolist():
                            raise ValueError(f'{key}: NPZ actions disagree with source log')
                        if i<=STEP:
                            state=build_state_v1(request,{s:int(request['state'][s]['replicas']) for s in request['state']})
                            if not np.array_equal(state,samples[i][1]):
                                raise ValueError(f'{key}: State-v1 is not exactly reproducible at step {i}')
                        # This behavior worker had no RTG. Use a common A
                        # achieved initial target and only previously observed
                        # rewards. At step 1 mimic the original goal-support
                        # reanchor when a component becomes positive.
                        if i==1:
                            raw_remaining=remaining-samples[0][5]
                            if np.any(raw_remaining>1e-8):
                                remaining,source=reanchor_achieved_a_suffix(
                                    first_support,1,PREFS[label],raw_remaining)
                                reanchors.append(source)
                            else:
                                remaining=raw_remaining
                        response['diagnostics']['remaining_goal_rtg_before_action']=remaining.tolist()
                    new_label='latency' if label=='cost' else 'cost'
                    scenario=f'{label}_to_{new_label}'
                    ctxid=f'stage510a_{arm}_b{block:04d}_{style}_{label}_r{replica}'
                    contexts.append(dict(context_id=ctxid,source_group='stage510a_train',
                        source_model=f'{arm}_b{block:04d}_{style}_r{replica}',
                        scenario=scenario,initial_style=style,source_arm=arm,source_block=block,
                        events=events,path=log,sha256=sha256(log),
                        old=PREFS[label].copy(),new=PREFS[new_label].copy(),
                        prefix_rtg_source='common_A_step0_goal_causal_reward_update_reanchor_on_excess',
                        prefix_reanchor_sources=reanchors,
                        initial_goal_trajectory=initial_info['source_trajectory'],source_episode=key))
    return contexts


def get_contexts(args):
    contexts=[]
    if args.context_source in ('both','stage56'):
        if args.stage56_dir is None:
            raise ValueError('--stage56-dir required with historical contexts')
        for src in ('dt_context1','dt'):
            for scenario in SCENARIOS:
                ctx=read_context(args.stage56_dir,src,scenario)
                ctx.update(context_id=f'stage56_{src}_{scenario}',source_group='stage56_historical',
                           initial_style='historical',source_arm='historical',source_block=-1,
                           prefix_rtg_source='stage56_logged_historical_goal',source_episode=ctx['tid'])
                contexts.append(ctx)
    if args.context_source in ('both','stage510a'):
        if args.stage510a_dir is None:
            raise ValueError('--stage510a-dir required with initial-placement contexts')
        contexts += add_stage510a_contexts(args.stage510a_dir,args.dataset_root,
                     args.source_arms,args.initial_styles,args.blocks,args.replica)
    if len(set(c['context_id'] for c in contexts))!=len(contexts):
        raise ValueError('Duplicate context identifiers')
    return contexts[:args.max_contexts] if args.max_contexts else contexts


def summarize(decisions):
    grouped=collections.defaultdict(dict)
    for item in decisions:
        k=(item['dataset'],int(item['seed']),item['model'],item['context_id'])
        grouped[k][item['condition']]=item
    stats=collections.defaultdict(list)
    paired=[]
    for key, items in grouped.items():
        if set(items)!=set(CONDITIONS):
            raise ValueError(f'Missing conditioning condition in {key}')
        hold, switch=items['hold'], items['switch']
        changed=hold['action_ids']!=switch['action_ids']
        direction=1 if hold['scenario']=='latency_to_cost' else -1
        cloud_delta=int(switch['cloud'])-int(hold['cloud'])
        aligned=bool(changed and direction*cloud_delta>0)
        row=dict(dataset=key[0],seed=key[1],model=key[2],context_id=key[3],
                 source_group=hold['source_group'],source_arm=hold['source_arm'],
                 initial_style=hold['initial_style'],scenario=hold['scenario'],
                 changed_action=changed,changed_migration_count=hold['predicted_migrations']!=switch['predicted_migrations'],
                 predicted_switch_migrations=int(switch['predicted_migrations']),
                 delta_cloud=cloud_delta,cloud_direction_aligned=aligned,
                 preference_only_changed=hold['action_ids']!=items['preference_only']['action_ids'],
                 goal_only_changed=hold['action_ids']!=items['goal_only']['action_ids'])
        paired.append(row)
        stats[(key[0],key[1],key[2],hold['source_group'],hold['scenario'])].append(row)
    summary=[]
    for key, rows in sorted(stats.items()):
        n=len(rows)
        summary.append(dict(dataset=key[0],seed=key[1],model=key[2],source_group=key[3],
          scenario=key[4],contexts=n,
          switch_changed=sum(r['changed_action'] for r in rows),
          switch_positive_migrations=sum(r['predicted_switch_migrations']>0 for r in rows),
          cloud_direction_aligned=sum(r['cloud_direction_aligned'] for r in rows),
          preference_only_changed=sum(r['preference_only_changed'] for r in rows),
          goal_only_changed=sum(r['goal_only_changed'] for r in rows)))
    across=collections.defaultdict(list)
    for row in summary:
        across[(row['dataset'],row['model'],row['source_group'],row['scenario'])].append(row)
    by_seed=[]
    for k,rr in sorted(across.items()):
        by_seed.append(dict(dataset=k[0],model=k[1],source_group=k[2],scenario=k[3],
           seed_count=len(rr),contexts_per_seed=rr[0]['contexts'],
           seeds_with_any_switch_change=sum(r['switch_changed']>0 for r in rr),
           mean_changed_fraction=float(np.mean([r['switch_changed']/r['contexts'] for r in rr])),
           min_changed_fraction=float(np.min([r['switch_changed']/r['contexts'] for r in rr])),
           max_changed_fraction=float(np.max([r['switch_changed']/r['contexts'] for r in rr])),
           mean_cloud_aligned_fraction=float(np.mean([r['cloud_direction_aligned']/r['contexts'] for r in rr]))))
    cross=collections.defaultdict(dict)
    for row in paired:
        key=(row['seed'],row['model'],row['context_id'])
        cross[key][row['dataset']]=row
    bc=[]
    for (seed, model, ctxid), group in sorted(cross.items()):
        if not {'B_scaled','C_diversified'} <= group.keys():
            continue
        b,c=group['B_scaled'],group['C_diversified']
        bc.append(dict(seed=seed,model=model,context_id=ctxid,source_group=b['source_group'],
                       scenario=b['scenario'],initial_style=b['initial_style'],
                       B_changed=b['changed_action'],C_changed=c['changed_action'],
                       C_only_change=c['changed_action'] and not b['changed_action'],
                       B_only_change=b['changed_action'] and not c['changed_action'],
                       B_cloud_aligned=b['cloud_direction_aligned'],C_cloud_aligned=c['cloud_direction_aligned']))
    return paired,summary,by_seed,bc


def run(args):
    import torch
    from noms_2027_scripts._placement import SERVICES,DOMAINS,migration_count,catalogs_for
    from preference_learning.feasibility import ExactFeasibility

    if args.output_dir.exists():
        raise FileExistsError(f'Refusing to overwrite screening results: {args.output_dir}')
    if args.device=='cuda' and not torch.cuda.is_available():
        raise RuntimeError('CUDA unavailable')
    torch.set_num_threads(args.torch_threads)
    device=torch.device(args.device)
    masker=ExactFeasibility(args.feasibility_config)
    replicas=masker.spec['replicas']
    catalog=catalogs_for(replicas)
    if len(SERVICES)!=4 or len(DOMAINS)!=3:
        raise ValueError('Unexpected KubeTwin placement catalog')
    datasets=args.datasets
    seeds=args.seeds
    models=args.models
    contexts=get_contexts(args)
    if not contexts:raise ValueError('No contexts')
    original_train=args.dataset_root/'A_original'/'train.npz'
    support=goals_at_step(original_train,STEP)
    # Frozen validation and train-only scaler, identical for A/B/C.
    reference_scaler=None
    for name in datasets:
        base=args.dataset_root/name
        for fname in ('train.npz','validation.npz','train_fitted_scaler.json'):
            if not (base/fname).is_file():raise FileNotFoundError(base/fname)
        cur=(sha256(base/'validation.npz'),sha256(base/'train_fitted_scaler.json'))
        if reference_scaler is None:reference_scaler=cur
        elif reference_scaler!=cur:raise ValueError('Validation or scaler differs between datasets')
    expected_feas=sha256(args.feasibility_config)
    decisions=[];heads=[];comparisons=[];checkpoints=[]
    jobs=[(seed,dataset,model) for seed in seeds for dataset in datasets for model in models]
    if args.max_checkpoints:jobs=jobs[:args.max_checkpoints]
    for i,(seed,dataset,model_name) in enumerate(jobs,1):
        ck=args.checkpoints_root/f'seed_{seed}'/dataset/model_name/'best.pt'
        if not ck.is_file():raise FileNotFoundError(ck)
        model,sc,payload=model_and_scaler(ck,masker,device)
        train=args.dataset_root/dataset/'train.npz'
        check=payload['dataset_sha256']
        if check['train']!=sha256(train) or check['validation']!=reference_scaler[0] or check['feasibility_config']!=expected_feas:
            raise ValueError(f'{seed}/{dataset}/{model_name}: checkpoint/data feasibility hash mismatch')
        # The original best.pt does not store the optimizer seed. Stage 5.10c
        # saves the seed and checksum in its immutable per-run job manifest.
        job=read_json(ck.parent/'stage510c_job.json')
        if (int(job['seed'])!=int(seed) or job['arm']!=dataset or
            job['model']!=model_name or job['train_sha256']!=check['train'] or
            job['feasibility_sha256']!=expected_feas):
            raise ValueError(f'{ck}: Stage 5.10c job manifest mismatch')
        chk_sc=read_json(args.dataset_root/dataset/'train_fitted_scaler.json')
        if sc!=chk_sc:
            raise ValueError(f'{ck}: scaler payload does not match frozen scaler file')
        checkpoints.append(dict(seed=seed,dataset=dataset,model=model_name,
             best_epoch=int(payload['epoch']),checkpoint_sha256=sha256(ck),
             train_sha256=check['train']))
        print(f'[{i}/{len(jobs)}] {seed} {dataset} {model_name} ({len(contexts)} contexts)',flush=True)
        for ctx in contexts:
            old_goal,old_info=select_achieved_suffix(*support,ctx['old'])
            new_goal,new_info=select_achieved_suffix(*support,ctx['new'])
            variants={'hold':(ctx['old'],old_goal,old_info),
                      'switch':(ctx['new'],new_goal,new_info),
                      'preference_only':(ctx['new'],old_goal,old_info),
                      'goal_only':(ctx['old'],new_goal,new_info)}
            results={}
            for cond,(active,goal,goal_info) in variants.items():
                inputs=make_inputs(ctx,goal,active,sc,replicas,
                    int(payload['hyperparameters']['context_len']),masker,device)
                action,scores=predict(model,model_name,inputs,masker)
                allocation={s:dict(catalog[s][action[k]]) for k,s in enumerate(SERVICES)}
                before=ctx['events'][STEP]['request']['allocation_before']
                moves=int(migration_count(before,allocation))
                totals={d:sum(int(allocation[s][d]) for s in SERVICES) for d in DOMAINS}
                row=dict(seed=seed,dataset=dataset,model=model_name,
                      context_id=ctx['context_id'],source_group=ctx['source_group'],
                      source_arm=ctx['source_arm'],source_block=ctx['source_block'],
                      source_log_sha256=ctx['sha256'],source_episode=ctx['source_episode'],
                      initial_style=ctx['initial_style'],scenario=ctx['scenario'],condition=cond,
                      active_preference=json.dumps(active.tolist()),goal_rtg=json.dumps(goal.tolist()),
                      goal_source_training_trajectory=goal_info['source_trajectory'],
                      action_ids=json.dumps(action),edge=totals['edge'],fog=totals['fog'],cloud=totals['cloud'],
                      predicted_migrations=moves)
                decisions.append(row)
                results[cond]=(action,scores)
                for h in scores:
                    heads.append(dict(seed=seed,dataset=dataset,model=model_name,
                       context_id=ctx['context_id'],source_group=ctx['source_group'],
                       scenario=ctx['scenario'],condition=cond,head_index=h['head_index'],
                       feasible_actions=int(h['mask'].sum()),chosen_action=h['action_id'],
                       chosen_probability=h['chosen_probability'],runner_up_action=h['runner_up_action_id'],
                       runner_up_probability=h['runner_up_probability'],entropy_nats=h['entropy'],
                       logit_top_margin=h['top_margin']))
            held_action,held_heads=results['hold']
            for cond in CONDITIONS[1:]:
                action,other_heads=results[cond]
                first=next((j for j,(a,b) in enumerate(zip(held_action,action)) if a!=b),-1)
                for h in compare_heads(held_heads,other_heads,first):
                    comparisons.append(dict(seed=seed,dataset=dataset,model=model_name,
                       context_id=ctx['context_id'],source_group=ctx['source_group'],
                       scenario=ctx['scenario'],comparison=f'hold_vs_{cond}',
                       same_joint_action=held_action==action,first_different_head=first,**h))
        del model
    expected=len(jobs)*len(contexts)
    if len(decisions)!=expected*4 or len(heads)!=expected*16 or len(comparisons)!=expected*12:
        raise AssertionError('Unexpected number of inference/score rows')
    pairs,summary,by_seed,bc=summarize(decisions)
    args.output_dir.mkdir(parents=True,exist_ok=False)
    csv_output(args.output_dir/'stage510d1_decisions.csv',decisions,list(decisions[0]))
    csv_output(args.output_dir/'stage510d1_head_scores.csv',heads,list(heads[0]))
    csv_output(args.output_dir/'stage510d1_conditioning_pairs.csv',comparisons,list(comparisons[0]))
    csv_output(args.output_dir/'stage510d1_context_pairs.csv',pairs,list(pairs[0]))
    csv_output(args.output_dir/'stage510d1_by_seed.csv',summary,list(summary[0]))
    csv_output(args.output_dir/'stage510d1_across_seeds.csv',by_seed,list(by_seed[0]))
    if bc:csv_output(args.output_dir/'stage510d1_BC_pairs.csv',bc,list(bc[0]))
    report=dict(schema='stage510d1-fixed-state-multiseed-v1',status='complete',
       is_partial=bool(args.max_contexts or args.max_checkpoints or set(seeds)!=set(SEEDS) or set(models)!=set(MODELS) or set(datasets)!=set(DATASETS) or args.context_source!='both'),
       seeds=seeds,datasets=datasets,models=models,contexts=len(contexts),
       source_groups=dict(collections.Counter(c['source_group'] for c in contexts)),
       source_contexts=[dict(context_id=c['context_id'],source_group=c['source_group'],
          source_arm=c['source_arm'],source_episode=c['source_episode'],initial_style=c['initial_style'],
          scenario=c['scenario'],source_log_sha256=c['sha256'],
          prefix_rtg_source=c['prefix_rtg_source']) for c in contexts],
       checkpoints=checkpoints,checkpoint_context_pairs=expected,inferences=len(decisions),
       conditional_head_comparisons=len(comparisons),
       original_A_goal_support_sha256=sha256(original_train),
       frozen_validation_sha256=reference_scaler[0],frozen_scaler_sha256=reference_scaler[1],
       feasibility_sha256=expected_feas,
       use_original_A_goal_targets_for_all_checkpoints=True,
       results_across_seeds=by_seed,
       caveats=[
         'OFF-POLICY diagnostic: recorded histories were not produced by any new checkpoint.',
         'Stage 5.6 historical source is a previously used development workload, not an untouched test.',
         'Stage 5.10a source contexts come from TRAIN trajectories (B or C), not validation/test.',
         'Context families are not independent replications: source blocks and training episodes repeat.',
         'Context-5 uses source-policy actions and achieved RTGs, not counterfactual histories from evaluated DT.',
         'Target achieved RTGs from A may be unreachable from the observed state.',
         'C/B differ in exploration and trajectory return distributions, not just unique action counts.',
         'Cloud shift is only a placement-direction heuristic, not proof of QoS improvement.',
         'Head score comparisons stop at the first divergent autoregressive action head.',
         'Closed-loop KubeTwin runs on independent tests are needed for performance claims.',
       ])
    write_json(args.output_dir/'stage510d1_report.json',report)
    print(f'Stage 5.10d.1: {len(checkpoints)} checkpoint(s), {len(contexts)} contexts, '
          f'{len(decisions)} inferences; {len(bc)} B/C context pairs',flush=True)
    for row in by_seed:
        print(f"  {row['dataset']:14s} {row['model']:14s} {row['source_group']:18s} "
              f"{row['scenario']:18s}: seeds={row['seeds_with_any_switch_change']}/{row['seed_count']}, "
              f"mean_change={row['mean_changed_fraction']:.3f}")
    print('Saved:',args.output_dir)


def configure_parser(p):
    p.add_argument('--dataset-root',type=Path,required=True)
    p.add_argument('--checkpoints-root',type=Path,required=True)
    p.add_argument('--stage56-dir',type=Path)
    p.add_argument('--stage510a-dir',type=Path)
    p.add_argument('--feasibility-config',type=Path,required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    p.add_argument('--context-source',choices=('both','stage56','stage510a'),default='both')
    p.add_argument('--source-arm',dest='source_arms',action='append',choices=ARMS)
    p.add_argument('--initial-style',dest='initial_styles',action='append',choices=STYLES)
    p.add_argument('--block',dest='blocks',action='append',type=int)
    p.add_argument('--replica',type=int,default=0,choices=(0,1))
    p.add_argument('--dataset',dest='datasets',action='append',choices=DATASETS)
    p.add_argument('--model',dest='models',action='append',choices=MODELS)
    p.add_argument('--seed',dest='seeds',action='append',type=int)
    p.add_argument('--device',choices=('cpu','cuda'),default='cpu')
    p.add_argument('--torch-threads',type=int,default=1)
    p.add_argument('--max-checkpoints',type=int,default=0,help='Smoke test: process first N checkpoints')
    p.add_argument('--max-contexts',type=int,default=0,help='Smoke test: process first N contexts')
    p.set_defaults(handler=screen)


def screen(args):
    args.datasets=list(dict.fromkeys(args.datasets or DATASETS))
    args.models=list(dict.fromkeys(args.models or MODELS))
    args.seeds=list(dict.fromkeys(args.seeds or SEEDS))
    args.source_arms=list(dict.fromkeys(args.source_arms or ARMS))
    args.initial_styles=list(dict.fromkeys(args.initial_styles or STYLES))
    args.blocks=list(dict.fromkeys(args.blocks or (0,1)))
    if args.torch_threads < 1 or any(s < 0 for s in args.seeds):
        raise ValueError('Invalid torch threads or seeds')
    run(args)
