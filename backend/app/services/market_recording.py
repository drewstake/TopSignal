"""Read sealed ProjectX captures without touching the recorder or its indexes."""
from time import monotonic

from tools.depth_heatmap import Inventory, InventoryPaused
from tools.read_depth_history import read_manifest, verified_rows

from .probabilistic_shadow import cache_root, scope_hash
from .trade_progress import timestamp

BOUNDARIES = {"connect", "disconnect", "roll", "gap", "reset", "end"}


def recorded_events(owner, start, stop, *, seconds=12, max_bytes=192 * 1024**2):
    """Yield in capture order. Never join overlapping captures or skip a broken seal."""
    root = cache_root() / "depth-recordings-v1"
    deadline = monotonic() + seconds
    index = Inventory(root)
    try:
        entries = index.scan(since_ms=int(start * 1000), should_stop=lambda: monotonic() > deadline)
    except InventoryPaused as exc:
        raise TimeoutError from exc
    if index.errors:
        raise ValueError("Unverified recording inventory")
    scope = scope_hash(str(owner))
    selected = [e for e in entries if e["owner"] == scope and e["data_live"] is False
                and e["first_ms"] <= stop * 1000 and e["last_ms"] >= int(start * 1000)]
    # The consumer may stop after finding its closing quote. Check for a
    # second overlapping run before allowing that early return.
    if len({e["capture"] for e in selected}) > 1:
        raise ValueError("Ambiguous capture boundary")
    last = None
    for entry in sorted(selected, key=lambda e: (e["first_ms"], e["capture"], e["first_index"])):
        marker = entry["marker"]
        manifest = read_manifest(marker, root)
        if manifest != entry["manifest"] or marker.name[:8] != manifest["file"][:8]:
            raise ValueError("Changed receipt")
        max_bytes -= manifest["uncompressed_bytes"]
        if max_bytes < 0 or monotonic() > deadline:
            raise TimeoutError
        rows = verified_rows(marker, manifest, root, raw_events=True)
        if (not rows or rows[0]["received_at"] != manifest["first_received_at"]
                or rows[-1]["received_at"] != manifest["last_received_at"]):
            raise ValueError("Receipt time mismatch")
        for row in rows:
            received = timestamp(row["received_at"])
            if row["source"] != "projectx" or received is None:
                raise ValueError("Invalid event")
            if last is not None and (last[0] != row["capture_id"] or last[1]+1 != row["index"]
                                     or received < last[2]):
                yield received, None
            last = row["capture_id"], row["index"], received
            if start <= received <= stop:
                yield received, row
        if monotonic() > deadline:
            raise TimeoutError
