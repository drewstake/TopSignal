"""Weekly MNQ short observations and paired exit accounting from scoped, frozen evidence."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import re

import trade_review
from app.services.imbalance_study import broker_ids
from app.services.short_exit_replay import MODEL, replay_pair

CLASSES = ("lower", "equal", "higher", "unknown")


def stored_pairs(bundle, manifest, account):
    name = "exit-results.sqlite3"
    if name not in manifest["files"]:
        return {}
    if trade_review.sha(bundle/name) != manifest["files"][name]["sha256"]:
        raise ValueError("Exit results checksum mismatch")
    with closing(trade_review.readonly(bundle, name)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='short_exit_pairs'").fetchone():
            return {}
        pairs = {}
        for id_, digest, payload in db.execute("SELECT entry,hash,payload FROM short_exit_pairs WHERE account=? AND model=?",
                                               (account, MODEL)):
            if sha256(payload.encode()).hexdigest() != digest:
                raise ValueError("Short exit pair checksum mismatch")
            pairs[id_] = json.loads(payload)
        return pairs


def actual_exit(position, runner, ids, legs):
    if not position or position["flags"]:
        return None
    exits = set(position["fill_ids"]) - set(ids)
    if (not set(ids) <= set(position["fill_ids"]) or not exits
            or exits != set(broker_ids(runner, "exit_fill_id"))):
        return None
    rows = [legs[i] for i in exits]
    orders = {str(r["order_id"]) for r in rows}
    if orders != set(broker_ids(runner, "exit_order_id")) or any(r["side"] != "BUY" for r in rows):
        return None
    qty = sum(float(r["size"]) for r in rows)
    reason = ("Target" if orders <= set(broker_ids(runner, "target_order_id"))
              else "Stop" if orders <= set(broker_ids(runner, "stop_order_id")) else "Other")
    return dict(at=position["close_utc"], price=sum(float(r["price"])*float(r["size"]) for r in rows)/qty,
                reason=reason, gross=position["gross"], costs=position["known_costs"],
                fees_complete=position["fee_complete"], net=position["net"], fill_ids=sorted(exits),
                order_ids=sorted(orders))


def reconcile(actual, baseline):
    if not actual or not baseline:
        return dict(status="unavailable")
    diff = None if actual["net"] is None else round(baseline["net"]-actual["net"], 2)
    price_diff = baseline["price"]-actual["price"]
    seconds = (trade_review.timestamp(baseline["at"])-trade_review.timestamp(actual["at"])).total_seconds()
    different = []
    for name, changed in (("price", price_diff != 0), ("reason", baseline["reason"] != actual["reason"]),
                          ("net", diff is not None and diff != 0), ("time", seconds != 0)):
        if changed:
            different.append(name)
    return dict(status="discrepancy" if different else "matched" if diff is not None else "fees_incomplete",
                differences=different, baseline_minus_actual_points=price_diff, baseline_minus_actual_net=diff,
                baseline_minus_actual_seconds=round(seconds, 6))


def paper_trade(a, verified, legs, position, cache, owner, saved, through):
    runner, request = a["runner"], a["raw_request"]
    snapshot = request.get("strategySnapshot") or {}
    plan = (snapshot.get("rules") or {}).get("exit") or runner
    if plan.get("exit_mode") != "fixed":
        return None
    rows = [legs[i] for i in verified]
    quantity = sum(float(r["size"]) for r in rows)
    price = sum(float(r["price"])*float(r["size"]) for r in rows)/quantity
    times = {trade_review.timestamp(r["trade_timestamp"]) for r in rows}
    at = min(times)
    version = a["version"] or "unknown"
    evidence = request.get("entryEvidence") or {}
    ref = (evidence.get("pre_submit") or evidence.get("signal") or {}).get("evidence") or {}
    capture = ref.get("capture_id")
    folder = cache/"topbot-worker-evidence-v1"/sha256(owner.encode()).hexdigest()
    path = folder/(capture+".sqlite3") if isinstance(capture, str) and re.fullmatch("[a-f0-9]{32}", capture) else folder
    if not snapshot.get("research_cutoff"):
        snapshot = dict(snapshot, research_cutoff=(request.get("timeExit") or {}).get("deadline"))
    entry = dict(entry_id=a["id"], entry_price=price, entry_at=at.isoformat(), quantity=quantity,
                 contract_id=a["contract_id"], initial_stop_points=plan.get("initial_stop_points"),
                 take_profit_points=plan.get("take_profit_points"), strategy_snapshot=snapshot, through=through,
                 strategy_version_id=version, entry_fill_ids=verified, verified_common_fill_anchor=True)
    if len(times) != 1 or len({float(r["price"]) for r in rows}) != 1:
        # The runner retains weighted bracket prices. They cannot establish per-leg
        # stop/target assignment or which exit was working between staggered fills.
        pair = dict(status="unresolved", reason="ambiguous_split_fill_brackets", baseline=None, breakeven=None)
    elif (saved and (saved.get("status") == "paired" or not path.is_file())
          and saved.get("model") == MODEL and capture == saved.get("capture")
          and set(saved.get("entry_fill_ids", ())) == set(verified) and saved.get("contract") == a["contract_id"]
          and saved.get("entry_id") == a["id"] and saved.get("strategy_version") == version
          and saved.get("entry_price") == price and saved.get("quantity") == quantity
          and saved.get("initial_stop_points") == entry["initial_stop_points"]
          and saved.get("target_points") == entry["take_profit_points"] and saved.get("entry_at")
          and trade_review.timestamp(saved["entry_at"]) == at
          and all(not saved[k] or trade_review.timestamp(saved[k]["at"]).timestamp() <= through for k in ("baseline", "breakeven"))):
        pair = saved
    else:
        pair = replay_pair(path, capture, owner, entry)
    actual = actual_exit(position, runner, verified, legs)
    return dict(entry_id=a["id"], entry_at=at.isoformat(), entry_price=price, quantity=quantity,
                entry_fill_ids=list(verified), entry_order_id=str(a["provider_order_id"]), contract=a["contract_id"],
                version=version, actual=actual, simulated=pair, reconciliation=reconcile(actual, pair["baseline"]))


def report(data, attempts, matches, positions, fills, owner, account, config, start, end, cache, saved, manual,
           worker_signals=()):
    def in_window(at):
        return start <= trade_review.timestamp(at).timestamp() <= end

    scoped = [a for a in attempts if a.get("execution_mode", "live") == "live"
              and re.fullmatch(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}", a["contract_id"] or "")]
    receipts = [s for source in (data.get("mnq_short_signals", ()), worker_signals)
                for s in source if s["account"] == account and s["config"] == config]
    legs = {str(f["source_trade_id"]): f for f in fills}
    closed = {p["bot_entry_ids"][0]: p for p in positions if p["attribution"] == "bot"}
    unassigned = {i: p for p in positions if p["attribution"] == "not_bot" for i in p["fill_ids"]}
    verified, by_episode, trades = {}, defaultdict(list), []
    for a in scoped:
        runner = a["runner"]
        partial = a["status"] == "cancelled" and runner.get("terminal_partial_fill") is True
        ids = matches.verified(dict(a, status="submitted") if partial else a)
        if any(legs[i]["pnl"] is not None for i in ids):
            ids = ()
        if ids:
            verified[a["id"]] = ids
            if partial and a["id"] not in closed and ids[0] in unassigned:
                pos = unassigned[ids[0]]
                if set(pos["fill_ids"]) == set(ids) | set(broker_ids(runner, "exit_fill_id")):
                    closed[a["id"]] = pos
        if a["side"] != "SELL":
            continue
        if ids and in_window(min(trade_review.timestamp(legs[i]["trade_timestamp"]) for i in ids)):
            trade = paper_trade(a, ids, legs, closed.get(a["id"]), cache, owner, saved.get(a["id"]), end)
            if trade:
                trades.append(trade)
        if a["episode"]:
            key = a["contract_id"], a["capture"], a["episode"]
            by_episode[key].append(a)
            depth = ((a["raw_request"].get("entryEvidence") or {}).get("signal") or {})
            if depth.get("checked_at"):
                # A lost/legacy live receipt stays unknown. A historical candle cannot fill it.
                receipts.append(dict(account=account, config=config, contract=key[0], capture=key[1], episode=key[2], version=a["version"],
                    at=depth["checked_at"], attempt_id=a["id"], decision_id=a.get("bot_decision_id"),
                    classification="unknown", earlier_high=None, recent_high=None, difference_points=None,
                    coverage_reason="no_frozen_signal_receipt", origin="attempt_without_observation"))
    grouped = defaultdict(list)
    for s in receipts:
        grouped[s["contract"], s.get("capture"), s["episode"]].append(s)
    signals = []
    for key, checks in grouped.items():
        # A later recheck can explain a fill or skip. It can never replace the first feature.
        checks.sort(key=lambda s: (trade_review.timestamp(s["at"]), s["origin"] == "attempt_without_observation",
                                   s["origin"] == "worker_qualification"))
        first = checks[0]
        if not in_window(first["at"]):
            continue
        attempts_here = by_episode[key]
        filled = [a for a in attempts_here if a["id"] in verified]
        reasons = {s["skip_reason"] for s in checks if s.get("skip_reason")}
        if not attempts_here and any(s["origin"] == "worker_qualification" for s in checks) and any(
                p["contract"] == first["contract"] and entry in verified
                and trade_review.timestamp(p["open_utc"]) <= trade_review.timestamp(first["at"]) < trade_review.timestamp(p["close_utc"])
                for entry, p in closed.items()):
            reasons.add("Bot position already open")
        for a in attempts_here:
            if a["status"] in ("blocked", "rejected", "cancelled") and not a["provider_order_id"]:
                reasons.add(a.get("reason") or a["status"])
        pending = any(a["status"] in ("pending", "submitted", "submission_unknown") for a in attempts_here)
        disposition = "filled" if len(filled) == 1 else "skipped" if reasons and not filled and not pending else "unknown"
        entry_id = filled[0]["id"] if disposition == "filled" else None
        actual = actual_exit(closed.get(entry_id), filled[0]["runner"], verified[entry_id], legs) if entry_id else None
        decision_checks = {s["decision_id"]: {k: s.get(k) for k in ("at", "version", "earlier_high", "recent_high",
            "difference_points", "classification", "coverage_reason")} for s in reversed(checks) if s.get("decision_id")}
        signals.append(dict(first, version=first.get("version") or "unknown", disposition=disposition,
                            skip_reasons=sorted(reasons), entry_id=entry_id, actual_net=actual and actual["net"],
                            entry_fill_ids=list(verified.get(entry_id, ())),
                            decision_ids=sorted(decision_checks), decision_checks=decision_checks,
                            blocked_ids=sorted({s["blocked_id"] for s in checks if s.get("blocked_id")})))
    manual_rows = []
    bot_fill_ids = {i for ids in verified.values() for i in ids}
    for p in positions:
        if (p["attribution"] == "not_bot" and p["side"] == "SHORT" and in_window(p["open_utc"])
                and bot_fill_ids.isdisjoint(p["fill_ids"])):
            confirmation = next((m for m in manual if m["account"] == account and m["contract"] == p["contract"]
                                 and set(m["fill_ids"]) == set(p["fill_ids"])), None)
            if confirmation:
                manual_rows.append(dict(attribution="manual", open_at=p["open_utc"], close_at=p["close_utc"],
                                        quantity=p["qty_max"], actual_net=p["net"], fill_ids=p["fill_ids"],
                                        observation=confirmation.get("observation")))
    versions = sorted({s["version"] for s in signals+trades})
    summaries = []
    for version in versions:
        groups = []
        for classification in CLASSES:
            group = [s for s in signals if s["version"] == version and s["classification"] == classification]
            outcomes = Counter(s["disposition"] for s in group)
            nets = [s["actual_net"] for s in group if s["actual_net"] is not None]
            groups.append(dict(classification=classification, signals=len(group), fills=outcomes["filled"],
                skips=outcomes["skipped"], disposition_unknown=outcomes["unknown"],
                coverage_unknown=len(group) if classification == "unknown" else 0,
                actual_closed=len(nets), actual_net=round(sum(nets), 2) if nets else None))
        rows = [t for t in trades if t["version"] == version]
        valid = [t["simulated"] for t in rows if t["simulated"]["status"] == "paired"]
        summaries.append(dict(version=version, signals=groups, verified_fixed_shorts=len(rows), paired=len(valid),
            unresolved=len(rows)-len(valid), net_difference=round(sum(s["net_difference"] for s in valid), 2) if valid else None,
            losses_reduced=sum(s["baseline"]["net"] < 0 and s["net_difference"] > 0 for s in valid),
            winners_cut_short=sum(s["baseline"]["net"] > 0 and s["net_difference"] < 0 for s in valid),
            discrepancies=sum(t["reconciliation"]["status"] == "discrepancy" for t in rows)))
    return dict(model=MODEL, by_version=summaries, signals=signals, trades=trades, manual=manual_rows)


def markdown(report):
    def money(n):
        return "—" if n is None else f"{n:+,.2f}"

    study = report["short_research"]
    through = trade_review.timestamp(report["through"]).astimezone(trade_review.ET)
    lines = [f"# MNQ short research · week ending {report['week_ending']}", "",
             f"Account {report['account']} · TopBot configuration {report['config']} · through {through:%b %d, %H:%M %Z}.",
             "", "Each signal uses the first recorded check of its episode. Actual net P&L uses reconciled broker exits "
             "with complete fees. Paper differences are breakeven minus the original fixed bracket, in USD. "
             "Coverage starts with recorded live observations. An unavailable signal or exit path limits the sample.", ""]
    if not study["by_version"]:
        lines.extend(["No qualifying short signals or verified fixed-bracket short fills in this snapshot.", ""])
    for summary in study["by_version"]:
        lines += [f"## Strategy `{summary['version']}`", "", "### Signals and actual fills", "",
                  "| High | Signals | Fills | Skips | Disposition unknown | Coverage unknown | Closed with net | Actual net USD |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for s in summary["signals"]:
            lines.append(f"| {s['classification']} | {s['signals']} | {s['fills']} | {s['skips']} | "
                         f"{s['disposition_unknown']} | {s['coverage_unknown']} | {s['actual_closed']} | {money(s['actual_net'])} |")
        lines += ["", "### Paired paper exits", "",
                  "| Verified fills¹ | Resolved pairs | Net difference USD | Losses reduced | Winners cut short | Unresolved | Baseline discrepancies |",
                  "|---:|---:|---:|---:|---:|---:|---:|",
                  f"| {summary['verified_fixed_shorts']} | {summary['paired']} | {money(summary['net_difference'])} | "
                  f"{summary['losses_reduced']} | {summary['winners_cut_short']} | {summary['unresolved']} | {summary['discrepancies']} |", ""]
        for t in study["trades"]:
            if t["version"] != summary["version"]:
                continue
            p, rec, actual = t["simulated"], t["reconciliation"], t["actual"]
            baseline, alt = p["baseline"] or {}, p["breakeven"] or {}
            detail = f"Actual exit {actual['price']:,.2f}, net {money(actual['net'])} USD" if actual else "Actual exit unreconciled"
            if baseline:
                detail += f". Paper baseline {baseline['price']:,.2f}, net {money(baseline['net'])} USD"
            if alt:
                detail += f". Paper alternative {alt['price']:,.2f}, net {money(alt['net'])} USD"
            if rec["status"] != "unavailable":
                detail += (f". Baseline minus broker {rec['baseline_minus_actual_points']:+g} points, "
                           f"{money(rec['baseline_minus_actual_net'])} USD, {rec['baseline_minus_actual_seconds']:+g} seconds")
                if rec["differences"]:
                    detail += " ("+", ".join(rec["differences"])+")"
            if p["status"] == "unresolved":
                detail += ". Unresolved — "+p["reason"].replace("_", " ")
            lines.append(f"- Entry {t['entry_id']} · {detail}.")
        lines.append("")
    lines += ["¹ One verified TopBot entry is one trade, including a multi-contract entry. "
              "Only resolved pairs enter paper totals.", ""]
    if study["manual"]:
        lines += ["## Owner-confirmed manual trades", ""]
        for m in study["manual"]:
            opened = trade_review.timestamp(m["open_at"]).astimezone(trade_review.ET)
            lines.append(f"- {opened:%b %d, %H:%M:%S %Z} · {m['quantity']:g} MNQ short · actual net {money(m['actual_net'])} USD. "
                         + (m["observation"] or ""))
        lines.append("")
    return "\n".join(lines)
