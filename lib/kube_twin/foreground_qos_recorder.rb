# frozen_string_literal: true
# Optional, low-overhead instrumentation for the NOMS 2027 Alibaba experiment.
# Records completed FOREGROUND workflows only: IDs 1,2,3 in the compact playbook.
# Groups requests into phases according to request GENERATION time (not closure time).
# Note: KSimulation's warmup and cooldown filters still apply.

require "csv"
require "fileutils"

module KUBETWIN
  class ForegroundQosRecorder
    WORKFLOW_LABELS = {
      1 => "W_S1 (alibaba_S0 -> alibaba_S1)",
      2 => "W_S3 (alibaba_S0 -> alibaba_S3)",
      3 => "W_S4 (alibaba_S0 -> alibaba_S4)"
    }.freeze

    PHASES = [
      ["original", 0.0, 182.0],
      ["S1_heavy", 182.0, 302.0],
      ["S3_heavy", 302.0, Float::INFINITY]
    ].freeze

    class Accumulator
      attr_reader :count

      def initialize
        @count = 0
        @sum = 0.0
        @samples_ms = []
      end

      def add(ttr_ms)
        raise ArgumentError, "Nonpositive or nonfinite TTR: #{ttr_ms}" unless ttr_ms.finite? && ttr_ms > 0.0
        @count += 1
        @sum += ttr_ms
        @samples_ms << ttr_ms
      end

      def mean_ms
        return nil if @count.zero?
        @sum / @count
      end

      def percentile(q)
        return nil if @count.zero?
        sorted = @samples_ms.sort
        sorted[(q * (sorted.size - 1)).to_i]
      end
    end

    def initialize(output_dir:, start_time:)
      @output_dir = output_dir
      @start_time = start_time.to_f
      @by_group = Hash.new { |hash, key| hash[key] = Accumulator.new }
    end

    def record(request, time:)
      workflow_id = Integer(request.workflow_type_id)
      return unless WORKFLOW_LABELS.key?(workflow_id)

      arrival_phase_time = request.generation_time.to_f - @start_time
      phase = PHASES.find { |_, start_s, stop_s| arrival_phase_time >= start_s && arrival_phase_time < stop_s }
      return unless phase # skip unforeseen negative offsets

      ttr_ms = request.ttr(time).to_f * 1000.0
      phase_name = phase.first
      @by_group[[phase_name, workflow_id]].add(ttr_ms)
      @by_group[[phase_name, "foreground_all"]].add(ttr_ms)
      @by_group[["all_phases", workflow_id]].add(ttr_ms)
      @by_group[["all_phases", "foreground_all"]].add(ttr_ms)
    end

    def write_csv
      FileUtils.mkdir_p(@output_dir)
      file_path = File.join(@output_dir, "foreground_qos_by_phase.csv")
      CSV.open(file_path, "w") do |csv|
        csv << ["phase", "workflow_id", "workflow", "closed", "mean_ttr_ms", "p50_ttr_ms", "p95_ttr_ms", "p99_ttr_ms"]
        phase_order = PHASES.map(&:first) + ["all_phases"]
        workflow_order = WORKFLOW_LABELS.keys + ["foreground_all"]
        phase_order.each do |phase_name|
          workflow_order.each do |workflow_id|
            stats = @by_group[[phase_name, workflow_id]]
            csv << [
              phase_name, workflow_id,
              WORKFLOW_LABELS.fetch(workflow_id, "All foreground workflows"),
              stats.count, stats.mean_ms, stats.percentile(0.50),
              stats.percentile(0.95), stats.percentile(0.99)
            ]
          end
        end
      end
      file_path
    end
  end
end
