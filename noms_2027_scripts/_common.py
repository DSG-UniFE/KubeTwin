""" Shared campaign I/O and historical source provenance. """

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "experiment_archive"
# These paths refer to archived source snapshots in frozen manifests.
ARCHIVED_TREES = {"environment_v2a", "environment_v2b"}
ARCHIVED_FILES = {
    "preference_learning_stage52/feasible_actions_stage52.py",
    "run_scaling_campaign_v1.py",
    "lib/kube_twin/ksimulation.rb",
}


def historical_source(path):
    """Resolve recorded source paths without modifying frozen manifests."""
    path = Path(path)
    try:
        relative = path.absolute().relative_to(ROOT)
    except ValueError:
        return path
    if not relative.parts or relative.suffix not in {".py", ".rb"}:
        return path
    if relative.parts[0] in ARCHIVED_TREES or relative.as_posix() in ARCHIVED_FILES:
        snapshot = ARCHIVE / relative
        if snapshot.is_file():
            return snapshot
    return path


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf8'))


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + '\n', encoding='utf8')


def under(path, root):
    path = Path(path).resolve()
    root = Path(root).resolve()
    return path == root or root in path.parents


def read_csv(path):
    with Path(path).open(newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)


def python_executable(value):
    p = Path(os.path.abspath(os.path.expanduser(str(value))))
    if not str(value).strip() or not p.is_file() or not os.access(p, os.X_OK):
        raise ValueError(f'Invalid --worker-python executable: {value!r}')
    return str(p)
