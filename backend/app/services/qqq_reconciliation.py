"""Compare real QQQ executions with same-day Webull cumulative volume only."""


def prepare(db):
    # Kept in the capped options database, in the same transaction as the poll.
    # Premarket trades are never visible to regular-session print consumers.
    db.execute("""CREATE TABLE IF NOT EXISTS premarket_prints(
        symbol TEXT, trade_ms INTEGER, price TEXT, volume INTEGER, side TEXT, occurrence INTEGER,
        received_ns INTEGER NOT NULL, mode TEXT NOT NULL,
        PRIMARY KEY(symbol,trade_ms,price,volume,side,occurrence)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS reconciliation(
        open_ms INTEGER, symbol TEXT, received_ns INTEGER, snapshot_ns INTEGER,
        through_ms INTEGER, expected INTEGER, observed INTEGER, cut_ms INTEGER,
        attempts INTEGER, status TEXT, due REAL,
        PRIMARY KEY(open_ms,symbol)) WITHOUT ROWID""")
    db.execute("""CREATE INDEX IF NOT EXISTS repairs_due ON reconciliation(open_ms,due)
                  WHERE status='pending'""")
    db.execute("""CREATE TABLE IF NOT EXISTS poll_gaps(
        open_ms INTEGER, prior_ns INTEGER, resumed_ns INTEGER,
        PRIMARY KEY(open_ms,resumed_ns)) WITHOUT ROWID""")


def benchmark(volume, traded, receipt, start, end):
    if not volume or not traded or traded > min(receipt, end):
        return None
    if not (start-7200 <= traded < start-300 or start <= traded):
        return None
    return round(receipt*1e9), round(traded*1000), volume


def restore(db, start):
    return dict(db.execute("""SELECT symbol,due FROM reconciliation
        WHERE open_ms=? AND status='pending' ORDER BY due""", (int(start*1000),)))


def summary(db, start):
    counts = {}
    for status, count, delta in db.execute("""SELECT status,count(*),sum(expected-observed)
            FROM reconciliation WHERE open_ms=? GROUP BY status""", (int(start*1000),)):
        counts[status] = dict(series=count, difference=delta)
    return counts


def insert(db, code, mode, received, counts, *, early=False):
    table = "premarket_prints" if early else "prints"
    before = db.total_changes
    db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING", (
        (code, *key, occurrence, received, mode)
        for key, n in counts.items() for occurrence in range(1, n+1)))
    return db.total_changes-before


def volume(db, code, start, through, previous, early_added, counts, received):
    # Aggregate only the new time range for active strikes. Recount after a
    # late insert behind the watermark, or a provider correction.
    lower, base = start-7_200_000, 0
    if previous and previous[1] and previous[1] <= through and not early_added:
        prior = previous[1]
        oldest = min((key[0] for key in counts), default=prior+1)
        if oldest > prior or not db.execute("""SELECT 1 FROM prints WHERE symbol=?
                AND trade_ms BETWEEN ? AND ? AND received_ns=? LIMIT 1""",
                                           (code, oldest, prior, received)).fetchone():
            lower, base = prior+1, previous[3]
    for table in ("premarket_prints", "prints"):
        if (table == "premarket_prints" and lower >= start) or lower > through:
            continue
        base += db.execute(f"""SELECT coalesce(sum(volume),0) FROM {table}
            WHERE symbol=? AND trade_ms BETWEEN ? AND ?""", (code, lower, through)).fetchone()[0]
    return base


def reconcile(db, code, hours, received, target, counts, early_added, cut, *, repair, final):
    start = int(hours[0]*1000)
    prior = db.execute("""SELECT snapshot_ns,through_ms,expected,observed,cut_ms,attempts,status,due
        FROM reconciliation WHERE open_ms=? AND symbol=?""", (start, code)).fetchone()
    if target and target[0] > received:
        target = None
    if prior and prior[0] and (not target or prior[0] > target[0]):
        target = prior[:3]
    if not target and not cut and not prior and not final:
        return None, None
    snapshot, through, expected = target or (None, None, None)
    observed = volume(db, code, start, through, prior, early_added, counts, received) if target else None
    difference = expected-observed if target else None
    # An old volume match cannot resolve a more recent cut.
    cut_ms = prior[4] if prior else 0
    if cut:
        cut_ms = max(cut_ms, max(k[0] for k in counts))
    elif difference == 0 and through >= cut_ms:
        cut_ms = 0
    attempts = prior[5] if prior else 0
    if prior and prior[6] == "matched":
        attempts = 0
    if repair:
        attempts += 1
    due = None
    if final and (not snapshot or snapshot < (hours[1]+90)*1e9):
        status = "no_closing_benchmark"
    elif difference is not None and difference < 0:
        status = "excess"
    elif cut_ms or difference:
        status = "unresolved" if final or attempts >= 2 else "pending"
        if status == "pending":
            due = prior[7] if prior and prior[7] and not repair else received/1e9+(15 if attempts else 2)
    else:
        status = "matched"
    db.execute("""INSERT INTO reconciliation VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(open_ms,symbol) DO UPDATE SET received_ns=excluded.received_ns,
        snapshot_ns=excluded.snapshot_ns, through_ms=excluded.through_ms, expected=excluded.expected,
        observed=excluded.observed, cut_ms=excluded.cut_ms, attempts=excluded.attempts,
        status=excluded.status, due=excluded.due""",
               (start, code, received, snapshot, through, expected, observed, cut_ms, attempts, status, due))
    event = None
    if repair or cut or (prior and status != prior[6]) or (not prior and status != "matched"):
        event = dict(reason=status, difference=difference, attempts=attempts,
                     cut=int(cut), premarket=early_added)
    return due, event
