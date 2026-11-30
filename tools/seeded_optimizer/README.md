# NSGA-II with heuristic placements in the initial population (prototype)

`bin/optimizer_optimuum` starts NSGA-II from a random population. This
prototype starts it from a population that also contains the placements of
simple heuristics, so that the search begins from known reasonable
solutions and from the extremes of the spreading objective (everything
concentrated, everything spread). The rest of the search is the same:
`KOptimizerMultiobjective`'s chromosome, objectives (mean TTR, normalized
Gini of the replica spreading, total replicas) and simulation.

- `heuristics.rb`: placement heuristics that read clusters, capacities
  (CPU of the cluster / CPU request of a pod) and services from the
  KubeTwin configuration:
  - `colocation`: fill the clusters in order (the first one is where the
    load enters), service after service;
  - `spread`: replicas of each service round-robin over the clusters
    (maxSkew 1);
  - `default`: approximation of the Kubernetes scheduler (LeastAllocated):
    each pod to the cluster with the highest free fraction of its capacity;
  - `karmada_aggregated`: one Karmada PropagationPolicy per service
    (Divided, Aggregated): as few clusters as possible, the one with most
    room first.

  `Heuristics.encode` turns an allocation into the optimizer's chromosome.
- `seeded_optimizer.rb`: subclass of `KUBETWIN::KOptimizerMultiobjective`.
  The initial population holds every heuristic for a set of replica vectors
  (`REPLICA_VECTORS`, gateway 3..7 with the other services at 3, plus a few
  with more downstream replicas: 32 distinct placements for ragbench), the
  rest random; it is passed to mhl's `start_population`. `--no-seed` gives a
  fully random initial population drawn the same way (control run).
- `compare_fronts.rb`: compares Pareto fronts: exact hypervolume on the
  three objectives and how many points of each front remain in the
  non-dominated union of all fronts.

`REPLICA_VECTORS` and the heuristics' order of services follow ragbench
(five services, call chain gateway -> embedder -> vector-search -> reranker
-> llm-generate); for another application adapt them.

## Running

Requires ruby-mhl with seeded solvers and `MHL::ParallelEvaluation`
(master >= 87b8603). Run from a working directory: the results are written
in the current directory, which must contain the `mdn_models` link.

```sh
mkdir run_x && cd run_x
ln -s ~/code/KubeTwin/mdn_models mdn_models
export RBENV_VERSION=3.3.9 BUNDLE_GEMFILE=~/code/KubeTwin/Gemfile RAGBENCH_RPS=4
C=~/code/KubeTwin/examples/ragbench_3c_2rtt_client_edge4.conf

# with heuristics: GENERATIONS POPULATION
bundle exec ruby -I ~/code/KubeTwin/lib ~/code/KubeTwin/tools/seeded_optimizer/seeded_optimizer.rb \
  $C 30 60 --rng 12345 --search-seed 1 --workers 8

# control: the same with a random initial population
bundle exec ruby -I ~/code/KubeTwin/lib ~/code/KubeTwin/tools/seeded_optimizer/seeded_optimizer.rb \
  $C 30 60 --no-seed --rng 12345 --search-seed 1 --workers 8
```

Options:

- `--rng N`: seed of the random part of the initial population;
- `--search-seed N`: seed of NSGA-II's crossover, mutation and selection;
- `--workers N`: evaluate each generation in N processes (0 = all CPUs).

The simulation seed is fixed (12345, common random numbers for every
evaluated allocation). With all seeds fixed a run is reproducible, with any
number of workers. Output, as `bin/optimizer_optimuum`:
`pareto_front_*.csv`, `final_allocation_multi_objective_*.json`, the
optimizer log, plus `start_population.json` (the heuristic placements).

Comparing fronts (several runs per variant, different `--search-seed`):

```sh
ruby ~/code/KubeTwin/tools/seeded_optimizer/compare_fronts.rb \
  seeded_1=run_s1/pareto_front_*.csv control_1=run_c1/pareto_front_*.csv
```

`--ref=TTR_S,GINI,REPLICAS` sets the reference point of the hypervolume
(default 2.0,1.05,29). The objective values in the front files come from
the single simulation of the optimizer: re-evaluate the final fronts with
more seeds (`results/ragbench/opt3c_rps4/reeval/reeval.rb`) before drawing
conclusions.
