import json, re, sys
from pathlib import Path
src, mix_file, out = sys.argv[1:4]
conf = Path(src).read_text()
mix = json.load(open(mix_file))
for s, m in mix.items():
    fmt = lambda v: "[" + ", ".join(f"{x:.6f}" for x in v) + "]"
    new = f':lognormal_mixture => {{ pi: {fmt(m["pi"])}, mu_log: {fmt(m["mu_log"])}, sigma_log: {fmt(m["sigma_log"])} }},'
    old = f':mdn_file => "./mdn_models/ragbench_bologna_{s}_weights.json",'
    assert old in conf, s
    conf = conf.replace(old, new)
assert ':mdn_file' not in conf
Path(out).write_text(conf)
print('ok', out)
