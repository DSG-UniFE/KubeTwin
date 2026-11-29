"""Reproduce the Alibaba service characterization and MDN fidelity results."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from scipy import stats
from torch import nn

REFERENCE = Path(__file__).resolve().with_name("reference")
PAPER_LABELS = {"S0": "S0", "S1": "S1", "S3": "S2", "S4": "S3"}
SEED = 42
N_COMPONENTS = 5
HIDDEN_SIZE = 128
DROPOUT_P = 0.0
SIGMA_OFFSET = 1.0001
SIGMA_EPS = 1e-5
LOG_US_TO_S = np.log(1e6)
TIME_FLOOR_S = 1e-6


class KubeTwinMDN(nn.Module):
    def __init__(self):
        super().__init__()

        self.hidden = nn.Sequential(
            nn.Linear(1, HIDDEN_SIZE),           # hidden.0
            nn.ReLU(),                           # hidden.1
            nn.Dropout(DROPOUT_P),               # hidden.2
            nn.Linear(HIDDEN_SIZE, HIDDEN_SIZE), # hidden.3
            nn.ReLU(),                           # hidden.4
            nn.Dropout(DROPOUT_P),               # hidden.5
            nn.Linear(HIDDEN_SIZE, HIDDEN_SIZE), # hidden.6
            nn.ReLU(),                           # hidden.7
            nn.Dropout(DROPOUT_P),               # hidden.8
        )

        self.pi_head = nn.Linear(HIDDEN_SIZE, N_COMPONENTS)
        self.mu_head = nn.Linear(HIDDEN_SIZE, N_COMPONENTS)
        self.sigma_head = nn.Linear(HIDDEN_SIZE, N_COMPONENTS)

    def forward(self, x):
        h = self.hidden(x)
        pi = torch.softmax(self.pi_head(h), dim=-1)
        mu = self.mu_head(h)
        sigma_raw = self.sigma_head(h)
        sigma = torch.abs(
            sigma_raw + SIGMA_OFFSET
        ).clamp_min(SIGMA_EPS)

        return pi, mu, sigma, sigma_raw


def normalize_runtime_rps(rps, scaler):
    denom = scaler["rps_max"] - scaler["rps_min"]
    if abs(denom) < 1e-8:
        return 0.0

    # Current KubeTwin guard: prevent uncontrolled extrapolation.
    return float(np.clip(
        (float(rps) - scaler["rps_min"]) / denom,
        0.0,
        1.0,
    ))


def predict_params(result, mdn_rps, clamp_runtime=False):
    scaler = result["scaler"]

    if clamp_runtime:
        rps_norm = normalize_runtime_rps(mdn_rps, scaler)
    else:
        rps_norm = (
            (float(mdn_rps) - scaler["rps_min"])
            / (scaler["rps_max"] - scaler["rps_min"])
        )

    x = torch.tensor(
        [[rps_norm]],
        dtype=torch.float32,
        device=next(result["model"].parameters()).device,
    )

    with torch.no_grad():
        pi, mu_std, sigma_std, sigma_raw = result["model"](x)

    pi = pi[0].cpu().numpy().astype(float)
    mu_std = mu_std[0].cpu().numpy().astype(float)
    sigma_std = sigma_std[0].cpu().numpy().astype(float)
    sigma_raw = sigma_raw[0].cpu().numpy().astype(float)

    mu_log_us = (
        mu_std * scaler["log_pt_std"]
        + scaler["log_pt_mean"]
    )
    sigma_log = sigma_std * abs(scaler["log_pt_std"])

    return {
        "pi": pi,
        "mu_std": mu_std,
        "sigma_std": sigma_std,
        "sigma_raw": sigma_raw,
        "mu_log_us": mu_log_us,
        "sigma_log": sigma_log,
    }


def runtime_gaussian_params(params):
    mu_log_s = params["mu_log_us"] - LOG_US_TO_S
    sigma_log = params["sigma_log"]

    mean_s = np.exp(
        mu_log_s + 0.5 * sigma_log**2
    )

    var_s = (
        (np.exp(sigma_log**2) - 1.0)
        * np.exp(2.0 * mu_log_s + sigma_log**2)
    )

    sd_s = np.sqrt(np.maximum(var_s, 0.0))

    return params["pi"], mean_s, sd_s


def sample_runtime_ms(n, params, rng):
    pi, mean_s, sd_s = runtime_gaussian_params(params)

    components = rng.choice(
        len(pi),
        size=n,
        p=pi / pi.sum(),
    )

    samples_s = rng.normal(
        mean_s[components],
        sd_s[components],
    )

    # Match the simulator-side non-negative processing-time guard.
    samples_s = np.maximum(samples_s, TIME_FLOOR_S)

    return samples_s * 1000.0

def split_windows(windows, seed=SEED):
    shuffled = np.sort(np.unique(windows))
    np.random.default_rng(seed).shuffle(shuffled)
    n_test = max(1, int(round(0.15 * len(shuffled))))
    n_validation = n_test
    n_train = len(shuffled) - n_test - n_validation
    if n_train < 1:
        raise ValueError("Need separate train, validation and test windows")
    return {
        "train": set(shuffled[:n_train]),
        "validation": set(shuffled[n_train:n_train + n_validation]),
        "test": set(shuffled[n_train + n_validation:]),
    }


def load_model(path, device="cpu"):
    checkpoint = torch.load(path, map_location=device, weights_only=True)
    model = KubeTwinMDN().to(device)
    model.load_state_dict(checkpoint["state_dict"])
    model.eval()
    return {"model": model, "scaler": checkpoint["scaler"], "config": checkpoint["config"]["training"]}


def observation_counts(service_datasets):
    columns = ["window_timestamp", "mdn_rps", "t_ms"]
    return pd.concat(
        [dataset.groupby(columns, sort=True).size().rename("count").reset_index().assign(alias=alias)
         for alias, dataset in service_datasets.items()],
        ignore_index=True,
    )[["alias", *columns, "count"]]


def plot_ecdf(alias, observed, mixtures, figures):
    import matplotlib.pyplot as plt

    PNG_DPI = 600
    plt.style.use("ggplot")

    plt.rcParams.update({
        "figure.figsize": (5.0, 3.6),
        "figure.dpi": 120,
        "savefig.dpi": PNG_DPI,
        "font.family": "sans-serif",
        "font.sans-serif": ["Arial", "Helvetica", "Liberation Sans", "DejaVu Sans"],
        "font.size": 11,
        "text.color": "black",
        "axes.labelsize": 18,
        "axes.labelcolor": "black",
        "axes.titlesize": 18,
        "legend.fontsize": 15,
        "xtick.labelsize": 15,
        "xtick.color": "black",
        "ytick.labelsize": 15,
        "ytick.color": "black",
        "lines.linewidth": 7.0,
        "axes.linewidth": 0.8,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
    })

    def cdf(x):
        values = np.zeros(len(x), dtype=float)
        for n, (pi, mean_s, sd_s) in mixtures:
            components = stats.norm.cdf(x[:, None], loc=mean_s * 1000, scale=np.maximum(sd_s * 1000, 1e-12))
            values += (n / len(observed)) * (components * (pi / pi.sum())).sum(axis=1)
        return np.where(x < TIME_FLOOR_S * 1000, 0.0, np.clip(values, 0.0, 1.0))

    xmax = max(float(np.quantile(observed, 0.995)), float(np.median(observed)), 1.0)
    for _ in range(30):
        if cdf(np.array([xmax]))[0] >= 0.995:
            break
        xmax *= 1.5
    xmax *= 1.05
    grid = np.linspace(0, xmax, 2000)
    fig, ax = plt.subplots()
    ax.step(np.sort(observed), np.arange(1, len(observed) + 1) / len(observed),
            where="post", label="Alibaba", linewidth=2.8, color="navy")
    ax.plot(grid, cdf(grid), linestyle="--", label="KubeTwin", linewidth=2.8, color="lightseagreen")
    ax.set(xlim=(0, xmax), ylim=(0, 1.01), facecolor="white",
           xlabel=r"Processing time $T_{\mathrm{ms}}$ (ms)", ylabel="ECDF")
    ax.legend(loc="lower right", frameon=True)
    ax.grid(axis="y", linestyle=(0, (4, 4)), linewidth=0.8, color="#D5D9DE")
    ax.grid(axis="x", visible=False)
    fig.tight_layout()
    stem = figures / f"service_time_ecdf_{PAPER_LABELS[alias]}"
    for suffix in (".pdf", ".png"):
        fig.savefig(stem.with_suffix(suffix), bbox_inches="tight", dpi=PNG_DPI)
    plt.close(fig)


def reproduce(observations, models, output):
    """Write Tables I–II, window-level metrics and the four panels of Figure 2."""
    if set(observations["alias"]) != set(PAPER_LABELS) or set(models) != set(PAPER_LABELS):
        raise ValueError("Expected observations and models for all four Alibaba services")
    if (not np.isfinite(observations[["mdn_rps", "t_ms", "count"]]).all().all()
            or (observations[["mdn_rps", "t_ms", "count"]] <= 0).any().any()
            or (observations["count"] % 1 != 0).any()):
        raise ValueError("Expected positive, finite RPS and service times with integer counts")

    summary, window_metrics, splits, panels = [], [], [], []
    for alias, paper_label in PAPER_LABELS.items():
        frame = observations.loc[observations["alias"] == alias]
        windows = split_windows(frame["window_timestamp"])
        if tuple(map(len, windows.values())) != (34, 8, 8):
            raise ValueError(f"{alias}: expected the paper's 34/8/8 split")
        for split, timestamps in windows.items():
            splits.extend({"service": paper_label, "simulator_alias": alias, "window_timestamp": t, "split": split}
                          for t in sorted(timestamps))

        values = np.repeat(frame["t_ms"].to_numpy(), frame["count"].to_numpy(dtype=int))
        p50, p95, p99 = np.percentile(values, [50, 95, 99])
        summary.append(dict(service=paper_label, simulator_alias=alias, samples=len(values),
                            rps_per_container_min=frame["mdn_rps"].min(),
                            rps_per_container_max=frame["mdn_rps"].max(),
                            p50_ms=p50, p95_ms=p95, p99_ms=p99))
        rng = np.random.default_rng(SEED + 200)
        mixtures, observed_parts = [], []
        for timestamp, group in frame[frame["window_timestamp"].isin(windows["test"])].groupby("window_timestamp"):
            if group["mdn_rps"].nunique() != 1:
                raise ValueError(f"{alias}: inconsistent RPS at window {timestamp}")
            rps = group["mdn_rps"].iloc[0]
            observed = np.repeat(group["t_ms"].to_numpy(), group["count"].to_numpy(dtype=int))
            params = predict_params(models[alias], rps, clamp_runtime=True)
            sample = sample_runtime_ms(len(observed), params, rng)
            errors = np.abs(np.percentile(observed, [50, 95, 99]) - np.percentile(sample, [50, 95, 99]))
            window_metrics.append(dict(service=paper_label, simulator_alias=alias, window_timestamp=timestamp,
                                       rps_per_container=rps, samples=len(observed),
                                       ks=stats.ks_2samp(observed, sample).statistic,
                                       abs_p50_error_ms=errors[0], abs_p95_error_ms=errors[1],
                                       abs_p99_error_ms=errors[2]))
            observed_parts.append(observed)
            mixtures.append((len(observed), runtime_gaussian_params(params)))
        panels.append((alias, np.concatenate(observed_parts), mixtures))

    data = output / "data"
    figures = output / "figures"
    output.mkdir(parents=True, exist_ok=False)
    data.mkdir()
    figures.mkdir()
    pd.DataFrame(summary).to_csv(data / "service_characterization.csv", index=False)
    pd.DataFrame(splits).to_csv(data / "mdn_window_splits.csv", index=False)
    metrics = pd.DataFrame(window_metrics)
    metrics.to_csv(data / "mdn_test_metrics_by_window.csv", index=False)
    columns = ["ks", "abs_p50_error_ms", "abs_p95_error_ms", "abs_p99_error_ms"]
    grouped = metrics.groupby(["service", "simulator_alias"])
    totals = grouped["samples"].sum()
    totals.to_frame().join(grouped[columns].median()).reset_index().to_csv(data / "mdn_accuracy.csv", index=False)
    for alias, values, mixtures in panels:
        plot_ecdf(alias, values, mixtures, figures)


def runtime_rps_accuracy(observed, plan):
    """Compare the logged estimator with the 60-second moving-average target."""
    plan = plan.sort_values("simulation_window")
    starts = 2.0 + plan["simulation_window"].to_numpy() * 60.0
    ends = starts + 60.0
    rows = []
    for alias, label in PAPER_LABELS.items():
        group = observed.loc[observed["service"] == f"alibaba_{alias}"]
        times = group["simulation_time_s"].to_numpy()[:, None]
        overlaps = np.maximum(0, np.minimum(times, ends) - np.maximum(times - 60.0, starts))
        if group.empty or (overlaps.sum(axis=1) <= 0).any():
            raise ValueError(f"{alias}: runtime observations lack a matching workload interval")
        target = overlaps @ plan[f"{alias}_container_rps"].to_numpy() / overlaps.sum(axis=1)
        error = group["current_rps_mean"].to_numpy() - target
        rows.append(dict(service=label, simulator_alias=alias, samples=len(error),
                         mae_rps=np.abs(error).mean(), rmse_rps=np.sqrt(np.mean(error**2)),
                         mape_percentage=100 * np.mean(np.abs(error / target))))
    return pd.DataFrame(rows)


def main():
    import matplotlib

    matplotlib.use("Agg")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="New directory for tables and figures")
    args = parser.parse_args()
    observations = pd.read_csv(REFERENCE / "aligned_observation_counts.csv.gz", float_precision="round_trip")
    models = {alias: load_model(REFERENCE / "models" / f"{alias}.pt") for alias in PAPER_LABELS}
    runtime = pd.read_csv(REFERENCE / "runtime_rps_observations.csv", float_precision="round_trip")
    workload = pd.read_csv(REFERENCE / "runtime_rps_window_plan.csv", float_precision="round_trip")
    runtime_metrics = runtime_rps_accuracy(runtime, workload)
    reproduce(observations, models, args.output_dir)
    runtime_metrics.to_csv(args.output_dir / "data/runtime_rps_accuracy.csv", index=False)
    print(f"Tables I–II and Figure 2 written to {args.output_dir}")


if __name__ == "__main__":
    main()
