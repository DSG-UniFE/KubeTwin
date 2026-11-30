# Compare Pareto fronts on the optimizer's objectives (mean TTR, Gini,
# replicas; all minimized). All runs use the same simulation seed (12345,
# common random numbers), so the objective values are comparable.
#
# Hypervolume w.r.t. REF, exact: replicas are integers, so the 3-D volume is
# the sum over replica levels k of the 2-D area (TTR x Gini) dominated by the
# points with replicas <= k, times 1.
#
# usage: compare_fronts.rb [--ref=TTR_S,GINI,REPLICAS] name=path/pareto_front_*.csv ...
#   --ref  reference point (default 2.0,1.05,29: 2 s, Gini slightly above 1,
#          one replica above the 28-pod capacity of ragbench's 3-cluster testbed)
require 'csv'

ref_arg = ARGV.find { |a| a.start_with?('--ref=') }
ARGV.delete(ref_arg)
REF = %i[ttr gini repl].zip((ref_arg ? ref_arg.split('=', 2)[1] : '2.0,1.05,29').split(',').map(&:to_f)).to_h
REF[:repl] = REF[:repl].to_i

def load(path)
  CSV.read(path, headers: true).map { |r| [r['mean_ttr'].to_f, r['overall_spreading'].to_f, r['total_replicas'].to_i] }
     .select { |t, _, _| t < 1.0e5 }.uniq
end

def dominates?(a, b)
  a.zip(b).all? { |x, y| x <= y } && a.zip(b).any? { |x, y| x < y }
end

def nondominated(pts)
  pts.reject { |p| pts.any? { |q| dominates?(q, p) } }
end

def area2d(pts)
  best_g = REF[:gini]
  area = 0.0
  pts.select { |t, g| t < REF[:ttr] && g < REF[:gini] }.sort.each_with_index.to_a.then do |sorted|
    xs = sorted.map { |(p, _)| p }
    xs.each_with_index do |(t, g), i|
      best_g = [best_g, g].min
      t_next = i + 1 < xs.size ? xs[i + 1][0] : REF[:ttr]
      area += (t_next - t) * (REF[:gini] - best_g)
    end
  end
  area
end

def hv(pts)
  (pts.map { |p| p[2] }.min...REF[:repl]).sum { |k| area2d(pts.select { |p| p[2] <= k }.map { |t, g, _| [t, g] }) }
end

fronts = ARGV.to_h { |a| n, p = a.split('=', 2); [n, nondominated(load(p))] }
all = nondominated(fronts.values.flatten(1).uniq)
puts format('%-14s %5s %8s %8s %s', 'front', 'pts', 'HV', 'in union', 'min mean TTR per replicas 15..19 (ms) | min Gini at 17')
fronts.each do |n, pts|
  in_union = pts.count { |p| all.include?(p) }
  per = (15..19).map { |r| (q = pts.select { |p| p[2] == r }).empty? ? '-' : (q.map(&:first).min * 1000).round }
  g17 = pts.select { |p| p[2] == 17 }.map { |p| p[1] }.min
  puts format('%-14s %5d %8.4f %4d/%-3d %s | %s', n, pts.size, hv(pts), in_union, pts.size, per.join(' '), g17 ? g17.round(2) : '-')
end
puts "union: #{all.size} points, HV #{format('%.4f', hv(all))}"
