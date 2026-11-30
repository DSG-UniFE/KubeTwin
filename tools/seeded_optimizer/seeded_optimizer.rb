# NSGA-II of KOptimizerMultiobjective with a "boost": the initial population
# contains the heuristic placements (Heuristics::NAMES) for a set of replica
# vectors, completed with random individuals as mhl would draw them.
#
# usage: seeded_optimizer.rb CONF GENERATIONS POPULATION [--no-seed] [--rng N]
#                            [--search-seed N] [--workers N]
#   --no-seed        plain random initial population (control run)
#   --rng N          seed of the random part of the initial population
#   --search-seed N  seed of NSGA-II's crossover, mutation and selection
#   --workers N      evaluate each generation in N processes (0 = all CPUs)
#
# Writes pareto_front_*.csv and final_allocation_multi_objective_*.json in
# the current directory, like bin/optimizer_optimuum, plus start_population.json.
# With --search-seed (ruby-mhl master >= 87b8603) a run is reproducible, and
# the same for any number of workers.
require 'kube_twin'
require 'mhl'
require 'json'
require 'etc'
require_relative 'heuristics'

class SeededOptimizer < KUBETWIN::KOptimizerMultiobjective
  # replica vectors seeded with every heuristic: gateway 3..7 with the other
  # services at 3, plus a few with more downstream replicas
  REPLICA_VECTORS = [
    [3, 3, 3, 3, 3], [4, 3, 3, 3, 3], [5, 3, 3, 3, 3], [6, 3, 3, 3, 3], [7, 3, 3, 3, 3],
    [4, 3, 3, 3, 4], [5, 3, 3, 4, 4], [5, 4, 3, 4, 4]
  ].freeze

  def heuristic_population(topology)
    REPLICA_VECTORS.product(Heuristics::NAMES).filter_map do |counts, name|
      a = Heuristics.public_send(name, topology, counts)
      a && { name: "#{name}_#{counts.sum}_#{counts.join('-')}", allocation: a,
             chromosome: Heuristics.encode(topology, a, @max_replicas) }
    end.uniq { |h| h[:allocation] }
  end

  def optimize_seeded(num_iterations:, population_size:, seed_heuristics:, rng_seed:,
                      search_seed: nil, workers: 1)
    min = [@n_clusters] * @n_ms + [0] * (@n_ms * @max_replicas)
    max = [@max_replicas] * @n_ms + [@n_clusters] * (@n_ms * @max_replicas)
    topology = Heuristics::Topology.new(@sim_conf)
    seeds = seed_heuristics ? heuristic_population(topology) : []
    raise 'more heuristic individuals than the population' if seeds.size > population_size

    rng = Random.new(rng_seed)
    random = Array.new(population_size - seeds.size) do
      min.zip(max).map { |lo, hi| lo + rng.rand * (hi - lo) }
    end
    start = seeds.map { |h| h[:chromosome] } + random
    File.write('start_population.json', JSON.pretty_generate(
      seeds.map { |h| { name: h[:name], allocation: h[:allocation] } }))
    puts "initial population: #{seeds.size} heuristic + #{random.size} random"

    parent_pid = Process.pid
    to_optimize = lambda do |x|
      $stdout.reopen(File::NULL) if Process.pid != parent_pid
      x = x.map(&:to_i)
      rss, = encode_replicas_set(x[0...@n_ms])
      metrics = simulate(rss, decode_cluster_mapping(x))
      next infeasible_objectives if metrics[:mean_ttr].nil?

      [metrics[:mean_ttr], metrics[:overall_spreading], total_replicas(x)]
    end

    solver = MHL::NSGA2Solver.new(
      population_size: population_size, num_objectives: 3, constraints: { min: min, max: max },
      start_population: start, logger: @ga_logger, log_level: :info,
      exit_condition: ->(iteration, _) { iteration > num_iterations }, seed: search_seed)
    front = solver.solve(to_optimize, { concurrent: false, processes: workers })
    puts "front: #{front.size}, #{export_pareto_front_csv(front)}, #{export_pareto_solution_allocations_json(front)}"
    front
  end
end

conf, gens, pop = ARGV[0], ARGV[1].to_i, ARGV[2].to_i
arg = ->(name) { ARGV.include?(name) ? ARGV[ARGV.index(name) + 1].to_i : nil }
rng = arg.('--rng') || 12345
workers = arg.('--workers') || 1
workers = Etc.nprocessors if workers.zero?
opt = SeededOptimizer.new(conf, seed: 12345)
opt.optimize_seeded(num_iterations: gens, population_size: pop,
                    seed_heuristics: !ARGV.include?('--no-seed'), rng_seed: rng,
                    search_seed: arg.('--search-seed'), workers: [workers, 1].max)
