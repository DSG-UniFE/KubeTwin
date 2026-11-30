# Placement heuristics for KubeTwin configurations, in Ruby, reading
# clusters, capacities and services from the configuration itself.
#
# An allocation is { service => { cluster => replicas } }; services in the
# order of the replica sets (for ragbench: the order of the call chain),
# clusters in the order of the federation resources (cluster1 first: where
# the load enters).
#
#   colocation          fill the clusters in order, service after service
#   spread              replicas of each service round-robin over the
#                       clusters (maxSkew 1), the turn continuing across services
#   default             Kubernetes LeastAllocated: each pod to the cluster
#                       with the highest free fraction of its capacity
#   karmada_aggregated  one Karmada PropagationPolicy (Divided, Aggregated)
#                       per service: as few clusters as possible, the one
#                       with most room first
#
# Heuristics.encode turns an allocation into a chromosome of
# KUBETWIN::KOptimizerMultiobjective: n_ms replica counts followed by
# n_ms * MAX_REPLICAS genes, the cluster index of each replica of each
# service (decoded with to_i, so each gene is placed in the middle of its
# integer interval).
require 'json'

module Heuristics
  NAMES = %i[colocation spread default karmada_aggregated].freeze

  class Topology
    attr_reader :clusters, :capacity, :services

    def initialize(conf)
      fed = JSON.parse(conf.federation, symbolize_names: true)
      @clusters = fed[:resources].keys.map(&:to_s)
      sel = conf.replica_sets.values.map { |rs| rs[:selector].to_s }
      @services = sel
      # pods per cluster: CPU of the cluster / CPU request of a pod (all
      # ragbench pods request the same; use the largest to be safe)
      req = sel.map { |s| conf.microservice_types[s][:resources_requirements_cpu].to_i }.max
      @capacity = fed[:resources].to_h { |k, v| [k.to_s, v[:cpu].to_i / req] }
    end
  end

  module_function

  def empty(t)
    t.services.to_h { |s| [s, t.clusters.to_h { |c| [c, 0] }] }
  end

  def used(a, c)
    a.values.sum { |h| h[c] }
  end

  def free(t, a, c)
    t.capacity[c] - used(a, c)
  end

  def colocation(t, counts)
    a = empty(t)
    t.services.zip(counts).each do |s, n|
      n.times do
        c = t.clusters.find { |x| free(t, a, x) > 0 } or return nil
        a[s][c] += 1
      end
    end
    a
  end

  def spread(t, counts)
    a = empty(t)
    k = 0
    t.services.zip(counts).each do |s, n|
      n.times do
        c = (0...t.clusters.size).map { |j| t.clusters[(k + j) % t.clusters.size] }.find { |x| free(t, a, x) > 0 }
        return nil unless c

        a[s][c] += 1
        k += 1
      end
    end
    a
  end

  def default(t, counts)
    a = empty(t)
    t.services.zip(counts).each do |s, n|
      n.times do
        ok = t.clusters.select { |x| free(t, a, x) > 0 }
        return nil if ok.empty?

        c = ok.max_by { |x| [free(t, a, x).to_f / t.capacity[x], -t.clusters.index(x)] }
        a[s][c] += 1
      end
    end
    a
  end

  def karmada_aggregated(t, counts)
    a = empty(t)
    t.services.zip(counts).each do |s, n|
      t.clusters.sort_by { |x| [-free(t, a, x), t.clusters.index(x)] }.each do |c|
        k = [n, free(t, a, c)].min
        a[s][c] += k
        n -= k
        break if n.zero?
      end
      return nil if n.positive?
    end
    a
  end

  def encode(t, a, max_replicas)
    counts = t.services.map { |s| a[s].values.sum }
    genes = t.services.flat_map do |s|
      idx = t.clusters.each_with_index.flat_map { |c, i| [i] * a[s][c] }
      (idx + [0] * (max_replicas - idx.size)).map { |i| i + 0.5 }
    end
    counts.map { |n| n + 0.5 } + genes
  end
end
