"""Compare observed QQQ setups with earlier SPY rejections. Filesystem reads only."""
import argparse
from collections import defaultdict
from contextlib import closing, ExitStack
from datetime import date, datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import zlib

LOOKBACK = 30
WINDOW = 10
MAX_GAP = 3
RETURN = .05


def reaction(samples, at, direction, required=None):
    """Samples use receipt time, provider time, midpoint, currently known primary strikes, capture."""
    prior = {}
    touched = {}
    recovered = {}
    previous = source = last_provider = None
    complete = True
    for receipt, provider, mid, strikes, capture in samples:
        if receipt > at or receipt < at-LOOKBACK:
            continue
        if (previous is None and receipt > at-LOOKBACK+MAX_GAP) or (
                previous is not None and (receipt-previous > MAX_GAP or source != capture
                                          or provider < last_provider)):
            complete = False
            prior, touched, recovered = {}, {}, {}
        previous, source, last_provider = receipt, capture, provider
        if not strikes or not mid or not 0 <= receipt-provider <= 2:
            complete = False
            prior, touched, recovered = {}, {}, {}
            continue
        strikes = set(strikes)
        if required is not None:
            strikes &= {required}
        touched = {k: t for k, t in touched.items() if k in strikes}
        recovered = {k: t for k, t in recovered.items() if k in strikes}
        now = {}
        for key in strikes:
            distance = round(direction*(mid-key[1]), 6)
            now[key] = distance
            if prior.get(key, 0) > 0 and distance <= 0:
                touched[key] = receipt
                recovered.pop(key, None)
            elif key in touched and distance >= RETURN:
                recovered[key] = receipt
                del touched[key]
        prior = now
    if previous is None or at-previous > MAX_GAP or at-last_provider > MAX_GAP:
        return None
    matches = [(t, key) for key, t in recovered.items() if at-t <= WINDOW]
    if matches:
        t, key = max(matches)
        return dict(option=key[0], strike=key[1], seconds_before=round(at-t, 3))
    return False if complete else None


def spy_samples(db, at):
    rows = db.execute("""SELECT q.received,q.provider,q.bid,q.ask,w.call,w.put,w.available,w.expiry
                         FROM quotes q LEFT JOIN walls w ON w.available=q.publication
                         WHERE q.received BETWEEN ? AND ? ORDER BY q.received""", (at-LOOKBACK, at))
    for t, provider, bid, ask, call, put, start, end in rows:
        walls = [('C', call), ('P', put)] if start and start <= t < end else []
        yield t, provider, (bid+ask)/2, walls, 'SPY'


def qqq_samples(tape, levels, at, contract, day):
    publications = iter(levels.execute(
        "SELECT available,payload FROM levels WHERE available BETWEEN ? AND ? ORDER BY available",
        (at-LOOKBACK-20, at)))
    nxt = next(publications, None)
    expiry, walls = 0, []
    rows = tape.execute("""SELECT received_ns,provider_time,bid,ask,capture FROM events
        WHERE received_ns BETWEEN ? AND ? AND kind='quote' ORDER BY received_ns,id""",
        (int((at-LOOKBACK)*1e9), int(at*1e9)))
    for ns, provider, bid, ask, capture in rows:
        t = ns/1e9
        while nxt and nxt[0] <= t:
            published, raw = nxt
            nxt = next(publications, None)
            d = json.loads(zlib.decompress(raw))
            s = d['scopes'].get('today')
            walls = []
            if (d['contract'] == contract and s and s['expirations'] == [day]
                    and d['valued'] <= published == d['available']):
                expiry = min(d['qqq_at']+20, d['future_at']+20, s['oldest']+30)
                walls = [(w['side'], w['strike']) for w in s['walls'] if w['rank'] == 1]
        bid, ask = float(bid or 0), float(ask or 0)
        mid = (bid+ask)/2 if 0 < bid <= ask < 1e4 and ask-bid <= .05 else None
        yield t, float(provider or 0)/1000, mid, walls if t < expiry else [], capture


def classify(qqq, spy):
    if qqq is None or spy is None:
        return 'unknown'
    if qqq:
        return 'both' if spy else 'qqq_only'
    return 'spy_only' if spy else 'neither'


def decisions(events):
    used = set()
    for t, key, d in events:
        if d.get('reserved') or not d.get('recovered') or d.get('reason') not in ('confirmed', 'level_used'):
            continue
        s = d['setup']
        wall = s['side'], s['strike']
        directional = (*wall, s['direction'])
        if d['reason'] == 'confirmed':
            used.add(wall)
            scope = 'current'
        elif wall not in used or directional in used:
            continue
        else:
            scope = 'additional'
        used.add(directional)
        yield t, key, s, scope


def signals(history, spy, tape, levels, account, config, day):
    events = defaultdict(dict)
    for key, stage, at, payload in history.execute(
            """SELECT setup,stage,at,payload FROM events WHERE account=? AND config=? AND day=?
               AND stage IN ('approach','decision','simulation','expiry') ORDER BY at,seq""", (account, config, day)):
        events[key][stage] = (at, json.loads(payload))
    ordered = sorted((ev['decision'][0], key, ev['decision'][1]) for key, ev in events.items() if 'decision' in ev)
    for at, key, s, scope in decisions(ordered):
        ev = events[key]
        approach = ev.get('approach', (None, {}))[1]
        direction = s['direction']
        q = reaction(qqq_samples(tape, levels, at, approach.get('contract'), day), at,
                     direction, (s['side'], s['strike']))
        p = reaction(spy_samples(spy, at), at, direction)
        sim = ev.get('simulation', (None, {}))[1]
        scored = (sim.get('status') == 'complete' and sim.get('model') == 'mnq-sampled-v2'
                  and sim.get('start') == at and sim.get('direction') == direction
                  and math.isfinite(sim.get('net', float('nan'))))
        yield dict(day=day, at=at, strike=s['strike'], option=s['side'], direction=direction,
                   scope=scope, qqq=q, spy=p, group=classify(q, p), expired='expiry' in ev,
                   simulation=sim.get('status', 'unresolved'), net=sim['net'] if scored else None)


def compare(rows):
    result = {}
    for strategy in ('current', 'directional'):
        groups = {}
        for group in ('both', 'qqq_only', 'spy_only', 'neither', 'unknown'):
            selected = [r for r in rows if r['group'] == group and
                        (strategy == 'directional' or r['scope'] == 'current')]
            net = [r['net'] for r in selected if r['net'] is not None]
            groups[group] = dict(signals=len(selected), scored=len(net), wins=sum(x > 0 for x in net),
                                 win_rate=round(sum(x > 0 for x in net)/len(net), 4) if net else None,
                                 average_net=round(sum(net)/len(net), 2) if net else None)
        paired, single = groups['both'], groups['qqq_only']
        groups['both_minus_qqq_only'] = {
            metric: round(paired[metric]-single[metric], 4)
            if paired['scored'] and single['scored'] else None
            for metric in ('win_rate', 'average_net')
        }
        result[strategy] = groups
    return result


def report(root, account, config, start, end):
    health = json.loads((root/'depth-recordings-v1'/'recording-health.json').read_bytes())
    owner = health['owner_hash']
    if not re.fullmatch('[0-9a-f]{64}', owner) or not 0 <= (end-start).days < 92:
        raise ValueError('Use a valid recorder and up to 92 calendar days')
    with ExitStack() as stack:
        def read(folder, file):
            path = root/folder/owner/file
            return stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)))
        spy = read('spy-walls-v1', 'study.sqlite3')
        history = read('topbot-reclaims-v1', 'setups.sqlite3')
        tape = read('webull-qqq-tape-v1', 'qqq.sqlite3')
        levels = read('qqq-levels-v1', 'levels.sqlite3')
        days = history.execute("""SELECT DISTINCT day FROM events WHERE account=? AND config=?
            AND day BETWEEN ? AND ? ORDER BY day""", (account, config, start.isoformat(), end.isoformat())).fetchall()
        rows = [item for day, in days for item in signals(history, spy, tape, levels, account, config, day)]
        return dict(asof=time.time(), days=[day for day, in days], comparisons=compare(rows), signals=rows)


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv('.env')
    parser = argparse.ArgumentParser()
    parser.add_argument('--account', type=int, required=True)
    parser.add_argument('--config', type=int, required=True)
    parser.add_argument('--start', type=date.fromisoformat, required=True)
    parser.add_argument('--end', type=date.fromisoformat, required=True)
    args = parser.parse_args()
    print(json.dumps(report(Path(os.environ['TOPSIGNAL_DATABENTO_CACHE_DIR']), args.account,
                            args.config, args.start, args.end), indent=2))
