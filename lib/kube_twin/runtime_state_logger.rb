# frozen_string_literal: true

require "csv"
require "fileutils"

module KUBETWIN
  # Periodic runtime-state logger for trace-driven / offline-RL experiments.
  #
  # It writes:
  #   runtime_service_state.csv  -- one aggregate row per service and sample time
  #   runtime_pod_state.csv      -- one row per pod and sample time
  #
  # The sampling cadence is intentionally delegated to KSimulation's existing
  # ET_STATS_PRINT event, i.e., to `stats_print_interval` in the configuration.
  #
  # Enable it by setting:
  #
  #   KUBETWIN_RUNTIME_STATE_DIR=/path/to/output
  #
  # No simulator behavior is changed when the environment variable is absent.
  class RuntimeStateLogger
    SERVICE_HEADER = [
      "simulation_time_s",
      "absolute_time_s",
      "service",
      "replicas",
      "current_rps_mean",
      "current_rps_min",
      "current_rps_max",
      "current_rps_sum",
      "queue_length_total",
      "queue_length_mean",
      "queue_length_max",
      "active_processes_total",
      "max_processes_total",
      "utilization_mean",
      "queue_load_mean",
      "interval_received",
      "interval_closed",
      "interval_mean_response_time_s",
      "interval_mean_queue_time_s"
    ].freeze

    POD_HEADER = [
      "simulation_time_s",
      "absolute_time_s",
      "service",
      "pod_id",
      "pod_name",
      "node_id",
      "cluster_id",
      "current_rps",
      "queue_length",
      "active_processes",
      "max_processes",
      "utilization",
      "queue_load",
      "served_requests_since_reset"
    ].freeze

    def initialize(output_dir:, start_time:)
      @output_dir = File.expand_path(output_dir)
      @start_time = start_time.to_f

      FileUtils.mkdir_p(@output_dir)

      @service_csv = CSV.open(
        File.join(@output_dir, "runtime_service_state.csv"),
        "w"
      )
      @service_csv << SERVICE_HEADER

      @pod_csv = CSV.open(
        File.join(@output_dir, "runtime_pod_state.csv"),
        "w"
      )
      @pod_csv << POD_HEADER
    end

    def log(time:, services:, component_stats:)
      absolute_time = time.to_f
      simulation_time = absolute_time - @start_time

      services.each do |service_name, service|
        pods = service.pods[service.selector] || []
        containers = pods.map(&:container)

        next if containers.empty?

        rps_values = containers.map { |container| container.current_rps.to_f }
        queue_lengths = containers.map { |container| container.request_queue.length.to_i }
        active_processes = containers.map { |container| container.active_processes.to_i }
        max_processes = containers.map { |container| container.max_processes.to_i }
        utilizations = containers.map { |container| container.utilization.to_f }
        queue_loads = containers.map { |container| container.queue_load.to_f }

        stats = component_stats[service_name]

        @service_csv << [
          simulation_time,
          absolute_time,
          service_name,
          containers.length,
          mean(rps_values),
          rps_values.min || 0.0,
          rps_values.max || 0.0,
          rps_values.sum,
          queue_lengths.sum,
          mean(queue_lengths),
          queue_lengths.max || 0,
          active_processes.sum,
          max_processes.sum,
          mean(utilizations),
          mean(queue_loads),
          stats&.received || 0,
          stats&.closed || 0,
          stats&.mean || 0.0,
          stats&.q_mean || 0.0
        ]

        pods.each do |pod|
          container = pod.container
          node = pod.node

          @pod_csv << [
            simulation_time,
            absolute_time,
            service_name,
            pod.pod_id,
            pod.pod_name,
            node&.node_id,
            node&.cluster_id,
            container.current_rps.to_f,
            container.request_queue.length,
            container.active_processes,
            container.max_processes,
            container.utilization,
            container.queue_load,
            container.served_request
          ]
        end
      end

      @service_csv.flush
      @pod_csv.flush
    end

    def close
      @service_csv&.close
      @pod_csv&.close
      @service_csv = nil
      @pod_csv = nil
    end

    private

    def mean(values)
      return 0.0 if values.empty?

      values.sum.to_f / values.length
    end
  end
end
