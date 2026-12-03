"""Authenticated API job support. All scans and model work run in a low-priority child."""
import atexit
from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..input_bounds import SupportedDate
from .mnq_research_store import ID, directory, frozen_model, selected_dataset
from .probabilistic_shadow import scope_hash

Version = Annotated[str, Field(pattern="^" + ID + "$")]


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BuildDataset(ResearchRequest):
    action: Literal["build"]
    first: SupportedDate
    last: SupportedDate

    @model_validator(mode="after")
    def valid_range(self):
        if not 0 <= (self.last - self.first).days < 31:
            raise ValueError("Choose a range of one to 31 calendar days.")
        return self


class FitModels(ResearchRequest):
    action: Literal["fit"]
    dataset: Version
    train_through: SupportedDate


class ScoreSession(ResearchRequest):
    action: Literal["score"]
    experiment: Version
    day: SupportedDate


Action = Annotated[BuildDataset | FitModels | ScoreSession, Field(discriminator="action")]
_lock = threading.Lock()
_child = None
_jobs = OrderedDict()
LOG = logging.getLogger(__name__)


def latest(paths):
    return sorted(paths, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


def dashboard(root, owner, dataset_id=None, experiment_id=None):
    owner_hash = scope_hash(owner)
    scope = directory(root, owner_hash)
    datasets = []
    for p in latest((scope / "datasets").glob("[!.]*.json")):
        value = selected_dataset(scope, p.stem)
        datasets.append(dict(version=p.stem, first=value["first"], last=value["last"], rows=value["rows"]))
    dataset_id = dataset_id or (datasets[0]["version"] if datasets else None)
    dataset = selected_dataset(scope, dataset_id) if dataset_id else None
    experiments = []
    for p in latest((scope / "experiments").glob("*/frozen.json")):
        version = p.parent.name
        frozen = frozen_model(scope, version)
        if frozen["dataset"] == dataset_id:
            experiments.append(dict(version=version, train_through=frozen["train_through"]))
    experiment_id = experiment_id or (experiments[0]["version"] if experiments else None)
    card = None
    if experiment_id:
        if not any(e["version"] == experiment_id for e in experiments):
            raise FileNotFoundError("Unknown experiment for this dataset.")
        path = scope / "experiments" / experiment_id / "scorecard.json"
        if path.exists():
            card = json.loads(path.read_bytes())
    with _lock:
        job = dict(_jobs[owner_hash]) if owner_hash in _jobs else None
    return dict(datasets=datasets, dataset=dict(version=dataset_id, **dataset) if dataset else None,
                experiments=experiments, experiment=experiment_id, card=card, job=job)


def _collect(owner, child):
    global _child
    result = None
    final = dict(state="failed", message="Could not read the research worker result.")
    try:
        for line in child.stdout:
            update = json.loads(line)
            with _lock:
                if "message" in update:
                    _jobs[owner]["message"] = update["message"]
            result = update
        code = child.wait()
        if code == 0 and result and "version" in result:
            final = dict(state="ready", version=result["version"], message="Saved")
        else:
            final = dict(state="failed", message=(result or {}).get("error", "Research worker interrupted. Retry the operation."))
    except (OSError, ValueError):
        LOG.exception("Could not collect MNQ research result")
    finally:
        child.stdout.close()
        with _lock:
            _jobs[owner].update(final)
            _child = None


def launch(root, owner, request):
    global _child
    owner_hash = scope_hash(owner)
    scope = directory(root, owner_hash)
    params = request.model_dump(mode="json")
    if isinstance(request, FitModels):
        selected_dataset(scope, request.dataset)
    elif isinstance(request, ScoreSession):
        frozen_model(scope, request.experiment)
    with _lock:
        if _child is not None:
            old = _jobs.get(owner_hash)
            if old and old["state"] == "running" and old["request"] == params:
                return dict(old)
            raise BlockingIOError("Another MNQ research operation is in progress.")
        flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
        child = subprocess.Popen([sys.executable, "-B", "-u", "-m", "app.services.mnq_research_jobs",
                                  str(root), owner_hash, json.dumps(params)], cwd=Path(__file__).resolve().parents[2],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, creationflags=flags,
                                 env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"})
        _child = child
        _jobs[owner_hash] = dict(id=uuid4().hex, state="running", message="Starting research worker", request=params)
        _jobs.move_to_end(owner_hash)
        while len(_jobs) > 32:
            _jobs.popitem(last=False)
        threading.Thread(target=_collect, args=(owner_hash, child), daemon=True, name="MNQ-research").start()
        return dict(_jobs[owner_hash])


@atexit.register
def stop_child():
    with _lock:
        child = _child
    if child and child.poll() is None:
        child.terminate()


def work(root, owner, params, progress):
    from tools.record_market_depth import ProcessLock
    from .mnq_research_dataset import build_dataset
    from .mnq_research_experiment import fit_and_score, score_completed
    with ProcessLock(directory(root, owner).parent / "research.lock"):
        if params["action"] == "build":
            return build_dataset(root, owner, params["first"], params["last"], progress)
        if params["action"] == "fit":
            return fit_and_score(root, owner, params["dataset"], params["train_through"], progress)
        return score_completed(root, owner, params["experiment"], params["day"], progress)


if __name__ == "__main__":
    if os.name != "nt":
        os.nice(8)
    try:
        version = work(Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3]),
                       lambda msg: print(json.dumps(dict(message=msg)), flush=True))
        print(json.dumps(dict(version=version)))
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        LOG.warning("MNQ research failed: %s", exc)
        message = str(exc) if isinstance(exc, ValueError) else "Research files unavailable or another worker is active."
        print(json.dumps(dict(error=message)))
        raise SystemExit(1)
