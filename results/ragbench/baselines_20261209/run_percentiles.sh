#!/bin/zsh
# KubeTwin on the allocations measured in the baseline runs (default scheduler,
# topology spread), same model and seeds as the below-800-ms candidates
cd "$(dirname "$0")"
export RBENV_VERSION=3.3.9 BUNDLE_GEMFILE=$HOME/code/KubeTwin/Gemfile RAGBENCH_RPS=4
bundle exec ruby -I $HOME/code/KubeTwin/lib $HOME/code/KubeTwin/results/ragbench/opt3c_rps4/reeval/kt_percentiles.rb \
  $HOME/code/KubeTwin/examples/ragbench_3c_2rtt_client_edge4.conf allocations_measured.json 10 \
  kt_percentiles_measured.csv > kt_percentiles_measured.log 2>&1
echo "exit $?"
