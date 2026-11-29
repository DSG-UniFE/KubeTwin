# KubeTwin NOMS 2027 reproduction scripts

[Paper figures and source data](../noms_2027_results/README.md) are available in the
repository. The release asset `kubetwin-paper-reproduction.zip` contains the
frozen A/B/C datasets, the 18 evaluated checkpoints, and the inputs for all
144 H1/H2 rollouts. It includes the two materialized request traces and the
four MDN models used by the simulator. The bundle records the original
checkpoint digests and seals the portable copies, which use relative dataset
paths and contain the same learned tensors.

Run the examples from the repository root with Bash.

## Environment

The verification environment used Python 3.12, NumPy 2.5.3, pandas 3.0.6,
Matplotlib 3.11.2, PyTorch 2.14.0 (the CUDA 13.2 build, using CPU for
inference), and Transformers 4.57.3. The simulator used Ruby 3.3.12, Bundler
4.0.21, torch-rb 0.26.0, and LibTorch 2.14. Follow the
[KubeTwin setup instructions](../README.md#installing-torch-rb-libtorch) for
Ruby and LibTorch. Use a Python 3.12 virtual environment and install PyTorch
for your platform, then install the Python requirements for this pipeline.
Figures require NumPy, pandas, and Matplotlib.

```bash
python3.12 -m venv .venv
PYTHON="$PWD/.venv/bin/python"
"$PYTHON" -m pip install -r noms_2027_scripts/requirements-paper.txt
```

## Preference-switching figures

See the [Alibaba playbook](../alibaba_traces_modeling/README.md) for Tables I–II
and the service-time ECDF panels in Figure 2.

```bash
WORK="$PWD/paper_runs"
"$PYTHON" noms_2027_scripts/plot.py \
  --decisions noms_2027_results/data/holdout_decisions.csv --outdir "$WORK/figures"
```

The script writes PDF, SVG, PNG, and a CSV with the plotted series. Use
`--campaign-dir "$WORK/holdout"` to plot freshly audited results instead.

## Replay H1 and H2

Download the ZIP and its `.sha256` file from the release assets into
`paper_artifacts/`. Verify the ZIP from that directory before extracting it.
The commands below leave new outputs in `paper_runs/`.

```bash
(cd paper_artifacts && sha256sum -c kubetwin-paper-reproduction.zip.sha256)
BUNDLE="$WORK/input"
unzip -q paper_artifacts/kubetwin-paper-reproduction.zip -d "$BUNDLE"

"$PYTHON" noms_2027_scripts/evaluate.py prepare paper \
  --bundle "$BUNDLE" --output-dir "$WORK/holdout"

RUNNER=(--kubetwin-root "$PWD" --pipeline-dir "$PWD" --worker-python "$PYTHON")
for block in H1 H2; do
  "$PYTHON" noms_2027_scripts/evaluate.py run \
    --output-dir "$WORK/holdout/$block" "${RUNNER[@]}" --execute
  "$PYTHON" noms_2027_scripts/evaluate.py audit \
    --output-dir "$WORK/holdout/$block"
done
```

Without `--execute`, `run` performs a dry run. Add
`--case C_diversified:dt_context1:seed42 --scenario latency_to_cost` to the
H1 `run` command for a single-rollout smoke test. The complete audit expects
72 completed rollouts per block. H1 covers source windows 57–63 and H2
covers 293–299. Both blocks come from the same Alibaba trace family and use the
frozen synthetic mix transformation. Seeds index trained models. They do not
represent independent workloads.

## Retrain from the frozen datasets

See the [preference learning package](../preference_learning/README.md) for
model details and single-model training examples.

```bash
"$PYTHON" noms_2027_scripts/train.py \
  --dataset-root "$BUNDLE/datasets" \
  --feasibility-config "$BUNDLE/simulator/feasibility.json" \
  --output-dir "$WORK/models" --execute
```

The default protocol trains 36 jobs across three datasets, four model variants,
and three seeds. Omit `--execute` to inspect the plan. Add `--max-runs 1` for
a smoke test or to execute one new job at a time. To evaluate the new models,
pass `--checkpoints-root "$WORK/models"` to `evaluate.py prepare paper` and
choose a new output directory. Use the released checkpoints to replay the
paper's evaluated models.

## Local historical results

The original runs and source snapshots are in the Git-ignored
`experiment_archive/` on the machine where the experiments ran. The
`README_v2b_local.md` there describes the collection and prior campaign
commands. If `results` is absent, run
`ln -s experiment_archive/results results` from the repository root to restore
the paths expected by the original manifests. Git ignores this symlink.
Keep the original checkout location for historical absolute references.
The release bundle uses paths relative to its own root.

With the historical paths restored, maintainers can rebuild the candidate
asset using the following command.

```bash
"$PYTHON" noms_2027_scripts/prepare_data.py package-paper --output-dir paper_artifacts/new
```

For the local tests, run `"$PYTHON" -m unittest discover -s noms_2027_scripts/tests`.
Tests that use original stage fixtures require the local archive.
