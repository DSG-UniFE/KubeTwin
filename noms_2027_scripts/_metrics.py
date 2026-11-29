"""Read KubeTwin traces and compute the multiobjective outcomes."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import numpy as np

from noms_2027_scripts._common import read_csv

DOMAINS = ('edge', 'fog', 'cloud')
COMPONENTS = ('latency_s', 'cost_cu', 'migrations')
EPS = 1e-8


def check(cond, message):
    if not cond:
        raise ValueError(message)


def number(s, context):
    x = float(s)
    check(math.isfinite(x), f'{context}: nonfinite value {s}')
    return x


def parse_conf(conf):
    """Read *declared* resource requests/capacities and cost coefficients.

    The cost FUNCTION is implemented HERE, not inferred from the KubeTwin runtime.
    """
    text = Path(conf).read_text(encoding='utf-8')
    fed_match = re.search(r"(?ms)^federation\s*\\\s*\n\s*'(\{.*?\})'", text)
    check(fed_match is not None, f'{conf}: federation JSON not found')
    federation = json.loads(fed_match.group(1))
    capacities = {d: {'cpu': float(federation['resources'][d]['cpu']),
                      'memory': float(federation['resources'][d]['mem'])} for d in DOMAINS}

    block = re.search(r'(?ms)^microservice_types\s*\\\s*\n(.*?)^services\s*\\', text)
    check(block is not None, f'{conf}: microservice_types block not found')
    starts = list(re.finditer(r'(?m)^\s*"([\w]+)"\s*=>\s*\{', block.group(1)))
    check(bool(starts), f'{conf}: no service definitions')
    requests = {}
    for i, m in enumerate(starts):
        segment = block.group(1)[m.start(): starts[i+1].start() if i+1 < len(starts) else None]
        cpu = re.search(r':resources_requirements_cpu\s*=>\s*([\d.]+)', segment)
        mem = re.search(r':resources_requirements_memory\s*=>\s*([\d.]+)', segment)
        check(cpu is not None and mem is not None, f'{conf}: missing requests for {m.group(1)}')
        requests[m.group(1)] = {'cpu': number(cpu.group(1), 'CPU request'),
                                 'memory': number(mem.group(1), 'RAM request')}
    evaluation = re.search(r'(?ms)^evaluation\s*\\\s*\n(.*)', text)
    check(evaluation is not None, f'{conf}: evaluation block not found')
    rates = {}
    for m in re.finditer(
        r'cluster:\s*:(edge|fog|cloud)\s*,\s*'
        r'fixed_cpu_hourly_cost:\s*([\d.]+)\s*,\s*'
        r'fixed_memory_hourly_cost:\s*([\d.]+)',
        evaluation.group(1), re.DOTALL,
    ):
        check(m.group(1) not in rates, 'duplicate cluster hourly coefficient')
        rates[m.group(1)] = {'cpu': number(m.group(2), 'CPU rate'),
                             'memory': number(m.group(3), 'RAM rate')}
    check(set(rates) == set(DOMAINS), f'{conf}: missing cluster hourly cost coefficients: {rates}')
    check(all(v >= 0 for d in DOMAINS for v in rates[d].values()), 'negative cost coefficient')
    return {'requests': requests, 'capacities': capacities, 'rates': rates}


def calc_cost(allocation, spec, duration_s, cpu_divisor, mem_divisor):
    check(duration_s > 0, 'nonpositive interval duration')
    check(cpu_divisor > 0 and mem_divisor > 0, 'invalid divisor')
    check(set(allocation) == set(spec['requests']), 'allocation/service-name mismatch')
    use = {d: {'cpu': 0.0, 'memory': 0.0, 'pods': 0} for d in DOMAINS}
    for service, by_domain in allocation.items():
        check(set(by_domain) == set(DOMAINS), f'{service}: missing/unknown domain')
        for domain, pods in by_domain.items():
            check(isinstance(pods, int) and not isinstance(pods, bool) and pods >= 0,
                  f'{service}/{domain}: count must be a nonnegative integer')
            use[domain]['pods'] += pods
            use[domain]['cpu'] += pods * spec['requests'][service]['cpu']
            use[domain]['memory'] += pods * spec['requests'][service]['memory']
    for d in DOMAINS:
        for res in ('cpu', 'memory'):
            check(use[d][res] <= spec['capacities'][d][res] + EPS,
                  f'{d}: infeasible observed allocation {res}: {use[d][res]} > {spec["capacities"][d][res]}')
    cpu_cost_rate = sum(use[d]['cpu'] / cpu_divisor * spec['rates'][d]['cpu'] for d in DOMAINS)
    mem_cost_rate = sum(use[d]['memory'] / mem_divisor * spec['rates'][d]['memory'] for d in DOMAINS)
    return {'use': use,
            'cost_cpu_cu': cpu_cost_rate * duration_s / 3600,
            'cost_mem_cu': mem_cost_rate * duration_s / 3600,
            'cost_cu': (cpu_cost_rate + mem_cost_rate) * duration_s / 3600,
            'cost_rate_cu_per_hour': cpu_cost_rate + mem_cost_rate}


def read_trajectory(folder, cpu_divisor, mem_divisor, gamma):
    ctl = folder / 'placement_controller'
    trans_path = folder / 'dataset/transition_v1/transition_v1.csv'
    decisions_path = ctl / 'placement_decisions.csv'
    migration_path = ctl / 'placement_migrations.csv'
    conf_path = folder / 'campaign.conf'
    for p in (trans_path, decisions_path, migration_path, conf_path):
        check(p.exists(), f'Missing required file: {p}')
    transitions = read_csv(trans_path)
    decisions = read_csv(decisions_path)
    migrations = read_csv(migration_path)
    spec = parse_conf(conf_path)
    check(len(transitions) > 0, f'{folder}: empty transitions')
    check(len(transitions) == len(decisions), f'{folder}: decision/transition count mismatch')
    tr_by_id = {int(r['decision_index']): r for r in transitions}
    dec_by_id = {int(r['decision_index']): r for r in decisions}
    n = len(transitions)
    check(set(tr_by_id) == set(range(n)), f'{folder}: transition indices not contiguous or duplicate')
    check(set(dec_by_id) == set(range(n)), f'{folder}: decision indices not contiguous or duplicate')
    check(len({r['trajectory_id'] for r in transitions}) == 1, f'{folder}: multiple trajectories')
    trajectory_id = transitions[0]['trajectory_id']
    check([int(tr_by_id[i]['timestep']) for i in range(n)] == list(range(n)), 'invalid timestep order')
    check([str(tr_by_id[i]['terminal']).lower() == 'true' for i in range(n)] ==
          [False]*(n-1)+[True], 'invalid terminal flags')
    mig_count = {}
    for move in migrations:
        idx = int(move['decision_index'])
        check(idx in dec_by_id, 'migration index unknown')
        mig_count[idx] = mig_count.get(idx, 0) + 1
    records = []
    for i in range(n):
        tr, dec = tr_by_id[i], dec_by_id[i]
        check(tr['action_name'] == dec['action_name'], f'{trajectory_id} step {i}: action name mismatch')
        start = number(tr['outcome_interval_start_s'], 'outcome start')
        end = number(tr['outcome_interval_end_s'], 'outcome end')
        dur = number(tr['outcome_interval_duration_s'], 'outcome duration')
        action_time = number(dec['simulation_time_s'], 'decision time')
        check(abs(end-start-dur) < 1e-6, f'{trajectory_id} step {i}: inconsistent duration')
        check(abs(start-action_time) < 1e-6, f'{trajectory_id} step {i}: cost not aligned to post-action interval')
        check(abs(number(tr['state_time_s'], 'state time')-action_time) < 1e-6,
              f'{trajectory_id} step {i}: state not aligned')
        if i + 1 < n:
            check(abs(end-number(dec_by_id[i+1]['simulation_time_s'],'next action time')) < 1e-6,
                  f'{trajectory_id} step {i}: gap or overlap in observed intervals')
        allocation = json.loads(dec['allocation_after_json'])
        target = json.loads(dec['target_allocation_json'])
        check(allocation == target, f'{trajectory_id} step {i}: placement not applied')
        total_mig = int(tr['outcome_migrations'])
        check(total_mig == int(dec['migrations']) == mig_count.get(i, 0),
              f'{trajectory_id} step {i}: migration counts disagree')
        check(number(tr['outcome_closed'], 'closed') >= 0, 'negative closed count')
        latency = number(tr['outcome_mean_ttr_s'], 'mean TTR')
        check(latency >= 0, 'negative latency')
        accounting = calc_cost(allocation, spec, dur, cpu_divisor, mem_divisor)
        row = {
            'trajectory_id': trajectory_id, 'timestep': i,
            'decision_index': i, 'action_name': tr['action_name'],
            'action_time_s': action_time, 'outcome_interval_start_s': start,
            'outcome_interval_end_s': end, 'outcome_interval_duration_s': dur,
            'terminal': tr['terminal'],
            'mean_ttr_s': latency, 'p95_ttr_s': number(tr['outcome_p95_ttr_s'],'p95'),
            'p99_ttr_s': number(tr['outcome_p99_ttr_s'],'p99'),
            'closed_requests': int(tr['outcome_closed']), 'migrations': total_mig,
            'cpu_cost_cu': accounting['cost_cpu_cu'],
            'mem_cost_cu': accounting['cost_mem_cu'],
            'cost_cu': accounting['cost_cu'],
            'cost_rate_cu_per_hour': accounting['cost_rate_cu_per_hour'],
            'reward_latency_s': -latency, 'reward_cost_cu': -accounting['cost_cu'],
            'reward_migrations': -total_mig,
        }
        for d in DOMAINS:
            row[f'{d}_pods'] = accounting['use'][d]['pods']
            row[f'{d}_reserved_cpu'] = accounting['use'][d]['cpu']
            row[f'{d}_reserved_mem'] = accounting['use'][d]['memory']
        records.append(row)
    for name in COMPONENTS:
        acc = 0.0
        for row in reversed(records):
            acc = row['reward_'+name] + gamma*acc
            row['rtg_'+name] = acc
    return records, spec
