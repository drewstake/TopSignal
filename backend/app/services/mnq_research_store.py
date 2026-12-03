"""Owner-scoped, content-addressed files for the MNQ book experiment."""
import json
import re
from pathlib import Path

from tools.backup_market_cache import filesystem_path
from tools.depth_recording import atomic_json, checksum
from tools.read_depth_history import safe_path
from .depth_research import digest

SCHEMA = "mnq-imbalance-research-v1"
ID = r"[0-9a-f]{64}"


def directory(root, owner_hash):
    if not re.fullmatch(ID, owner_hash):
        raise ValueError("Invalid recording owner.")
    return filesystem_path(safe_path(Path(root) / SCHEMA / owner_hash, Path(root)))


def read_version(path, version):
    if not re.fullmatch(ID, version):
        raise ValueError("Invalid version.")
    value = json.loads(path.read_bytes())
    if digest(value) != version:
        raise ValueError("Saved research manifest failed its content check.")
    return value


def save_version(path, value):
    if path.exists():
        read_version(path, digest(value))
    else:
        atomic_json(path, value)


def session_manifest(scope, version):
    return read_version(scope / "sessions" / version / "manifest.json", version)


def verify_files(folder, manifest):
    for name in ("rows.parquet", "exclusions.parquet"):
        if checksum(folder / name) != manifest["files"][name]:
            raise ValueError("Saved research rows failed their content check.")


def selected_dataset(scope, version):
    return read_version(scope / "datasets" / (version + ".json"), version)


def frozen_model(scope, version):
    return read_version(scope / "experiments" / version / "frozen.json", version)
