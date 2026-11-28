"""Per-service processing time (sum of self segments, the MDN target) and
per-call req/resp segments: training baseline vs multi-cluster VM runs."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / 'code/KubeTwin/tools/mdn'))
from span_segments import load_level  # noqa: E402

SV = ["gateway", "embedder", "vector-search", "reranker", "llm-generate"]


def summary(f, label):
    df, _ = load_level(Path(f), root_service="gateway")
    row = []
    for s in SV:
        cols = [c for c in df.columns if c.startswith(f"{s}.self")]
        v = df[cols].sum(axis=1).dropna()
        v = v[v > 0]
        row.append(f"{s} {v.mean():6.1f}/{v.median():6.1f}")
    print(f"{label:28s} " + "  ".join(row))
    net = [c for c in df.columns if c.endswith('.req') or c.endswith('.resp')]
    print(f"{'':28s} " + "  ".join(f"{c} {df[c].median():.1f}" for c in sorted(net)))


base = Path.home() / 'code/ragbench/data_bologna_20261106/ragbench/ragbench_halfrequests_1/data'
summary(base / 'baseline/traces_1RPS.json', 'baseline 1 RPS (training)')
summary(base / 'baseline/traces_2RPS.json', 'baseline 2 RPS')
vm = Path.home() / 'code/ragbench/data_bologna_round3vm_20261128/data_round3'
for s in ['solution_28', 'solution_35', 'solution_51', 'solution_22', 'solution_3']:
    summary(vm / s / 'traces_4RPS.json', f'VM {s}')
