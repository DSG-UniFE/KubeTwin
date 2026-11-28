import csv, statistics, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / 'code/ragbench/analysis'))
ST = ('mean', 'p50', 'p90', 'p95', 'p99')
Q = {'p50': .5, 'p90': .9, 'p95': .95, 'p99': .99}
LET = {'28': 'A', '35': 'B', '51': 'C', '22': 'D', '3': 'E'}


def kt(p):
    d = {}
    for r in csv.DictReader(open(p)):
        d.setdefault(r['solution_id'], []).append(r)
    return {k: {s: statistics.mean(float(x[f'{s}_ms']) for x in v) for s in ST} for k, v in d.items()}


def stats(v):
    s = sorted(v); n = len(s)
    o = {'mean': sum(s) / n}; o.update({k: s[min(int(n * q), n - 1)] for k, q in Q.items()})
    return o


orig = kt(Path.home() / 'code/KubeTwin/results/ragbench/opt3c_edge4_rps4/reeval/kt_percentiles_candidates.csv')
scal = kt(Path(__file__).parent / 'kt_scaled.csv')
vm = Path.home() / 'code/ragbench/data_bologna_round3vm_20261128/data_round3'
err = {'orig': [], 'scal': []}
print('| | VM | KubeTwin blind | KubeTwin, service times scaled | Δ mean blind / scaled | Δ p50 | Δ p95 | Δ p99 |')
print('|---|---|---|---|---|---|---|---|')
for sid in ('28', '35', '51', '22', '3'):
    m = stats([float(r['latency_ms']) for r in csv.DictReader(open(vm / f'solution_{sid}/client_4RPS.csv')) if r['status'] == '200'])
    e = lambda p, k: (p[k] - m[k]) / m[k] * 100
    err['orig'].append({k: e(orig[sid], k) for k in ST}); err['scal'].append({k: e(scal[sid], k) for k in ST})
    print(f"| {LET[sid]} ({sid}) | {m['mean']:.0f} | {orig[sid]['mean']:.0f} | {scal[sid]['mean']:.0f} | "
          f"{e(orig[sid],'mean'):+.1f}% / {e(scal[sid],'mean'):+.1f}% | {e(orig[sid],'p50'):+.1f} / {e(scal[sid],'p50'):+.1f} | "
          f"{e(orig[sid],'p95'):+.1f} / {e(scal[sid],'p95'):+.1f} | {e(orig[sid],'p99'):+.1f} / {e(scal[sid],'p99'):+.1f} |")
for k, es in err.items():
    print(k, 'mean|err| mean %.1f%%, max %.1f%%, p50-p95 %.1f%%, p99 %.1f%%, signed mean %+.1f%%' % (
        statistics.mean(abs(x['mean']) for x in es), max(abs(x['mean']) for x in es),
        statistics.mean(abs(x[s]) for x in es for s in ('p50', 'p90', 'p95')),
        statistics.mean(abs(x['p99']) for x in es), statistics.mean(x['mean'] for x in es)))
print('ranking scaled:', ' < '.join(LET[s] for s in sorted(scal, key=lambda s: scal[s]['mean'])))
print('A->D scaled:', round(scal['22']['mean'] - scal['28']['mean']))
