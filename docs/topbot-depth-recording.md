# Continuous TopBot depth recording

The [November 13 live audit](audits/2026-11-13/peteamdpc-health.md) verified this
independent task writing MNQ Z26 raw depth and totals without a browser, but also
found overnight coverage holes. Continuous collection is an objective, not a
losslessness guarantee. The boot-started recorder has no 6 p.m.–4 p.m. timer;
charts use a 6 p.m.–5 p.m. New York session with the market halt excluded. Bot
entry/flatten cutoffs do not stop this recorder.

The November 13 maintenance moved startup to protected local credentials and the
restricted `topsignal_depth_recorder` PostgreSQL role. Its independent v2 process
survived application deployments and a recoverable status-publication denial.
See [maintenance evidence and remaining acceptance](audits/2026-11-13/storage-maintenance.md).
The four verified overnight raw gaps remain explicit; no observations were invented.

The later [November 13 storage-policy change](audits/2026-11-13/depth-storage-policy.md)
raised the raw-plus-totals budget to 250 GiB and removed the age cutoff at the
owner's request, preserving the 10 GiB free-space safeguard.

The standalone research workspace was retired on November 10, 2026. Shared
read-only depth helpers, derived-feature tools, and the recorder remain in use
by Bot. Retiring the pages does not remove recorded segments or change host tasks.

Deployed on peteamdpc (`DESKTOP-6EUPDU1`) on October 30, 2026. The independent
`TopSignal Depth Recorder` Windows scheduled task records the active MNQ delivery
contract from the existing owner's ProjectX credentials. Its preserved dry-run
configuration is separate from the active practice bot's execution settings.
This recorder does not supply model inputs or place orders.

The [deployment audit](audits/2026-10-30/topbot-level2-recording.md) contains the
observed Level 2 verification, preservation checks and backup evidence.

## Host layout

| Purpose | Host path |
| --- | --- |
| Recorder bundle and config | `C:/ProgramData/TopSignal/tools/depth-recorder-storage-v3/` |
| Status, process lock and optional STOP file | `C:/ProgramData/TopSignal/runtime/depth-recorder/` |
| Raw compressed depth, trades and quotes | `D:/TopSignal/data/databento/depth-recordings-v1/` |
| Pinned Python dependencies | `C:/ProgramData/TopSignal/tools/storage-remediation-v2/backend/.venv/` |
| Protected credential environment | `C:/ProgramData/TopSignal/tools/storage-remediation-v2/.env.recorder` |

Storage follows [the Supabase storage policy](supabase-storage-policy.md). The
recording root must match `TOPSIGNAL_DATABENTO_CACHE_DIR/depth-recordings-v1`.
There are no new Supabase tables, historical cloud writes, or result arrays.
Credentials are read from local PostgreSQL through a dedicated read-only role for bot configuration
32. Both live-routing environment flags must be exactly `false`, and the bot
configuration must be `dry_run` for MNQ. The market client rejects order routes.

The task uses the existing limited `TopSignalSvc` account, runs without a browser
or interactive login, starts at boot, and has a one-minute restart-on-failure
setting and five-minute recovery trigger. An OS-owned lock and `IgnoreNew` task
policy prevent overlapping recorders. The service has read/execute access to its
code and modify access to its own recording/runtime directories. The recorder and API tasks use scheduler priority 4 (normal I/O/memory); optional
helpers retain background priority. Keep the pinned helper bundle available; a later dependency
upgrade must update and verify the recorder's config and scheduled Python path.

## Recording contract and limits

Each process creates a UTC-date/run-ID directory. Segments rotate after 60 seconds
or 16 MiB of uncompressed events. Active files end in `.ndjson.gz.partial`.
Completed gzip files have immutable `.segment.json` commit markers with both
compressed and uncompressed SHA-256 checksums, receipt index bounds, counts and
owner/stream scope. Flush/fsync runs about once per second while connected; sealing
finishes the gzip footer and fsyncs before publishing the marker.

Every recognized quote, trade and depth payload is preserved with its original
fields, provider timestamp, local UTC receipt timestamp and monotonic receipt
index. `seq` and `epoch` are preserved when supplied. No deliberate event sampling
is applied. Disconnects, reconnects, malformed envelopes and delivery rolls leave
explicit markers. Contract selection is rechecked every five minutes; each record
retains its actual delivery. This does not roll TopBot's trading configuration.

The owner-authorized recording budget is **250 GiB**, with **10 GiB free disk
space reserved** and **no age-based recording cutoff**. The protected recorder
config sets `max_bytes: 268435456000`, `reserve_bytes: 10737418240`, and
`review_after_days: null`. An integer review period retains the previous age
guard for other configurations; only explicit JSON `null` disables it. No old
recordings are deleted automatically.

A 32 MiB safety margin is checked before opening each segment. Free space is
checked continuously, with new uncompressed writes conservatively charged
between background inventory scans (normally every 15 minutes). A restart
immediately applies the current limits even when reusing an older inventory.
Reaching the recording budget, free-space floor, or stale-inventory boundary
stops recording and sets `state=storage_blocked`. These safeguards remain active;
removing the age cutoff does not waive storage or integrity checks.

Network reconnect delays are bounded at 60 seconds. Unacknowledged subscriptions
time out after 15 seconds, and absent server frames after 45 seconds; server
heartbeats permit quiet or closed markets without requiring price events.
Authentication/permission failures exit for a supervised fresh credential read.
Status reports exception types/codes without bearer tokens or exception strings.

Capture is not guaranteed lossless: provider/network omissions, bounded socket
buffers, process crashes and storage failures can leave gaps. An interrupted
partial file remains on the host for inspection and is excluded from verified
backups. No automatic truncation, repair or deletion is performed. A reconnect
does not backfill missed depth.

## Terminal resting liquidity

The API uses the independent recorder's matching status and health receipts to
identify its owner and active MNQ delivery at startup and on contract rolls.
The existing display hub collects depth and trades with no viewer. Other
Terminal deliveries join when first viewed and stay warm. A restart resumes
the current session's saved deliveries. Each full contract ID has its own book.
The recorder, trading worker, ladder, heatmap and liquidity signals never read
the chart cache.

Up to 100 observed levels per side are live. After a connection starts, the
observed range can span 100 ticks before every interior price has reported.
A zero at that moving edge can be a feed eviction. Terminal retains the last
size and provider timestamp as unconfirmed. Interior deletions, holes in renewed coverage
and prints strictly through a level remove old observations. A trade at the
level can be a partial fill. The chart requires fresh two-sided depth and hides
the overlay during interruptions. After a rebuild, only observed prices regain
live status. Cancellations outside coverage cannot be detected until new evidence
arrives. The cache starts empty on first installation and resets at 18:00 New York
time without backfilling raw recordings.

In **Layers**, **Cached liquidity** controls the faded, inset bars. Opacity
defaults to 55% of live intensity and ranges from 15% to 75%. Only display
preferences are saved in browser layouts. The authenticated depth stream
includes a separate initial projection and coalesced changes for Terminal.

The API checkpoints changed state every ten seconds and on graceful shutdown
under `TOPSIGNAL_DATABENTO_CACHE_DIR/terminal-depth-v1/<owner-hash>/current.sqlite3`.
An abrupt stop can lose changes since the last checkpoint. This derived cache
is bounded to 12 deliveries and 16,384 levels per side per delivery, retaining
the nearest levels at the limit. A typical 2,000 levels take about 80 KiB of
JSON. The one-row checkpoint has a 32 MiB payload limit, a 16,384-page SQLite
limit and a 10 GiB disk reserve. Storage failure logs a warning and leaves
in-memory collection running. No execution or cloud tables change.

## Health and operation

### Contract totals and imbalance history

The recorder's `record_contract_totals: true` option adds an independent compact
stream under `depth-recordings-v1/totals/<UTC date>/<run ID>/`. It runs without a
browser and uses the same `MarketByPriceBook` aggregate `volume` semantics as the
display ladder. It does not count orders, traders, executed volume, or
`currentVolume` as resting contracts. The totals cover **all observed levels**,
independent of the browser's selected level count. Separately recorded nearest
10/20/50/100-level totals and actual level counts allow comparable depth scopes.

Each `kind=book_totals` record contains UTC receipt time, monotonic time, raw
capture/receipt references, bid/ask contract sums and level counts, best bid/ask,
mid-price, spread, last trade price and age, and normalized imbalance:
`(bid_contracts - ask_contracts) / (bid_contracts + ask_contracts)`. Positive
values mean more observed bid contracts; an empty book has null imbalance.
Price outcomes can be joined later at 5/15/60-second horizons. No future prices
are used to construct measurements, and no predictive model is enabled.

All received depth changes update the in-memory book. Measurements are emitted
at most once per 250 ms during event activity, plus immediate boundary records.
Quiet intervals are not filled with fabricated observations. Reconnects, gaps,
contract changes, resets, and observed epoch changes clear prior book/trade state
and increment a generation. Missing sides, crossed/locked books, side updates
older than two seconds, and unreliable provider times are flagged. A fresh side
does not prove every resting level is fresh. Snapshot completeness and provider
sequence guarantees remain explicitly **unverified**; totals are observed-book
measurements, not a certified full exchange book or a proven trading signal.

Summary files use the existing compressed event envelope, `.segment.json` commit
markers, verification, and backup inclusion. They share the 250 GiB
recording budget and 10 GiB free-space reserve, without an age cutoff; raw capture is
unchanged. The summary stream has its own receipt index and `capture_id`; each
payload's `source_capture_id`/`source_index` identifies the latest raw input.
Backups snapshot committed files independently, so a referenced raw segment may
be sealed and backed up later. Summary measurements are self-contained.

`status.json` exposes `recording.contract_totals` with sample count, sealed byte
count, run ID, last durable write and the latest measurement. The independent
totals queue holds at most 8,192 events and 16 MiB of serialized payloads.
The book applies every accepted change but only sorts a full snapshot when
sampling. Raw writes never wait for the totals disk writer.

If either queue bound is reached, `skipped_derivations` counts missed raw
inputs and `contract_totals.backlog_gaps` counts contiguous runs of them.
The recorder hides the old `latest` during recovery, drains accepted inputs,
then writes a flagged totals boundary with the first and last missed source
indexes in `derivation_gap`. This clears the book, trade, rolling features and
execution interval. Sampling resumes automatically on subsequent receipts.
The gap stays in history. No synthetic event is inserted in raw capture.
Check `recovering`, `last_skipped_index`, fresh side timestamps and quality
flags before using new observations. A writer exception still disables totals
and reports its error separately. [Recovery Watch](recovery-watch.md) checks
both samples and writes independently of raw progress.

To verify only this compact history:

```powershell
& 'C:/ProgramData/TopSignal/releases/20261030-dashboard-18/backend/.venv/Scripts/python.exe' -B 'C:/ProgramData/TopSignal/tools/depth-recorder-v1/record_market_depth.py' --verify 'D:/TopSignal/data/databento/depth-recordings-v1/totals'
```

Read `status.json` for `state`, `at`, `last_frame_at`, acknowledgements, latest
depth receipt, event counts, durable index, reconnect/errors and storage bounds.
Counts are per process; segment manifests provide the retained history. A stale
status timestamp is not proof of a running recorder. Compare latest depth with
market hours and current quote/trade activity before diagnosing a feed outage.

`level2_observed=true` means fresh explicit ask/bid updates at multiple prices
were observed in a two-second receipt window. The price counts describe updates,
not a complete reconstructed order book. Old/invalid provider timestamps remain
recorded and are counted separately. `data_live=false` identifies the requested
ProjectX subscription environment; it is not a claim that prices are delayed.

`snapshot_completion_verified`, `provider_sequence_guarantee` and
`model_inputs_enabled` remain **false**. Sequence/reset/snapshot semantics and
paper-v2 feature timing must be validated before training or using this data for
decisions. Buying Level 2 or successfully recording it does not establish a
profitable model.

Run on the host to inspect status and verify completed segments:

```powershell
Get-ScheduledTask -TaskName 'TopSignal Depth Recorder'
Get-Content -Raw 'C:/ProgramData/TopSignal/runtime/depth-recorder/status.json'
& 'C:/ProgramData/TopSignal/releases/20261030-dashboard-18/backend/.venv/Scripts/python.exe' -B 'C:/ProgramData/TopSignal/tools/depth-recorder-v1/record_market_depth.py' --verify 'D:/TopSignal/data/databento/depth-recordings-v1'
```

For a graceful recorder-only stop, create its private STOP file and wait for
`state=stopped`, `reason=stop_file`, and the task to become Ready. Leave the STOP
file present to prevent the recovery trigger from restarting collection. To
resume, remove that exact STOP file and start `TopSignal Depth Recorder`.
These controls do not stop TopBot or alter its paper mode. Do not use the main
TopSignal runtime's STOP file for recorder maintenance.

### ProjectX market session

Set `shared_market_session` to true in the protected recorder configuration.
The service and the API use the same credential-scoped market login in
`runtime/depth-recorder/projectx-market-session-v1.sqlite3`. The bearer is
encrypted with a key derived from the broker credential and refreshed under a
cross-process lock. The API resolves this directory from its existing recorder
status path. Only Market Hub connections use the cache. The study and MNQ chart
share their read-only market subscription. On this host the MES chart requests
depth and trades for its own delivery on the same user's existing connection.
The last price comes from a ProjectX trade with its original timestamp. A
rejected trade subscription leaves the book available and marks the trade
feed unavailable. MES prints stay out of the MNQ study. Account subscriptions,
broker REST requests and the worker's own depth book retain their original paths.

Install recorder upgrades into a new protected tool directory. Preserve the
old task XML, configuration, code hashes, interpreter, service identity,
priority 4 and storage bounds. After the recorder has sealed an owned STOP,
switch only its task action. Release discovery follows that task and checks
the installed companion sources against the candidate. During verification,
sample raw market counts and depth receipt time, the worker's durable index
and drops, the study's processed time, and its latest valid trade print. A
provider ping can continue after the market session is replaced.

## Off-device backup

The existing `TopSignal Off-device Archive Backup` task includes completed depth
segments present at its snapshot boundary. Its configured 18:15 Eastern schedule
was **disabled** at the November 13 inspection; the latest full verified
off-device copy/restore was November 4. When authorized and enabled, it requires
the development PC to be on, the user signed in and private SSH available.
Recording itself has no development-PC dependency. Focused progress backups do
not protect later raw depth/worker archives.

The host helper is the recorder bundle's `backup_market_cache.py`. The installed
development tools remain under
`C:/Users/drews/.ssh/topbot-archive-20261028/scheduled-tools-v17/`, with the existing
private config and receipts beside that directory. Immutable snapshots are packed
into a single `.tar` for transfer, hashed before and after transfer, extracted
with path/type/size restrictions, and checked against their manifest. Python uses
Windows extended paths for deeply nested evidence; no registry policy changed.
Restore checks continue to verify the archived decision inputs and models.

The existing 250 GB budgets and 5 GB free-space floors remain. Capacity checks now
include the transport archive: up to two new copies on host staging and three on
the development PC for archive, extracted snapshot and restore. Transport files,
failed attempts and source evidence are retained. Daily full backups can reach
their separate budget sooner than the recording budget; review growth during
regular trading hours. Neither Git nor Supabase backs up these ignored files.
