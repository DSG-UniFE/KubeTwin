# Alibaba trace modeling for KubeTwin

[Tables I–II and Figure 2](../noms_2027_results/README.md#service-time-validation-figure-2)
cover the four services retained for the compact application. The simulator
aliases S0, S1, S3, and S4 correspond to S0, S1, S2, and S3 in the paper.

## Rebuild the published outputs

Run from the repository root with Python 3.12.

```bash
python -m pip install -r alibaba_traces_modeling/requirements.txt
python alibaba_traces_modeling/reproduce.py --output-dir paper_runs/alibaba-fidelity
```

The command reads the frozen PyTorch checkpoints, counts of aligned
observations by service, window, and processing time, and the runtime RPS
observations and targets. The counts preserve all 598,994 processing-time
observations across 50 windows without storing individual request identifiers.
Seed 42 reconstructs the 34/8/8 window split. The CLI writes both tables,
the split, per-window MDN metrics, the runtime RPS error summary, and the four
ECDF panels. Use a new output directory for each run.

Table II uses runtime Gaussian-mixture samples, drawn with seed 242 in
chronological order for each service. The table reports the medians across the
eight test windows. Figure 2 pools empirical observations from those windows
and weights the analytic runtime CDFs by each window's sample count. This
matches the plotting procedure used for the submitted panels.

## Rebuild from the raw traces

Use [the consolidated v5 playbook](playbook.ipynb) from this directory.
The trace inputs are partitions 0–9 for each of the two required datasets:

```text
data/
  MSCallGraph/MSCallGraph_0.csv ... MSCallGraph_9.csv
  MSRTQps/MSRTQps_0.csv       ... MSRTQps_9.csv
```

The [Alibaba Cluster Trace source](https://github.com/alibaba/clusterdata/tree/master/cluster-trace-microservices-v2021)
provides the trace archives and the citation for Luo et al., *Characterizing
Microservice Dependency and Performance: Alibaba Trace Analysis*, SoCC 2021.
Use the first ten archives from each listed dataset. Set
`KUBETWIN_ALIBABA_DATA` if the extracted CSVs are in another directory.

In a Jupyter kernel with the dependencies above, run the cells in order.
By default, the notebook verifies the training scalers against the aligned
observations and loads the published checkpoints. Set
`KUBETWIN_ALIBABA_RETRAIN=1` before starting the kernel to train the MDNs with
the original v5 settings. The notebook generates the dynamic request stream
and KubeTwin configurations in `generated/`. Set
`KUBETWIN_ALIBABA_OUTPUT` to choose a different output root. The final cell
writes Tables I–II and Figure 2 under `generated/paper/`.

The verified dynamic run produced 2,170,603 requests and an identical request
CSV to the original. The 30-second configured-RPS smoke test and 90-second
runtime-estimator smoke test closed all requests with zero mean queue time.
The local replay counted 176,223 and 704,856 requests respectively, compared
with 176,225 and 704,855 in the submitted text. To generate the 90-second
configuration, use `KUBETWIN_ALIBABA_SMOKE_SECONDS=90` and
`KUBETWIN_ALIBABA_CONFIGURED_RPS=0` in the configuration-generation cell.
The generated `alibaba_compact_multiservice_smoke.conf` can be passed to
`bundle exec ruby -Ilib bin/kube_twin` from the repository root. Set
`KUBETWIN_FINAL_ALLOCATION_DIR` to an existing output directory to keep the
allocation file with the run.

Earlier notebooks, diagnostics, figures and output trees are retained locally
under `experiment_archive/alibaba_traces_modeling/`. Only the consolidated
playbook is needed for the raw-trace workflow.
