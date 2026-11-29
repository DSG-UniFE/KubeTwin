""" Allocation catalogs, resource feasibility and placement utilities for v2b. """

from __future__ import annotations

import copy
import itertools
import json
import re
from functools import lru_cache
from pathlib import Path

DOMAINS = ('edge', 'fog', 'cloud')
SERVICES = ('alibaba_S0', 'alibaba_S1', 'alibaba_S3', 'alibaba_S4')
def input_path(raw, manifest):
    p = Path(str(raw))
    return (p if p.is_absolute() else Path(manifest).parent / p).resolve()


def parse_federation(text):
    # Federation is a single-quoted JSON literal in the validated KubeTwin DSL.
    pattern = re.compile(r"(?ms)^federation\s*\\\s*\n\s*'(?P<data>\{.*?\})'", re.DOTALL)
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise ValueError('Expected exactly one federation JSON block in KubeTwin .conf')
    return matches[0], json.loads(matches[0]['data'])


def parse_service_specs(text):
    block = re.search(r'(?ms)^microservice_types\s*\\\s*\n(.*?)^services\s*\\', text)
    replicas = re.search(r'(?ms)^replica_sets\s*\\\s*\n(.*?)^evaluation\s*\\', text)
    if not block or not replicas:
        raise ValueError('Cannot identify microservice_types/replica_sets in the validated .conf')
    starts = list(re.finditer(r'(?m)^\s*"(alibaba_S\d+)"\s*=>\s*\{', block[1]))
    spec = {}
    for i, match in enumerate(starts):
        section = block[1][match.start():starts[i+1].start() if i+1 < len(starts) else len(block[1])]
        cpu = re.search(r':resources_requirements_cpu\s*=>\s*(\d+)', section)
        mem = re.search(r':resources_requirements_memory\s*=>\s*(\d+)', section)
        if not cpu or not mem:
            raise ValueError(f'Missing CPU/RAM request for {match[1]}')
        spec[match[1]] = {'cpu': int(cpu[1]), 'memory': int(mem[1])}
    counts = {}
    for service in SERVICES:
        reg = rf'"{re.escape(service)}_rs"\s*=>\s*\{{[^}}]*?replicas:\s*(\d+)'
        match = re.search(reg, replicas[1], re.DOTALL)
        if not match:
            raise ValueError(f'Missing replica set for {service}')
        counts[service] = int(match[1])
    if set(spec) != set(SERVICES):
        raise ValueError(f'Unexpected services in .conf: {sorted(spec)}')
    return spec, counts


def caps_from_federation(federation):
    return {d: {'cpu': int(federation['resources'][d]['cpu']),
                'memory': int(federation['resources'][d]['mem'])} for d in DOMAINS}


def validate_allocation(allocation, replicas, requests, capacities):
    if set(allocation) != set(replicas):
        raise ValueError(f'Service names differ: {sorted(set(allocation)^set(replicas))}')
    use = {d: {'cpu': 0, 'memory': 0, 'pods': 0} for d in DOMAINS}
    for name, counts in allocation.items():
        if set(counts) != set(DOMAINS):
            raise ValueError(f'{name}: expected edge, fog and cloud counts')
        if any(isinstance(counts[d], bool) or not isinstance(counts[d], int) or counts[d] < 0 for d in DOMAINS):
            raise ValueError(f'{name}: invalid replica count')
        if sum(counts.values()) != replicas[name]:
            raise ValueError(f'{name}: replica sum incorrect')
        for d in DOMAINS:
            n = counts[d]
            use[d]['cpu'] += requests[name]['cpu'] * n
            use[d]['memory'] += requests[name]['memory'] * n
            use[d]['pods'] += n
    for domain in DOMAINS:
        for resource in ('cpu', 'memory'):
            if use[domain][resource] > capacities[domain][resource]:
                raise ValueError(f'{domain}: {resource} demand {use[domain][resource]} exceeds '
                                 f'capacity {capacities[domain][resource]}')
    return use


def catalogs_for(replicas):
    # Same edge-major, fog-minor ordering as Action-v1 catalogs.
    return {name: [{ 'edge': e, 'fog': f, 'cloud': replicas[name] - e - f }
                   for e in range(replicas[name]+1)
                   for f in range(replicas[name]-e+1)] for name in SERVICES}


class ConditionalFeasibility:
    """Exact global-prefix mask for autoregressive placement heads.

    Works for heterogeneous per-service CPU/RAM requests. Memoized suffix
    search prevents accepting a locally feasible prefix with no completion.
    """
    def __init__(self, replicas, requests, capacities):
        self.replicas = replicas
        self.requests = requests
        self.capacities = capacities
        self.catalogs = catalogs_for(replicas)
        self.capacity_tuple = tuple(capacities[d][res] for d in DOMAINS for res in ('cpu','memory'))
        self._solve = lru_cache(maxsize=None)(self._suffix)

    def _remaining(self, state, name, action):
        updated = list(state)
        for i, d in enumerate(DOMAINS):
            updated[2*i] -= self.requests[name]['cpu'] * action[d]
            updated[2*i+1] -= self.requests[name]['memory'] * action[d]
        return tuple(updated) if min(updated) >= 0 else None

    def _suffix(self, head, remaining):
        if head == len(SERVICES):
            return True
        name = SERVICES[head]
        for candidate in self.catalogs[name]:
            left = self._remaining(remaining, name, candidate)
            if left is not None and self._solve(head + 1, left):
                return True
        return False

    def mask(self, prefix):
        if len(prefix) >= len(SERVICES):
            raise ValueError('Prefix already includes all services')
        state = self.capacity_tuple
        for i, action_id in enumerate(prefix):
            catalog = self.catalogs[SERVICES[i]]
            if not isinstance(action_id, int) or action_id < 0 or action_id >= len(catalog):
                raise ValueError(f'Invalid catalog ID at head {i}')
            state = self._remaining(state, SERVICES[i], catalog[action_id])
            if state is None:
                raise ValueError('Prefix violates global capacity')
        head = len(prefix)
        name = SERVICES[head]
        return [left is not None and self._solve(head+1, left)
                for action in self.catalogs[name]
                for left in [self._remaining(state, name, action)]]

    def check_joint(self, action_ids):
        if len(action_ids) != len(SERVICES):
            raise ValueError('Expected four action heads')
        for i, action in enumerate(action_ids):
            if not self.mask(action_ids[:i])[action]:
                return False
        return True


def greedy_allocation(replicas, requests, capacities, service_order, domain_order):
    remaining = copy.deepcopy(capacities)
    allocation = {s: {d: 0 for d in DOMAINS} for s in SERVICES}
    for name in service_order:
        n = replicas[name]
        for domain in domain_order:
            cpu = requests[name]['cpu']
            mem = requests[name]['memory']
            m = min(n, remaining[domain]['cpu']//cpu, remaining[domain]['memory']//mem)
            allocation[name][domain] += m
            remaining[domain]['cpu'] -= m*cpu
            remaining[domain]['memory'] -= m*mem
            n -= m
        if n:
            raise ValueError(f'Greedy behavior could not place all {name} replicas')
    validate_allocation(allocation, replicas, requests, capacities)
    return allocation


def migration_count(before, after):
    # Exact minimal inter-cluster move count for each service's aggregate placement.
    return sum(sum(max(0, before[s][d] - after[s][d]) for d in DOMAINS) for s in SERVICES)




def project_initial_allocation(initial, replicas, requests, capacities):
    """Return a feasible placement minimizing inter-cluster replica moves.

    Exact four-service dynamic program on the same Action-v1 catalogs. It
    retains replica totals and never changes CPU/RAM requests or capacities.
    Ties prefer more Edge then Fog (deterministic). Raises if infeasible.
    """
    # Structural correctness must be established even for an infeasible initial.
    validate_allocation(initial, replicas, requests,
                        {d: {'cpu': 10**18, 'memory': 10**18} for d in DOMAINS})
    catalogs = catalogs_for(replicas)
    start = tuple(capacities[d][res] for d in DOMAINS for res in ('cpu', 'memory'))

    @lru_cache(maxsize=None)
    def solve(i, remaining):
        if i == len(SERVICES):
            return (0, (), ())  # moves, lexicographic tie break, catalog IDs
        name = SERVICES[i]
        best = None
        for index, candidate in enumerate(catalogs[name]):
            rem = list(remaining)
            for j, domain in enumerate(DOMAINS):
                rem[2*j] -= candidate[domain] * requests[name]['cpu']
                rem[2*j+1] -= candidate[domain] * requests[name]['memory']
            if min(rem) < 0:
                continue
            suffix = solve(i + 1, tuple(rem))
            if suffix is None:
                continue
            moves = sum(max(0, initial[name][d] - candidate[d]) for d in DOMAINS)
            cost = (moves + suffix[0],
                    (-candidate['edge'], -candidate['fog']) + suffix[1],
                    (index,) + suffix[2])
            if best is None or cost < best:
                best = cost
        return best

    solved = solve(0, start)
    if solved is None:
        raise ValueError('No globally feasible initial placement under v2a capacities')
    projected = {name: dict(catalogs[name][aid])
                 for name, aid in zip(SERVICES, solved[2])}
    validate_allocation(projected, replicas, requests, capacities)
    assert migration_count(initial, projected) == solved[0]
    return projected, solved[0]
