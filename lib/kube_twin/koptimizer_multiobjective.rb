# frozen_string_literal: true

require 'mhl'
require 'logger'
require 'csv'
require 'json'

module KUBETWIN
	class KOptimizerMultiobjective
		MAX_REPLICAS = 10

		# runs: simulations per evaluated allocation, objectives averaged.
		# seed: base seed of the random choices (pod choice, MDN sampling);
		# run i uses seed + i, the same for every allocation (common random
		# numbers). Defaults to the configuration's seeds[:random_choices];
		# without either, every simulation draws different numbers.
		def initialize(configuration_file, runs: 1, seed: nil)
			time = Time.now.strftime('%Y%m%d%H%M%S')
			ga_log = "KT_optimizer_moo_log_#{time}.log"

			@logger = Logger.new($stdout)
			@logger.level = Logger::INFO

			File.delete(ga_log) if File.exist?(ga_log)
			@ga_logger = Logger.new(ga_log)
			@ga_logger.level = Logger::INFO

			@sim_conf = KUBETWIN::Configuration.load_from_file(configuration_file)

			@n_ms = @sim_conf.microservice_types.length
			@rss = @sim_conf.replica_sets
			@cluster_repository = KUBETWIN::KSimulation.create_cluster_configuration(@sim_conf)
			@n_clusters = @cluster_repository.length
			@max_replicas = MAX_REPLICAS
			@runs = runs
			@seed = seed || @sim_conf.seeds[:random_choices]
		end

		# Simulates an allocation @runs times; mean_ttr averaged, the rest
		# (spreading, bmap) from the first run: they depend on the placement only.
		def simulate(rss, replicas_mapping)
			metrics = (0...@runs).map do |i|
				sim = KUBETWIN::KSimulation.new(configuration: @sim_conf,
				                                evaluator: KUBETWIN::Evaluator.new(@sim_conf),
				                                random_seed: @seed && @seed + i,
				                                write_final_allocation: false)
				sim.evaluate_allocation_multiobjective(rss, nil, nil, nil, nil, replicas_mapping)
			end
			# mean_ttr nil: the allocation does not fit (see optimize)
			return metrics.first if metrics.any? { |m| m[:mean_ttr].nil? }

			metrics.first.merge(mean_ttr: metrics.sum { |m| m[:mean_ttr] } / metrics.size)
		end

		# Encode the first n_ms elements of x as replica counts into replica sets.
		# Returns [updated_rss, replicas_per_ms_hash].
		def encode_replicas_set(x)
			rss = @rss.each_with_object({}) { |(k, v), h| h[k] = v.dup }
			ra = rss.keys.to_a
			replicas_per_ms = {}

			(0..(@n_ms - 1)).each do |sj|
				rss[ra[sj]][:replicas] = x[sj]
				replicas_per_ms[ra[sj]] = x[sj]
			end

			[rss, replicas_per_ms]
		end

		INFEASIBLE_TTR = 1.0e6

		def infeasible_objectives
			[INFEASIBLE_TTR, 1.0, @max_replicas * @n_ms + 1]
		end

		def total_replicas(vector)
			vector[0...@n_ms].sum
		end

		# Decode the cluster assignment section into a flat replicas mapping.
		def decode_cluster_mapping(vector)
			replica_counts = vector[0...@n_ms]
			cluster_section = vector[@n_ms..]
			replicas_mapping = []

			(0...@n_ms).each do |ms_idx|
				n_reps = replica_counts[ms_idx]
				block_start = ms_idx * @max_replicas
				n_reps.times do |r|
					replicas_mapping << cluster_section[block_start + r]
				end
			end

			replicas_mapping
		end

		# workers: evaluations of a generation in that many child processes
		# (MHL::ParallelEvaluation; 1 = sequential). search_seed: seed of the
		# solver's own random choices (initial population, crossover,
		# mutation, selection); with it and the simulation seed the front is
		# reproducible, and the same for any number of workers.
		def optimize(num_iterations: 10, population_size: 40, workers: 1, search_seed: nil)
			parent_pid = Process.pid
			# both need ruby-mhl with seeded solvers and MHL::ParallelEvaluation
			# (branch seeded-search); an older mhl would silently ignore them
			if (workers > 1 || search_seed) && !defined?(MHL::ParallelEvaluation)
				@logger.warn('this mhl ignores workers and search_seed: sequential, unseeded search')
			end
			to_optimize = lambda do |component_allocation|
				# in a child process: keep the simulation's output off the terminal
				$stdout.reopen(File::NULL) if Process.pid != parent_pid
				component_allocation = component_allocation.map(&:to_i)

				new_rss, = encode_replicas_set(component_allocation[0...@n_ms])
				replicas_mapping = decode_cluster_mapping(component_allocation)

				metrics = simulate(new_rss, replicas_mapping)

				# Not every pod fits in the federation (the simulation stops before
				# running, no mean TTR): objectives worse than those of any feasible
				# allocation, so it is always dominated. A pod that does not fit in
				# its assigned cluster but fits elsewhere is placed there by the
				# scheduler, and metrics[:bmap] records where it went.
				next infeasible_objectives if metrics[:mean_ttr].nil?

				# Objectives, all minimized: mean TTR, replica spreading (normalized
				# Gini) and total replica count
				[metrics[:mean_ttr], metrics[:overall_spreading], total_replicas(component_allocation)]
			end

			# Fixed-size vector: n_ms replica counts + n_ms * MAX_REPLICAS cluster assignments
			solver_conf = {
				population_size: population_size,
				num_objectives: 3,
				constraints: {
					min: [@n_clusters] * @n_ms + [0] * (@n_ms * @max_replicas),
					max: [@max_replicas] * @n_ms + [@n_clusters] * (@n_ms * @max_replicas)
				},
				logger: @ga_logger,
				log_level: :info,
				exit_condition: ->(iteration, _) { iteration > num_iterations },
				seed: search_seed
			}

			solver = MHL::NSGA2Solver.new(solver_conf)
			pareto_front = solver.solve(to_optimize, { concurrent: false, processes: workers })
			csv_path = export_pareto_front_csv(pareto_front)
			csv_path_json = export_pareto_solution_allocations_json(pareto_front)

			@logger.info("NSGA-II completed with Pareto front size: #{pareto_front.size}")
			@logger.info("Pareto front exported to #{csv_path}")
			pareto_front
		end

		private

		def export_pareto_front_csv(pareto_front)
			timestamp = Time.now.strftime('%Y%m%d%H%M%S')
			file_path = "pareto_front_#{timestamp}.csv"

			max_variables = pareto_front.map { |entry| entry[:variables].length }.max || 0
			headers = ['solution_id', 'mean_ttr', 'overall_spreading', 'total_replicas']
			headers += (0...max_variables).map { |i| "var_#{i}" }

			CSV.open(file_path, 'w') do |csv|
				csv << headers
				pareto_front.each_with_index do |entry, index|
					objectives = entry[:objectives] || []
					variables = entry[:variables] || []
					row = [index, objectives[0], objectives[1], objectives[2]]
					row += variables
					row += [nil] * (max_variables - variables.length)
					csv << row
				end
			end

			file_path
		end

		def export_pareto_solution_allocations_json(pareto_front)
        	timestamp = Time.now.strftime('%Y%m%d%H%M%S')
        	file_path = "final_allocation_multi_objective_#{timestamp}.json"

        	allocations = pareto_front.each_with_index.map do |entry, index|
            	component_allocation = (entry[:variables] || []).map(&:to_i)

            	new_rss, = encode_replicas_set(component_allocation[0...@n_ms])
            	replicas_mapping = decode_cluster_mapping(component_allocation)

            	metrics = simulate(new_rss, replicas_mapping)

            	{
                	solution_id: index,
                	objectives: {
                    	mean_ttr: (entry[:objectives] || [])[0],
						overall_spreading: (entry[:objectives] || [])[1],
						total_replicas: (entry[:objectives] || [])[2]
                	},
                	microservice_allocation: metrics[:bmap]
            	}
        	end

        	File.open(file_path, 'w') do |f|
            	f.write(JSON.pretty_generate(allocations))
        	end

        	file_path
    	end
	end
end
