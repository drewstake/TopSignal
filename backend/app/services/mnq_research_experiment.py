"""Frozen paired forecasts and a sampled-quote paper ledger. Runs in the research worker."""
from datetime import date, datetime, timezone
from hashlib import sha256
import json

import numpy as np
import pyarrow.parquet as pq
from scipy.optimize import minimize
from scipy.special import expit

from tools.depth_recording import atomic_json
from ..trading_costs import MNQ_FEES_PER_CONTRACT_PER_SIDE
from .depth_research import POINT_VALUE, TICK, digest
from .depth_validation import binary_probability_scores
from .mnq_research_dataset import DEFINITIONS, HORIZON, LATENCY_US, US, build_session
from .mnq_research_store import SCHEMA, directory, frozen_model, save_version, selected_dataset, session_manifest, verify_files
from .probabilistic_validation import block_indices, chronological_holdout

BASELINE = ["spread_ticks", "eastern_sin", "eastern_cos", "mid_change_ticks"]
MODELS = {"baseline": BASELINE, "imbalance": [*BASELINE, "imbalance"]}
PROTOCOL = dict(
    schema=SCHEMA, question="Will the MNQ midpoint be higher in 60 seconds?",
    features=MODELS, definitions=DEFINITIONS, time_encoding="sin and cos of 2π × Eastern seconds / 86400",
    fit="Logistic regression, training-column mean and population SD, constant scale 1, unpenalized intercept",
    ridge=1.0, objective="summed logistic loss + ridge × squared coefficient norm / 2",
    primary="Pooled per-decision Brier, paired difference = imbalance minus baseline",
    uncertainty="95% paired session bootstrap, resample whole sessions with replacement and pool their rows",
    bootstrap_repeats=4000, bootstrap_seed=20261202,
    paper=dict(quantity=1, threshold=.55, horizon_s=HORIZON, latency_us=LATENCY_US, slippage_ticks_per_side=1,
               fee_usd_per_side=MNQ_FEES_PER_CONTRACT_PER_SIDE, tick_value_usd=TICK * POINT_VALUE, tick_size=TICK,
               rule="Buy at observed ask, exit at observed bid. Apply latency at both ends and skip decisions while open."),
)
MODEL_INPUTS = ["decision_s", "higher", "spread_ticks", "eastern_seconds", "mid_change_ticks", "imbalance"]


def read_population(scope, session, *, paper=False):
    manifest = session_manifest(scope, session["version"])
    if manifest["day"] != session["day"] or manifest["definitions"] != DEFINITIONS:
        raise ValueError("Saved session definitions differ from the frozen experiment.")
    folder = scope / "sessions" / session["version"]
    verify_files(folder, manifest)
    names = MODEL_INPUTS + (["entry_ask", "exit_bid"] if paper else [])
    table = pq.read_table(folder / "rows.parquet", columns=names, use_threads=False)
    if len(table) != manifest["rows"] or len(table) != session["rows"]:
        raise ValueError("Saved sample count differs from its manifest.")
    return {name: table[name].to_numpy() for name in names}


def design(rows):
    phase = rows["eastern_seconds"] * (2 * np.pi / 86400)
    return np.column_stack((rows["spread_ticks"], np.sin(phase), np.cos(phase), rows["mid_change_ticks"], rows["imbalance"]))


def population_bytes(rows):
    # Each experiment day has one owner and at most one eligible decision at each UTC second.
    return np.column_stack((rows["decision_s"], rows["higher"])).astype("<i8").tobytes()


def fit(x, y, names):
    mean, scale = x.mean(axis=0), x.std(axis=0)
    scale[scale == 0] = 1
    x = (x - mean) / scale
    ridge = PROTOCOL["ridge"]

    def objective(w):
        z = x @ w[1:] + w[0]
        error = expit(z) - y
        loss = np.sum(np.logaddexp(0, z) - y * z) + .5 * ridge * (w[1:] @ w[1:])
        gradient = np.r_[error.sum(), x.T @ error + ridge * w[1:]]
        return loss / len(y), gradient / len(y)

    result = minimize(objective, np.zeros(x.shape[1] + 1), jac=True, method="L-BFGS-B",
                      options={"ftol": 1e-14, "gtol": 1e-9, "maxiter": 250})
    if not result.success or not np.isfinite(result.x).all():
        raise ValueError("Logistic fitting did not converge.")
    return dict(features=names, mean=mean.tolist(), scale=scale.tolist(),
                intercept=float(result.x[0]), coefficients=result.x[1:].tolist())


def predict(x, model):
    return expit(((x[:, :len(model["features"])] - model["mean"]) / model["scale"])
                 @ model["coefficients"] + model["intercept"])


def freeze(scope, dataset_id, train_through):
    dataset = selected_dataset(scope, dataset_id)
    sessions = {s["day"]: s for s in dataset["sessions"]}
    days = sorted(sessions)
    if train_through not in days or train_through == days[-1]:
        raise ValueError("Choose a training cutoff in the dataset with a later held-out session.")
    train, test = chronological_holdout(days, sum(d > train_through for d in days))
    matrices, labels, identity = [], [], sha256()
    for day in train:
        rows = read_population(scope, sessions[day])
        identity.update(population_bytes(rows))
        matrices.append(design(rows))
        labels.append(rows["higher"])
    x, y = np.concatenate(matrices), np.concatenate(labels)
    if len(np.unique(y)) != 2:
        raise ValueError("Training needs observations of both higher and not higher midpoints.")
    models = {name: fit(x[:, :len(fields)], y, fields) for name, fields in MODELS.items()}
    frozen = dict(protocol=PROTOCOL, dataset=dataset_id, train_through=train_through, training=train,
                  initial_holdout=test, training_rows=len(y), training_population_sha256=identity.hexdigest(), models=models)
    version = digest(frozen)
    folder = scope / "experiments" / version
    save_version(folder / "frozen.json", frozen)
    if not (folder / "registration.json").exists():
        atomic_json(folder / "registration.json", dict(version=version, frozen_at=datetime.now(timezone.utc).isoformat()))
    return version


def paper_result(rows, probability, settings):
    busy_until = -1
    total, count = 0., 0
    costs = 2 * (settings["slippage_ticks_per_side"] + settings["fee_usd_per_side"] / settings["tick_value_usd"])
    for i in np.flatnonzero(probability >= settings["threshold"]):
        at = int(rows["decision_s"][i]) * US
        if at < busy_until:
            continue
        total += (rows["exit_bid"][i] - rows["entry_ask"][i]) / settings["tick_size"] - costs
        count += 1
        busy_until = at + settings["horizon_s"] * US + settings["latency_us"]
    return dict(trades=count, net_ticks=float(total), ticks_per_trade=float(total / count) if count else None)


def check_scoring(frozen, day):
    if day <= frozen["train_through"]:
        raise ValueError("Choose a completed session after the frozen cutoff.")
    protocol = frozen["protocol"]
    if protocol["schema"] != SCHEMA or protocol["definitions"] != DEFINITIONS or protocol["features"] != MODELS:
        raise ValueError("This version requires a different research data or feature definition.")


def score_day(scope, version, session):
    frozen = frozen_model(scope, version)
    check_scoring(frozen, session["day"])
    folder = scope / "experiments" / version
    path = folder / "scores" / (session["day"] + ".json")
    if path.exists():
        saved = json.loads(path.read_bytes())
        if saved["session"] != session or saved["experiment"] != version:
            raise ValueError("This frozen experiment already scored a different version of that session.")
        return
    rows = read_population(scope, session, paper=True)
    x, y = design(rows), rows["higher"]
    models = {}
    for name, model in frozen["models"].items():
        probability = predict(x, model)
        scores = binary_probability_scores(probability, y)
        models[name] = dict(brier=scores["brier"], calibration=scores["reliability"],
                            paper=paper_result(rows, probability, frozen["protocol"]["paper"]))
    result = dict(experiment=version, session=session, day=session["day"], n=len(y),
                  population_sha256=sha256(population_bytes(rows)).hexdigest(), **models,
                  difference=models["imbalance"]["brier"] - models["baseline"]["brier"] if len(y) else None)
    atomic_json(path, result)


def aggregate(days, name, n):
    trades = sum(d[name]["paper"]["trades"] for d in days)
    ticks = sum(d[name]["paper"]["net_ticks"] for d in days)
    calibration = []
    for i in range(10):
        bins = [d[name]["calibration"][i] for d in days if d["n"]]
        count = sum(b["n"] for b in bins)
        calibration.append(dict(bin=[i / 10, (i + 1) / 10], n=count, **{
            k: sum(b[k] * b["n"] for b in bins if b["n"]) / count if count else None
            for k in ("predicted", "observed")}))
    return dict(brier=sum(d[name]["brier"] * d["n"] for d in days if d["n"]) / n if n else None,
                calibration=calibration, paper=dict(trades=trades, net_ticks=ticks, ticks_per_trade=ticks / trades if trades else None))


def publish_card(scope, version):
    folder = scope / "experiments" / version
    frozen = frozen_model(scope, version)
    days = [json.loads(p.read_bytes()) for p in sorted((folder / "scores").glob("*.json"))]
    evaluated = [d for d in days if d["n"]]
    n = sum(d["n"] for d in evaluated)
    both = {name: aggregate(days, name, n) for name in MODELS}
    ci = None
    if len(evaluated) >= 2:
        counts = np.array([d["n"] for d in evaluated])
        paired = counts * [d["difference"] for d in evaluated]
        ix = block_indices(len(counts), 1, repeats=frozen["protocol"]["bootstrap_repeats"],
                           seed=frozen["protocol"]["bootstrap_seed"])
        ci = np.quantile(paired[ix].sum(axis=1) / counts[ix].sum(axis=1), [.025, .975]).tolist()
    daily = [dict(day=d["day"], n=d["n"], difference=d["difference"], session=d["session"],
                  **{name: {k: d[name][k] for k in ("brier", "paper")} for name in MODELS}) for d in days]
    registration = json.loads((folder / "registration.json").read_bytes())
    result = dict(**registration, dataset=frozen["dataset"], train_through=frozen["train_through"], training=frozen["training"],
                  training_rows=frozen["training_rows"], evaluated_days=len(evaluated), rows=n, daily=daily,
                  initial_holdout=frozen["initial_holdout"], pending=sorted(set(frozen["initial_holdout"]) - {d["day"] for d in days}),
                  difference=both["imbalance"]["brier"] - both["baseline"]["brier"] if n else None,
                  ci95=ci, settings=frozen["protocol"]["paper"], **both)
    atomic_json(folder / "scorecard.json", result)


def fit_and_score(root, owner, dataset_id, cutoff, progress):
    scope = directory(root, owner)
    progress(f"Fitting on whole sessions through {cutoff}")
    version = freeze(scope, dataset_id, cutoff)
    # Reload the registered bytes before opening any held-out rows.
    frozen = frozen_model(scope, version)
    for session in selected_dataset(scope, dataset_id)["sessions"]:
        if session["day"] in frozen["initial_holdout"]:
            progress("Scoring frozen models on " + session["day"])
            score_day(scope, version, session)
    publish_card(scope, version)
    return version


def score_completed(root, owner, version, day, progress):
    scope = directory(root, owner)
    frozen = frozen_model(scope, version)
    check_scoring(frozen, day)
    selected = selected_dataset(scope, frozen["dataset"])
    session = next((s for s in selected["sessions"] if s["day"] == day), None)
    if session is None:
        if day <= selected["sessions"][-1]["day"]:
            raise ValueError("A forward session must follow the original dataset.")
        progress("Verifying independent observations for " + day)
        session = build_session(root, owner, date.fromisoformat(day))
    score_day(scope, version, session)
    publish_card(scope, version)
    return version
