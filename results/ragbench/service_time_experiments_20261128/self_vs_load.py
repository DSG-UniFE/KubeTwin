"""Mean / p95 self time per service vs load (scenario x RPS), one-cluster
campaign, plus the round-3 VM runs. Replicas per service from scenario.json
give the load per replica."""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / 'code/KubeTwin/tools/mdn'))
from span_segments import load_level  # noqa: E402

SV = ["gateway", "embedder", "vector-search", "reranker", "llm-generate"]


def replicas(sc_dir):
    sc = json.loads((sc_dir / 'scenario.json').read_text())['services']
    return {s: (sum(sc[s]['placement'].values()) if 'placement' in sc[s] else int(sc[s].get('replicas', 1))) for s in SV}


def row(f, label, rep, rps):
    df, _ = load_level(f, root_service='gateway')
    cells = []
    for s in SV:
        v = df[[c for c in df.columns if c.startswith(f"{s}.self")]].sum(axis=1).dropna()
        v = v[v > 0]
        cells.append(f"{v.mean():6.1f}/{v.quantile(.95):6.1f} ({rps / rep[s]:.1f})")
    print(f"{label:24s} " + "  ".join(cells))


print("mean/p95 self time ms (RPS per replica), " + ", ".join(SV))
base = Path.home() / 'code/ragbench/data_bologna_20261106/ragbench/ragbench_halfrequests_1/data'
for sc in ['baseline', 'baseline_repeat', 'gateway_2', 'gateway_3', 'gateway_4_llm_2']:
    rep = replicas(base / sc)
    for f in sorted((base / sc).glob('traces_*RPS.json'), key=lambda p: int(p.stem.split('_')[1][:-3])):
        rps = int(f.stem.split('_')[1][:-3])
        row(f, f"{sc} {rps}", rep, rps)
vm = Path.home() / 'code/ragbench/data_bologna_round3vm_20261128/data_round3'
for sc in ['solution_28', 'solution_35', 'solution_51', 'solution_22', 'solution_3']:
    row(vm / sc / 'traces_4RPS.json', f"VM {sc} 4", replicas(vm / sc), 4)
