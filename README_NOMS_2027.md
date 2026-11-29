# Reproduce the KubeTwin NOMS 2027 paper

The workflow aligns Alibaba CallGraph and MSRTQps observations, fits
service-time models, and generates a workload for KubeTwin. Placement
trajectories collected in KubeTwin form the offline datasets A/B/C. The
trained policies are then evaluated on the temporal holdouts H1 and H2.

- [Published figures, tables, and source CSVs](noms_2027_results/README.md)
- [Alibaba trace modeling and the v5 playbook](alibaba_traces_modeling/README.md)
- [Policy training and holdout replay](noms_2027_scripts/README.md)
- [KubeTwin setup and usage](README.md)

## 1. Set up the environment

Run the commands from the repository root in Bash. Use a fresh `WORK` directory
for each reproduction. For simulator runs, install the Ruby dependencies and
LibTorch as described in the [KubeTwin setup guide](README.md#installing-torch-rb-libtorch).

```bash
python3.12 -m venv .venv
PYTHON="$PWD/.venv/bin/python"
"$PYTHON" -m pip install -r alibaba_traces_modeling/requirements.txt \
  -r noms_2027_scripts/requirements-paper.txt

WORK="$PWD/paper_runs/reproduction"
mkdir -p "$WORK"
```

## 2. Regenerate the figures and tables

The first command rebuilds Tables I–II and the four service-time ECDF panels
of Figure 2 from the frozen Alibaba inputs. The second redraws Figure 3 from
the published decision-level CSV. The [results index](noms_2027_results/README.md#tables)
describes the CSVs and aggregations for Tables III–V.

```bash
"$PYTHON" alibaba_traces_modeling/reproduce.py \
  --output-dir "$WORK/alibaba-fidelity"

"$PYTHON" noms_2027_scripts/plot.py \
  --decisions noms_2027_results/data/holdout_decisions.csv \
  --outdir "$WORK/switching-figures"
```

To rebuild the service models and workload from raw traces, put partitions
0–9 of each input table under `alibaba_traces_modeling/data/` and run
[the playbook](alibaba_traces_modeling/playbook.ipynb) from that directory.
The [trace guide](alibaba_traces_modeling/README.md#rebuild-from-the-raw-traces)
gives the filenames, output locations, and opt-in MDN training setting.

## 3. Replay the holdout experiments

Put `kubetwin-paper-reproduction.zip` and its `.sha256` file in
`paper_artifacts/`. The bundle supplies the frozen A/B/C datasets, the 18
evaluated checkpoints, the materialized H1/H2 workloads, and the simulator
inputs. Prepare both campaigns with the commands below.

```bash
BUNDLE="$WORK/input"
(cd paper_artifacts && sha256sum -c kubetwin-paper-reproduction.zip.sha256) &&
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

Each block has 72 rollouts. For a single-run check, use H1 with
`--case C_diversified:dt_context1:seed42 --scenario latency_to_cost`.
Use `plot.py --campaign-dir "$WORK/holdout"` with a new output directory to
draw Figure 3 from a completed and audited replay.

## 4. Retrain the placement policies

Use the datasets extracted in step 3 to train all 36 jobs. To replay with
those checkpoints, run `evaluate.py prepare paper` again with
`--checkpoints-root "$WORK/models"` and a new campaign directory.

```bash
"$PYTHON" noms_2027_scripts/train.py \
  --dataset-root "$BUNDLE/datasets" \
  --feasibility-config "$BUNDLE/simulator/feasibility.json" \
  --output-dir "$WORK/models" --execute
```

The [scripts guide](noms_2027_scripts/README.md#local-historical-results) describes
the earlier collection campaigns and the local archive used to build the
frozen datasets.
