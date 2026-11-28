"""
Fit a mixture of lognormals (EM, i.e. a Gaussian mixture on log times) to
each ragbench service's processing time, from the same data as the MDNs
(train_ragbench.py: the baseline's 1-RPS traces, sum of a service's self
segments per request).

With a single RPS level the MDN's input is constant, so the MDN reduces to
one fixed mixture of 5 lognormals per service; this fits that mixture
directly. KubeTwin samples it with the conf key

    :lognormal_mixture => { pi: [...], mu_log: [...], sigma_log: [...] }

(log-seconds), the same sampler (MDNSampler) used for the MDNs.

Usage (from the KubeTwin root):
    python tools/mdn/fit_lognormal_mixture.py <ragbench data dir> [--k 5] [--seed 12345] [--out FILE]

Prints, per service, the mixture for k = 1..5 with its BIC, and writes the
mixtures with --k components to --out (JSON, default
tools/mdn/models/ragbench_lognormal_mixture_k<k>.json).
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
from sklearn.mixture import GaussianMixture

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from span_segments import load_level  # noqa: E402

SERVICES = ["gateway", "embedder", "vector-search", "reranker", "llm-generate"]


def processing_times(data_dir):
    df, _ = load_level(Path(data_dir) / "baseline" / "traces_1RPS.json", root_service="gateway")
    out = {}
    for s in SERVICES:
        cols = [c for c in df.columns if c.startswith(f"{s}.self")]
        v = df[cols].sum(axis=1).dropna()
        out[s] = (v[v > 0] / 1000.0).to_numpy()  # ms -> s
    return out


def fit(x, k, seed):
    g = GaussianMixture(n_components=k, covariance_type="full", n_init=10, random_state=seed)
    g.fit(np.log(x).reshape(-1, 1))
    order = np.argsort(-g.weights_)
    mix = {"pi": g.weights_[order].tolist(),
           "mu_log": g.means_[order, 0].tolist(),
           "sigma_log": np.sqrt(g.covariances_[order, 0, 0]).tolist()}
    return mix, g.bic(np.log(x).reshape(-1, 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("data_dir")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--seed", type=int, default=12345)
    ap.add_argument("--out")
    a = ap.parse_args()
    data = processing_times(a.data_dir)
    result = {}
    for s in SERVICES:
        x = data[s]
        print(f"{s}: {len(x)} samples, mean {x.mean()*1000:.1f} ms, p99 {np.quantile(x, .99)*1000:.1f} ms")
        for k in range(1, 6):
            mix, bic = fit(x, k, a.seed)
            comps = " + ".join(f"{w:.2f}xLN({np.exp(m)*1000:.1f} ms, {sg:.3f})"
                               for w, m, sg in zip(mix["pi"], mix["mu_log"], mix["sigma_log"]))
            print(f"  k={k} BIC {bic:8.1f}  {comps}")
            if k == a.k:
                result[s] = mix
    out = Path(a.out) if a.out else HERE / "models" / f"ragbench_lognormal_mixture_k{a.k}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1))
    print(f"written {out}")


if __name__ == "__main__":
    main()
