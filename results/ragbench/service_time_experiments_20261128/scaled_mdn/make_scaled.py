"""Copies of the ragbench MDN weights with service times scaled by
f = mean self time in the VM runs / mean self time in the training data
(shift of log_pt_mean by ln f: the sampler draws in log space)."""
import json, math, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / 'code/KubeTwin/tools/mdn'))
from span_segments import load_level  # noqa: E402

SV = ["gateway", "embedder", "vector-search", "reranker", "llm-generate"]


def self_means(f):
    df, _ = load_level(Path(f), root_service="gateway")
    out = {}
    for s in SV:
        v = df[[c for c in df.columns if c.startswith(f"{s}.self")]].sum(axis=1).dropna()
        out[s] = v[v > 0].mean()
    return out


train = self_means(Path.home() / 'code/ragbench/data_bologna_20261106/ragbench/ragbench_halfrequests_1/data/baseline/traces_1RPS.json')
vm_dir = Path.home() / 'code/ragbench/data_bologna_round3vm_20261128/data_round3'
runs = [self_means(vm_dir / s / 'traces_4RPS.json') for s in ('solution_28', 'solution_35', 'solution_51', 'solution_22', 'solution_3')]
here = Path(__file__).parent
(here / 'mdn_models').mkdir(exist_ok=True)
for s in SV:
    vm = sum(r[s] for r in runs) / len(runs)
    f = vm / train[s]
    src = Path.home() / f'code/KubeTwin/mdn_models/ragbench_bologna_{s}_weights.json'
    d = json.load(open(src))
    d['scaler']['log_pt_mean'] += math.log(f)
    json.dump(d, open(here / 'mdn_models' / src.name, 'w'))
    print(f"{s}: training {train[s]:.1f} ms, VM {vm:.1f} ms, factor {f:.4f}")
