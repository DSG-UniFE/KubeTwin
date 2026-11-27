#!/bin/zsh
# candidates with k6 on Elisa's laptop: client-side TTR + laptop<->cluster1
# path (client_connect_time 30.1 ms, fixed in round 2, not refitted). The
# candidates fit the edges at 7000m too, so the capacity does not matter.
cd "$(dirname "$0")/.."
export RBENV_VERSION=3.3.9 BUNDLE_GEMFILE=$HOME/code/KubeTwin/Gemfile RAGBENCH_RPS=4
bundle exec ruby -I $HOME/code/KubeTwin/lib $HOME/code/KubeTwin/results/ragbench/opt3c_rps4/reeval/kt_percentiles.rb \
  $HOME/code/KubeTwin/examples/ragbench_3c_2rtt_laptop.conf allocations_bologna_edge4_rps4.json 10 \
  reeval/kt_percentiles_candidates_laptop.csv > reeval/kt_percentiles_laptop.log 2>&1
echo "exit $?"
