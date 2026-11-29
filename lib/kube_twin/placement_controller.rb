# frozen_string_literal: true

require "csv"
require "json"
require "fileutils"
require "open3"

module KUBETWIN
  # Fixed-replica runtime placement controller.
  #
  # v1 rebinds existing Pod/Container objects to target nodes, preserving
  # request/RPS history. Reallocation is instantaneous: migration delay,
  # downtime, and migration cost are intentionally deferred.
  class PlacementController
    attr_reader :actions

    def initialize(schedule_path:, services:, cluster_repository:, scheduler:, output_dir: nil)
      @schedule_path = File.expand_path(schedule_path)
      @services = services
      @cluster_repository = cluster_repository
      @scheduler = scheduler

      data = JSON.parse(File.read(@schedule_path))
      raw_actions = data["actions"] || data
      raise ArgumentError, "Placement schedule must contain an actions array" unless raw_actions.is_a?(Array)

      @actions = raw_actions.map.with_index do |action, idx|
        {
          index: idx,
          name: action["name"] || "action_#{idx}",
          time_s: Float(action.fetch("time_s")),
          allocation: normalize_allocation(action.fetch("allocation"))
        }
      end.sort_by { |action| action[:time_s] }

      out = output_dir
      out = File.dirname(@schedule_path) if out.nil? || out.empty?
      @output_dir = File.expand_path(out)
      FileUtils.mkdir_p(@output_dir)

      @decisions_csv = CSV.open(File.join(@output_dir, "placement_decisions.csv"), "w")
      @decisions_csv << [
        "decision_index", "action_name", "simulation_time_s",
        "previous_interval_start_s", "previous_interval_end_s",
        "previous_interval_closed", "previous_interval_mean_ttr_s",
        "previous_interval_p95_ttr_s", "previous_interval_p99_ttr_s",
        "previous_interval_mean_queue_time_s", "migrations",
        "state_json", "allocation_before_json",
        "target_allocation_json", "allocation_after_json"
      ]

      @migrations_csv = CSV.open(File.join(@output_dir, "placement_migrations.csv"), "w")
      @migrations_csv << [
        "decision_index", "action_name", "simulation_time_s",
        "service", "pod_id", "pod_name", "from_cluster", "to_cluster"
      ]

      @terminal_csv = CSV.open(File.join(@output_dir, "placement_terminal_interval.csv"), "w")
      @terminal_csv << [
        "simulation_time_s", "interval_start_s", "interval_end_s",
        "closed", "mean_ttr_s", "p95_ttr_s", "p99_ttr_s",
        "mean_queue_time_s", "final_allocation_json"
      ]
      # Optional, opt-in closed-loop policy worker. No environment variable means
      # unchanged static-schedule behavior and unchanged legacy CSV schemas.
      start_policy_worker! if ENV["KUBETWIN_POLICY_CONFIG"] && !ENV["KUBETWIN_POLICY_CONFIG"].empty?
    end

    def current_allocation
      @services.each_with_object({}) do |(service_name, service), result|
        counts = Hash.new(0)
        pods_for(service).each { |pod| counts[pod.node.cluster_id.to_s] += 1 }

        result[service_name.to_s] =
          @cluster_repository.keys.each_with_object({}) do |cluster_key, per_cluster|
            per_cluster[cluster_key.to_s] = counts[cluster_key.to_s]
          end
      end
    end

    def runtime_state
      @services.each_with_object({}) do |(service_name, service), result|
        pods = pods_for(service)
        containers = pods.map(&:container)

        rps = containers.map { |container| container.current_rps.to_f }
        queues = containers.map { |container| container.request_queue.length.to_i }
        utilization = containers.map { |container| container.utilization.to_f }

        result[service_name.to_s] = {
          replicas: pods.length,
          current_rps_mean: mean(rps),
          current_rps_min: rps.min || 0.0,
          current_rps_max: rps.max || 0.0,
          queue_length_total: queues.sum,
          utilization_mean: mean(utilization)
        }
      end
    end

    def apply!(action, simulation_time_s:, interval_start_s:, interval_stats:)
      if @policy_stdin
        # State and the preceding interval are observed BEFORE this decision.
        # The pre-materialized schedule still controls *when* apply! fires.
        observation = {
          step: @policy_step,
          simulation_time_s: simulation_time_s,
          state: runtime_state,
          allocation_before: current_allocation,
          previous_interval: {
            mean_ttr_s: interval_stats.mean,
            p95_ttr_s: interval_stats.p95,
            p99_ttr_s: interval_stats.p99,
            mean_queue_time_s: interval_stats.instance_variable_get(:@q_mean) || 0.0
          }
        }
        reply = infer_policy!(observation)
        action = action.merge(
          name: "policy_#{@policy_name}_#{@policy_step}",
          allocation: normalize_allocation(reply.fetch("allocation"))
        )
        @policy_step += 1
      end
      target = action.fetch(:allocation)
      validate_target!(target)
      validate_resource_capacity!(target)

      before = current_allocation
      state = runtime_state
      moves = plan_moves(target)

      # Release all source resources first so the reallocation is atomic from the
      # scheduler's perspective and transient exchange conflicts are avoided.
      moves.each do |move|
        pod = move.fetch(:pod)
        pod.node.remove_resources(
          pod,
          pod.requirements[:cpu],
          pod.requirements[:memory]
        )
      end

      moves.each do |move|
        pod = move.fetch(:pod)
        destination_key = move.fetch(:to_cluster_key)

        node = @scheduler.get_node_from_cluster(
          pod.requirements[:cpu],
          pod.requirements[:memory],
          destination_key
        )
        raise "No feasible node in target cluster #{destination_key} for #{pod.pod_name}" if node.nil?

        node.assign_resources(
          pod,
          pod.requirements[:cpu],
          pod.requirements[:memory]
        )
        pod.rebind_node(node)
      end

      after = current_allocation
      unless allocation_equal?(after, target)
        raise "Placement mismatch. target=#{target.inspect}, actual=#{after.inspect}"
      end

      @decisions_csv << [
        action.fetch(:index),
        action.fetch(:name),
        simulation_time_s,
        interval_start_s,
        simulation_time_s,
        interval_stats.n,
        interval_stats.mean,
        interval_stats.p95,
        interval_stats.p99,
        interval_stats.instance_variable_get(:@q_mean) || 0.0,
        moves.length,
        JSON.generate(state),
        JSON.generate(before),
        JSON.generate(target),
        JSON.generate(after)
      ]

      moves.each do |move|
        pod = move.fetch(:pod)
        @migrations_csv << [
          action.fetch(:index),
          action.fetch(:name),
          simulation_time_s,
          move.fetch(:service_name),
          pod.pod_id,
          pod.pod_name,
          move.fetch(:from_cluster),
          move.fetch(:to_cluster_key).to_s
        ]
      end

      @decisions_csv.flush
      @migrations_csv.flush

      {moves: moves.length, before: before, after: after}
    end

    def log_terminal(simulation_time_s:, interval_start_s:, interval_stats:)
      @terminal_csv << [
        simulation_time_s,
        interval_start_s,
        simulation_time_s,
        interval_stats.n,
        interval_stats.mean,
        interval_stats.p95,
        interval_stats.p99,
        interval_stats.instance_variable_get(:@q_mean) || 0.0,
        JSON.generate(current_allocation)
      ]
      @terminal_csv.flush
    end

    def close
      stop_policy_worker!
      @decisions_csv&.close
      @migrations_csv&.close
      @terminal_csv&.close
      @decisions_csv = nil
      @migrations_csv = nil
      @terminal_csv = nil
    end

    private

    def start_policy_worker!
      config_path = File.expand_path(ENV.fetch("KUBETWIN_POLICY_CONFIG"))
      cfg = JSON.parse(File.read(config_path))
      @policy_name = cfg.fetch("algorithm").to_s
      @policy_step = 0
      python = ENV.fetch("KUBETWIN_POLICY_PYTHON", "python3")
      worker = ENV.fetch("KUBETWIN_POLICY_WORKER")
      raise "Missing KUBETWIN_POLICY_WORKER" if worker.nil? || worker.empty?
      @policy_stdin, @policy_stdout, stderr, @policy_wait = Open3.popen3(
        python, File.expand_path(worker), "--config", config_path
      )
      @policy_stderr_thread = Thread.new do
        File.open(File.join(@output_dir, "policy_worker_stderr.log"), "a") do |log|
          stderr.each_line { |line| log.write(line); log.flush }
        end
      ensure
        stderr.close unless stderr.closed?
      end
      @policy_audit = File.open(File.join(@output_dir, "policy_inference.jsonl"), "w")
      greeting = @policy_stdout.gets
      raise "Policy worker exited before ready. Check policy_worker_stderr.log" if greeting.nil?
      ready = JSON.parse(greeting)
      raise "Policy worker failed initialization: #{greeting}" unless ready["ready"] && ready["ok"]
    end

    def infer_policy!(observation)
      @policy_stdin.puts(JSON.generate(observation))
      @policy_stdin.flush
      line = @policy_stdout.gets
      raise "Policy worker terminated during inference. Check policy_worker_stderr.log" if line.nil?
      reply = JSON.parse(line)
      raise "Policy inference error: #{reply.inspect}" unless reply["ok"]
      unless reply.fetch("step") == observation.fetch(:step)
        raise "Policy reply step does not match request"
      end
      @policy_audit.puts(JSON.generate({request: observation, response: reply}))
      @policy_audit.flush
      reply
    end

    def stop_policy_worker!
      return unless @policy_stdin
      begin
        @policy_stdin.puts(JSON.generate(command: "close"))
        @policy_stdin.flush
      rescue IOError, Errno::EPIPE
        # Worker may already have terminated after a failure.
      end
      @policy_stdin.close unless @policy_stdin.closed?
      @policy_stdout.close unless @policy_stdout.closed?
      if @policy_wait && !@policy_wait.join(5)
        Process.kill("TERM", @policy_wait.pid)
        @policy_wait.join(3)
      end
      @policy_stderr_thread&.join(3)
      @policy_audit&.close
      @policy_stdin = nil
    end

    def normalize_allocation(allocation)
      allocation.each_with_object({}) do |(service, cluster_counts), normalized|
        normalized[service.to_s] =
          cluster_counts.each_with_object({}) do |(cluster, count), counts|
            counts[cluster.to_s] = Integer(count)
          end
      end
    end

    def pods_for(service)
      service.pods[service.selector] || []
    end

    def cluster_key_for(name)
      key = @cluster_repository.keys.find { |candidate| candidate.to_s == name.to_s }
      raise ArgumentError, "Unknown target cluster #{name}" if key.nil?
      key
    end

    def validate_target!(target)
      service_names = @services.keys.map(&:to_s)
      missing = service_names - target.keys
      extra = target.keys - service_names

      raise ArgumentError, "Missing services in target: #{missing}" unless missing.empty?
      raise ArgumentError, "Unknown services in target: #{extra}" unless extra.empty?

      target.each do |service_name, counts|
        counts.each_key { |cluster_name| cluster_key_for(cluster_name) }

        expected = pods_for(@services.fetch(service_name)).length
        requested = counts.values.sum
        raise ArgumentError, "#{service_name}: target=#{requested}, expected=#{expected}" unless requested == expected

        negative = counts.select { |_cluster, count| count.negative? }
        raise ArgumentError, "#{service_name}: negative counts #{negative}" unless negative.empty?
      end
    end

    def validate_resource_capacity!(target)
      requested = Hash.new { |hash, key| hash[key] = {cpu: 0.0, memory: 0.0} }

      target.each do |service_name, counts|
        representative = pods_for(@services.fetch(service_name)).first
        raise "No pod available for #{service_name}" if representative.nil?

        counts.each do |cluster_name, count|
          key = cluster_key_for(cluster_name)
          requested[key][:cpu] += count * representative.requirements[:cpu]
          requested[key][:memory] += count * representative.requirements[:memory]
        end
      end

      # Node.resources_cpu/resources_memory represent currently FREE budgets.
      # apply! moves existing pods; their reservations will be released before
      # any destination is assigned. Restore those managed reservations when
      # checking whether a complete target placement can fit.
      reserved = Hash.new { |h, k| h[k] = {cpu: 0.0, memory: 0.0} }
      @services.each_value do |service|
        pods_for(service).each do |pod|
          key = cluster_key_for(pod.node.cluster_id)
          reserved[key][:cpu] += pod.requirements[:cpu]
          reserved[key][:memory] += pod.requirements[:memory]
        end
      end

      requested.each do |cluster_key, demand|
        cluster = @cluster_repository.fetch(cluster_key)
        cpu_capacity = cluster.nodes.values.sum(&:resources_cpu) + reserved[cluster_key][:cpu]
        memory_capacity = cluster.nodes.values.sum(&:resources_memory) + reserved[cluster_key][:memory]

        if demand[:cpu] > cpu_capacity || demand[:memory] > memory_capacity
          raise "Unfeasible placement for #{cluster_key}: " \
            "cpu=#{demand[:cpu]}/#{cpu_capacity}, memory=#{demand[:memory]}/#{memory_capacity}"
        end
      end
    end

    def plan_moves(target)
      moves = []

      target.each do |service_name, target_counts|
        service = @services.fetch(service_name)
        by_cluster = Hash.new { |hash, key| hash[key] = [] }
        pods_for(service).each { |pod| by_cluster[pod.node.cluster_id.to_s] << pod }

        surplus_pods = []
        deficits = []

        @cluster_repository.keys.each do |cluster_key|
          cluster_name = cluster_key.to_s
          current_count = by_cluster[cluster_name].length
          target_count = target_counts.fetch(cluster_name, 0)

          if current_count > target_count
            surplus_pods.concat(by_cluster[cluster_name].first(current_count - target_count))
          elsif target_count > current_count
            (target_count - current_count).times { deficits << cluster_key }
          end
        end

        raise "Move-planning mismatch for #{service_name}" unless surplus_pods.length == deficits.length

        surplus_pods.zip(deficits).each do |pod, destination_key|
          moves << {
            service_name: service_name,
            pod: pod,
            from_cluster: pod.node.cluster_id.to_s,
            to_cluster_key: destination_key
          }
        end
      end

      moves
    end

    def allocation_equal?(actual, target)
      target.all? do |service_name, counts|
        normalized_actual = actual.fetch(service_name, {})
        @cluster_repository.keys.all? do |cluster_key|
          name = cluster_key.to_s
          normalized_actual.fetch(name, 0).to_i == counts.fetch(name, 0).to_i
        end
      end
    end

    def mean(values)
      return 0.0 if values.empty?
      values.sum.to_f / values.length
    end
  end
end
