import csv, statistics
from pathlib import Path
ST = ('mean', 'p50', 'p90', 'p95', 'p99')
Q = {'p50': .5, 'p90': .9, 'p95': .95, 'p99': .99}
LET = {'28': 'A', '35': 'B', '51': 'C', '22': 'D', '3': 'E'}
H = Path(__file__).parent


def kt(p):
    d = {}
    for r in csv.DictReader(open(p)):
        d.setdefault(r['solution_id'], []).append(r)
    return {k: {s: statistics.mean(float(x[f'{s}_ms']) for x in v) for s in ST} for k, v in d.items()}


def stats(v):
    s = sorted(v); n = len(s)
    o = {'mean': sum(s) / n}; o.update({k: s[min(int(n * q), n - 1)] for k, q in Q.items()})
    return o


models = {'MDN': kt(Path.home() / 'code/KubeTwin/results/ragbench/opt3c_edge4_rps4/reeval/kt_percentiles_candidates.csv'),
          'EM k=3': kt(H / 'kt_k3.csv'), 'EM k=5': kt(H / 'kt_k5.csv'),
          'EM k=5 ERV': kt(H / 'kt_erv_k5.csv')}
vm_dir = Path.home() / 'code/ragbench/data_bologna_round3vm_20261128/data_round3'
vm = {sid: stats([float(r['latency_ms']) for r in csv.DictReader(open(vm_dir / f'solution_{sid}/client_4RPS.csv')) if r['status'] == '200'])
      for sid in LET}
print('mean response time, ms (error vs VM)')
print('| | VM | ' + ' | '.join(models) + ' |')
print('|---|---|' + '---|' * len(models))
for sid in LET:
    print(f"| {LET[sid]} ({sid}) | {vm[sid]['mean']:.0f} | " + ' | '.join(
        f"{m[sid]['mean']:.0f} ({(m[sid]['mean'] - vm[sid]['mean']) / vm[sid]['mean'] * 100:+.1f}%)" for m in models.values()) + ' |')
print('\nmodel vs MDN, same seeds: mean |diff| per statistic')
for name, m in models.items():
    if name == 'MDN':
        continue
    print(f"  {name}: " + '  '.join(f"{k} {statistics.mean(abs(m[s][k] - models['MDN'][s][k]) / models['MDN'][s][k] * 100 for s in LET):.1f}%" for k in ST))
print('\nerror vs VM over the five placements')
for name, m in models.items():
    e = {s: {k: (m[s][k] - vm[s][k]) / vm[s][k] * 100 for k in ST} for s in LET}
    print(f"  {name}: mean|err| {statistics.mean(abs(e[s]['mean']) for s in LET):.1f}%  max {max(abs(e[s]['mean']) for s in LET):.1f}%  "
          f"p50-p95 {statistics.mean(abs(e[s][k]) for s in LET for k in ('p50', 'p90', 'p95')):.1f}%  p99 {statistics.mean(abs(e[s]['p99']) for s in LET):.1f}%  "
          f"signed {statistics.mean(e[s]['mean'] for s in LET):+.1f}%  ranking {' < '.join(LET[s] for s in sorted(LET, key=lambda s: m[s]['mean']))}")
