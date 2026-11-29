"""Generate the paper's four H1/H2 switching panels and common legend."""

from __future__ import annotations

import argparse
from pathlib import Path
import zipfile

import matplotlib
matplotlib.use("Agg")  # No display server needed
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import FormatStrFormatter, MaxNLocator
import numpy as np
import pandas as pd

# A ggplot2-inspired qualitative palette; also distinct markers/line styles.
SCENARIOS = {
    "constant_latency": {"label": "Constant latency", "color": "darkgreen", "marker": "o", "ls": "-"},
    "constant_cost":    {"label": "Constant cost",    "color": "darkmagenta", "marker": "s", "ls": "--"},
    "latency_to_cost":  {"label": "Latency → Cost",  "color": "goldenrod", "marker": "D", "ls": "-"},
}
METRICS = {
    "mean_ttr_ms": {"name": "mean_ttr", "ylabel": "Mean response time (ms)"},
    "cost_cu":     {"name": "placement_cost", "ylabel": "Placement cost (CU)"},
}
SEEDS = (42, 123, 777)
STEPS = (0, 1, 2, 3, 4)
HOLDOUTS = ("H1", "H2")
PNG_DPI = 600

plt.style.use("ggplot")  # Built-in Matplotlib ggplot aesthetic; no R required.
plt.rcParams.update({
    "figure.figsize": (5.0, 3.6),
    "figure.dpi": 120,
    "savefig.dpi": PNG_DPI,
    "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "Helvetica", "Liberation Sans", "DejaVu Sans"],
    "font.size": 11,
    "text.color": "black",
    "axes.labelsize": 10,
    "axes.labelcolor": "black",
    "axes.titlesize": 10,
    "axes.titlecolor": "black",
    "legend.fontsize": 15,
    "legend.labelcolor": "black",
    "xtick.labelsize": 12,
    "xtick.color": "black",
    "ytick.labelsize": 12,
    "ytick.color": "black",
    "lines.linewidth": 7.0,
    "axes.linewidth": 0.8,
    "pdf.fonttype": 42,
    "ps.fonttype": 42,
})


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sources = p.add_mutually_exclusive_group(required=True)
    sources.add_argument("--archive", type=Path, help="ZIP with the H1/H2 campaign reports")
    sources.add_argument("--campaign-dir", type=Path, help="Directory containing both H1 and H2 campaign reports")
    sources.add_argument("--decisions", type=Path, help="Combined paper CSV with a holdout column")
    p.add_argument("--outdir", type=Path, required=True)
    p.add_argument("--arm", default="C_diversified", choices=["A_original", "B_scaled", "C_diversified"])
    p.add_argument("--model", default="dt_context1", help="Usually dt_context1")
    p.add_argument("--width", type=float, default=3.40, help="Panel width (inches)")
    p.add_argument("--height", type=float, default=2.55, help="Panel height (inches)")
    p.add_argument("--dpi", type=int, default=300)
    p.add_argument("--legend", choices=["first", "all", "none"], default="first",
                   help="Legend on first panel, every panel or no panel. A separate legend-only file is always created.")
    p.add_argument("--independent-ylimits", action="store_true",
                   help="Fit each panel's y-axis independently (default: same scale for H1/H2 of each metric).")
    return p.parse_args()


def read_holdout(source: Path, holdout: str) -> pd.DataFrame:
    report = f"{holdout}/reports/stage510d2_decisions.csv"
    if source.is_dir():
        df = pd.read_csv(source / report)
    else:
        with zipfile.ZipFile(source) as archive:
            matches = [name for name in archive.namelist() if name == report or name.endswith("/" + report)]
            if len(matches) != 1:
                raise ValueError(f"Expected one {holdout} decisions CSV in archive, found {len(matches)}")
            with archive.open(matches[0]) as handle:
                df = pd.read_csv(handle)
    required = {"arm", "model", "scenario", "seed", "step", "mean_ttr_ms", "cost_cu"}
    missing = required.difference(df.columns)
    if missing:
        raise ValueError(f"{holdout} decisions CSV missing columns: {sorted(missing)}")
    return df.assign(holdout=holdout)


def load_summary(source: Path, arm: str, model: str, *, decisions=False) -> pd.DataFrame:
    if decisions:
        raw = pd.read_csv(source)
        required = {"holdout", "arm", "model", "scenario", "seed", "step", "mean_ttr_ms", "cost_cu"}
        if not required <= set(raw.columns):
            raise ValueError(f"Decisions CSV missing columns: {sorted(required - set(raw.columns))}")
    else:
        raw = pd.concat([read_holdout(source, holdout) for holdout in HOLDOUTS], ignore_index=True)
    raw = raw.loc[
        raw["holdout"].isin(HOLDOUTS) &
        (raw["arm"] == arm) &
        (raw["model"] == model) &
        raw["scenario"].isin(SCENARIOS) &
        raw["seed"].isin(SEEDS) &
        raw["step"].isin(STEPS)
    ].copy()

    # Every seed should contribute exactly one trajectory point per scenario and step.
    key = ["holdout", "scenario", "seed", "step"]
    if raw.duplicated(key).any():
        raise ValueError(f"More than one record per {key}; ensure one trajectory per seed/scenario.")
    expected = pd.MultiIndex.from_product(
        [HOLDOUTS, SCENARIOS.keys(), SEEDS, STEPS], names=key
    )
    seen = pd.MultiIndex.from_frame(raw[key])
    missing = expected.difference(seen)
    if len(missing):
        raise ValueError(f"Missing {len(missing)} records (first missing: {list(missing)[:3]})")
    if not np.isfinite(raw[["mean_ttr_ms", "cost_cu"]].to_numpy(dtype=float)).all():
        raise ValueError("Non-finite response-time or placement-cost values.")

    # pandas std() defaults to sample standard deviation (ddof=1).
    out = (raw.groupby(["holdout", "scenario", "step"], sort=False)
           .agg(mean_ttr_ms_mean=("mean_ttr_ms", "mean"),
                mean_ttr_ms_std=("mean_ttr_ms", "std"),
                cost_cu_mean=("cost_cu", "mean"),
                cost_cu_std=("cost_cu", "std"),
                n_seeds=("seed", "nunique"))
           .reset_index())
    if not (out["n_seeds"] == len(SEEDS)).all():
        raise ValueError("Not every line has exactly three seeds.")
    return out


def make_legend_handles():
    return [Line2D([0], [0], color=cfg["color"], linestyle=cfg["ls"],
                   marker=cfg["marker"], markersize=4, linewidth=1.5,
                   label=cfg["label"]) for cfg in SCENARIOS.values()]


def axis_limits(df: pd.DataFrame, col: str) -> tuple[float, float]:
    vals = np.concatenate([df[col + "_mean"].to_numpy() - df[col + "_std"].to_numpy(),
                           df[col + "_mean"].to_numpy() + df[col + "_std"].to_numpy()])
    lo, hi = float(np.min(vals)), float(np.max(vals))
    pad = max((hi - lo) * 0.07, 1e-5 if col == "cost_cu" else 0.2)
    return max(0.0, lo - pad), hi + pad


def draw_panel(data: pd.DataFrame, holdout: str, metric: str,
               y_lim: tuple[float, float] | None, with_legend: bool,
               width: float, height: float) -> plt.Figure:
    fig, ax = plt.subplots(figsize=(width, height))
    sub = data[data["holdout"] == holdout]
    for scenario, conf in SCENARIOS.items():
        r = sub[sub["scenario"] == scenario].sort_values("step")
        x = r["step"].to_numpy(dtype=float)
        mu = r[f"{metric}_mean"].to_numpy(dtype=float)
        sd = r[f"{metric}_std"].to_numpy(dtype=float)
        ax.fill_between(x, mu - sd, mu + sd, color=conf["color"], alpha=0.18,
                        linewidth=0, zorder=2)
        ax.plot(x, mu, label=conf["label"], color=conf["color"], linestyle=conf["ls"],
                marker=conf["marker"], markersize=3.9, linewidth=2.0, zorder=3)

    ax.axvline(2, linestyle=":", color="#444444", linewidth=2.5, zorder=1)
    ax.set_xticks(STEPS)
    ax.set_xlim(-0.12, 4.12)
    ax.set_xlabel("Decision step")
    ax.set_ylabel(METRICS[metric]["ylabel"])
    if y_lim is not None:
        ax.set_ylim(*y_lim)
    if metric == "cost_cu":
        ax.yaxis.set_major_formatter(FormatStrFormatter("%.3f"))
    else:
        ax.yaxis.set_major_locator(MaxNLocator(nbins=6))

    ax.set_facecolor("white")

    ax.grid(axis="y", linestyle=(0, (4, 4)), linewidth=0.8, color="#D5D9DE")
    ax.grid(axis="x", visible=False)

    ax.set_axisbelow(True)
    # No axes titles; H1/H2 and metric are intended to appear in LaTeX subcaptions.
    if with_legend:
        ax.legend(handles=make_legend_handles(), loc="upper center",
                  bbox_to_anchor=(0.5, 1.24), ncol=2, frameon=False,
                  fontsize=7.2, handlelength=2.4, columnspacing=1.3,
                  handletextpad=0.5, borderaxespad=0.0)
    fig.tight_layout(pad=0.65)
    return fig


def save_fig(fig: plt.Figure, basename: Path, dpi: int, has_legend: bool):
    basename.parent.mkdir(parents=True, exist_ok=True)
    # Bbox expansion preserves a legend placed just above the axes.
    for fmt in ("pdf", "svg", "png"):
        fig.savefig(basename.with_suffix("." + fmt), format=fmt, dpi=dpi,
                    bbox_inches="tight", pad_inches=0.055)
    plt.close(fig)


def export_legend(outdir: Path, dpi: int):
    handles = make_legend_handles()
    fig = plt.figure(figsize=(6.3, 0.42))
    fig.legend(handles=handles, loc="center", ncol=3, frameon=False,
               fontsize=9.0, handlelength=2.4, columnspacing=1.8)
    for ext in ("pdf", "svg", "png"):
        fig.savefig(outdir / ("legend_only." + ext), dpi=dpi, bbox_inches="tight",
                    pad_inches=0.035)
    plt.close(fig)


def main():
    args = parse_args()
    summary = load_summary(args.archive or args.campaign_dir or args.decisions, args.arm, args.model,
                           decisions=args.decisions is not None)
    args.outdir.mkdir(parents=True, exist_ok=False)
    summary.to_csv(args.outdir / "DT_C_H1_H2_mean_std_by_step.csv", index=False)

    for metric, meta in METRICS.items():
        common_limits = None if args.independent_ylimits else axis_limits(summary, metric)
        for holdout in HOLDOUTS:
            show_legend = args.legend == "all" or (args.legend == "first" and holdout == "H1" and metric == "mean_ttr_ms")
            fig = draw_panel(summary, holdout, metric, common_limits,
                             show_legend, args.width, args.height)
            stem = f"{holdout}_{meta['name']}"
            save_fig(fig, args.outdir / stem, args.dpi, show_legend)
            print(f"Saved {stem}.pdf/.svg/.png")
    export_legend(args.outdir, args.dpi)
    print(f"Saved legend_only.pdf/.svg/.png, summary CSV in {args.outdir.resolve()}")
    print("Note: all three seeds are visualized descriptively, including any excluded from strict paired comparisons.")


if __name__ == "__main__":
    main()
