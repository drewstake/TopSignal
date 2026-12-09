"""Preview/import a licensed chain or inspect the same point-in-time view served by the chart."""
import argparse
import json
from pathlib import Path
import sys
from time import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.nasdaq_gex_import import MAX_BYTES, parse_chain, timestamp
from app.services.nasdaq_gex_store import attest, preview, save, snapshot, store_path
from app.services.probabilistic_shadow import scope_hash


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Absolute TOPSIGNAL_DATABENTO_CACHE_DIR")
    parser.add_argument("--owner", required=True, help="Authenticated TopSignal owner ID")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "import"):
        cmd = commands.add_parser(action)
        cmd.add_argument("file", type=Path)
        cmd.add_argument("--source", default="")
        cmd.add_argument("--trade-date", default="")
        cmd.add_argument("--published-at", default="")
        cmd.add_argument("--stage", choices=["unclassified","preliminary","final"], default="unclassified")
        cmd.add_argument("--kind", choices=["daily","quotes"], default="daily")
        if action == "import":
            cmd.add_argument("--expected-id", required=True)
    cmd = commands.add_parser("levels")
    cmd.add_argument("--contract", required=True)
    cmd.add_argument("--as-of", help="ISO timestamp with offset, default now")
    cmd.add_argument("--reconstruct", action="store_true")
    cmd.add_argument("--scope", choices=["all","today"], default="all")
    cmd.add_argument("--mode", choices=["auto","daily","intraday","live"], default="auto")
    cmd = commands.add_parser("attest")
    cmd.add_argument("receipt", type=Path)
    cmd.add_argument("evidence", type=Path)
    args = parser.parse_args()
    if not args.root.is_absolute() or not args.root.is_dir():
        parser.error("Select an existing absolute filesystem cache root")
    path = store_path(scope_hash(args.owner), args.root)
    if args.action in {"preview","import"}:
        with args.file.open("rb") as f:
            raw = f.read(MAX_BYTES+1)
        chain = parse_chain(raw, source=args.source, trade_date=args.trade_date, published_at=args.published_at,
                            kind=args.kind, stage=args.stage, now=time())
        if args.action == "preview":
            result = preview(path, chain)
        else:
            if args.expected_id != chain["id"]:
                parser.error("File or metadata changed since preview")
            result = save(path, chain, raw)
    elif args.action == "attest":
        with args.receipt.open("rb") as f, args.evidence.open("rb") as evidence:
            attest(path, f.read(16385), evidence.read(2*1024**2+1))
        result = {"availability_receipt":"saved"}
    else:
        cutoff = timestamp(args.as_of) if args.as_of else time()
        if cutoff > time():
            parser.error("As-of time must be in the past")
        result = snapshot(path, args.contract, cutoff, args.scope, args.mode, args.reconstruct)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
