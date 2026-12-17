"""Optional offline pytest plugin. Keep a file together and start slow files first."""
from collections import defaultdict
import json
from pathlib import Path


def pytest_addoption(parser):
    parser.addoption("--windows-shard", type=int, choices=(1, 2, 3))


def schedule(paths, weights):
    # JUnit reports aggregate worker time. Shard 1 also runs ~30 seconds
    # of serial Windows Node checks after pytest on a four-worker runner.
    loads = [120.0, 0.0, 0.0]
    plan = {}
    for path in sorted(set(paths), key=lambda p: (-weights.get(p.stem, 0.5), p.as_posix())):
        index = loads.index(min(loads))
        plan[path] = index + 1
        loads[index] += weights.get(path.stem, 0.5)
    return plan


def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--windows-shard")
    groups = defaultdict(list)
    for item in items:
        groups[item.path].append(item)
    weights = json.loads(Path(__file__).with_name("windows-durations.json").read_bytes())
    plan = schedule(groups, weights)
    selected, other = [], []
    for path, owner in plan.items():
        (selected if shard is None or shard == owner else other).extend(groups[path])
    if other:
        config.hook.pytest_deselected(items=other)
    items[:] = selected
