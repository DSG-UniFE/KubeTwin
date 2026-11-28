"""Same lognormal mixtures as make_conf.py, but as an ERV mixture in
service_time_distribution (no :mdn_file, no :lognormal_mixture)."""
import json, re, sys
from pathlib import Path
src, mix_file, out = sys.argv[1:4]
conf = Path(src).read_text()
mix = json.load(open(mix_file))
for i, (s, m) in enumerate(mix.items()):
    comps = ", ".join(
        f"{{ distribution: :lognorm, weight: {w:.6f}, args: {{ mu: {mu:.6f}, sigma: {sg:.6f}, seed: seed + {100 * (i + 1) + j} }} }}"
        for j, (w, mu, sg) in enumerate(zip(m["pi"], m["mu_log"], m["sigma_log"])))
    pat = re.compile(r'(:mec => )\{ distribution: :gaussian, args: \{ mean: [^}]*\} \},(\n\t\t\},\n(?:.*\n){3}\t\t:mdn_file => "\./mdn_models/ragbench_bologna_' + re.escape(s) + r'_weights\.json",)')
    conf, n = pat.subn(lambda mo: mo.group(1) + "{ distribution: :mixture, args: [" + comps + "] }," + mo.group(2), conf)
    assert n == 1, (s, n)
    conf = conf.replace(f':mdn_file => "./mdn_models/ragbench_bologna_{s}_weights.json",', '')
assert ':mdn_file' not in conf
Path(out).write_text(conf)
print('ok', out)
