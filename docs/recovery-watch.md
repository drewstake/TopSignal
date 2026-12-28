# Recovery checks and incident delivery

## December 25 drill

All times below are UTC. The last full off-device receipt is December 23 at
23:03:38. Its isolated file restore covered 211,803 files and 75,398,208,703
bytes. Generation time 22:52:40 is the manifest assembly time. Individual
members can be older. The focused 23:37 MNQ check covers only 15 files.

| Scope | Restored material | Newest independent evidence |
|---|---|---|
| PostgreSQL | 62 encrypted generations through Dec 21 22:45 | Host publication Dec 24 22:45, 45 tables and 20,966 rows |
| Credentials, runtime environment and device authentication | 62 of each through Dec 21 22:45 | Dec 25 06:26 isolated drill described below |
| Protected configuration | Nov 14 00:28 snapshot, separate member verification | Current task configuration coverage unknown |
| Depth | 104,155 sealed data and metadata pairs | Dec 25 06:14 durable write during holiday closure |
| Trade progress | 217,587,712-byte online snapshot | Dec 25 06:28 fresh per-scope writes and position reads |
| Options | 4,275,967,141 bytes in four stores | Public and tape database files modified Dec 24 22:56, individual options 18:35. File activity cannot prove valid quotes |
| Worker evidence | 350 files, 24,793,848,023 bytes | Dec 25 06:25 file activity. Original decision inputs and model checked in Dec 23 restore |
| Databento originals | 3 archives, 70,968,968 bytes | Included in full file verification. No new import inferred |
| Retired Journal | Nov 13 19:24 encrypted generation and verification receipts | Preserved in Dec 23 restore. No new decryption attempted |

The Dec 21 regular session in the isolated file restore contained MNQ H27
trades in all 390 minutes. The 466 overlapping segments contained 11,054,082
records including boundary frames. Manifest, compressed and uncompressed hashes,
counts and consecutive local indexes passed. This cannot prove provider
completeness. SQLite integrity passed. The trading session including the evening
had 20 fills, 5 positions and 98 execution events.

The isolated PostgreSQL 17 cluster on the host used the five encrypted files
whose hashes matched the off-device restore. A random loopback port, private
directory and fresh administrator separated it from execution. All 45 table
fingerprints, 20,676 rows, sequences, a credential and absence of execution
authority passed. In-process ASGI requests verified device issuance, restart and
revocation on a separate auth copy. Test clusters were stopped. Retain the
protected receipt and recovery material. **Host-loss recovery remains unknown.**
The documented development-PC key directory was absent. Verify independent key
custody before relying on this copy. No schedule or retention was changed.

At 06:25 the depth monitor reported 43,008,168,347 bytes against 250 GiB,
978 GB volume free and a 10 GiB reserve. The restored depth set was 41.46 GB.
The difference is about 1.55 GB across different snapshot boundaries, not a
daily rate. Progress grew about 3.80 MB before WAL. On the receiver, two
75.40 GB trees consume at least 150.80 GB of a 250 GB budget before staging
and scratch. Review both limits before any [archive work](topbot-market-archive.md#streamed-catch-up-and-incremental-pulls-december-22-2026).

## Repeatable checks

Run `python backend/tools/recovery_watch.py inventory <protected-archive-root>`
on the receiver. It checks the receipt, manifest pin and scope totals without
scanning live recordings. Null fields and missing prefixes are unknown.
A file restore cannot establish that encrypted members can be used.

Run `python backend/tools/recovery_watch.py probe <private-host-json>` on
peteamdpc. Supply `cache`, `recorder_status` (the independent task status),
`execution_status` and `database_env_file` (local read-only backup role).
Use an identity with read-only access to these files. The worker check reads
the execution lease. Exposure checks cover unresolved order submissions,
emergency actions, failed pending timed exits and live exits requiring review.
A healthy managed position and verified-flat accounting alone do not raise
this alert. A passing check does not assert broker flatness. Quiet market closures
suppress only data and write age checks. A complete off-device receipt older
than 36 hours is stale regardless of local dump activity.

On an always-on machine independent of the viewer and host, invoke
`python recovery_watch.py watch <private-receiver-json>` every 30 seconds
with a single non-overlapping runner. Configure `probe` as a pinned SSH argument
array with a restricted read-only remote command, `state` as a private durable
path and `notify` as a local alert adapter argument array. The adapter receives
one JSON incident, state and timestamp on stdin. Return success only after
delivery. Deduplicate retries by that tuple. Malformed output, stale heartbeats
and timeout raise a host incident without clearing other faults. The offline
drill uses separate probe and adapter processes with no API or viewer. No
live recipient or recurring monitor was provisioned in this drill.

## Receiver on peteamdpc

The **TopSignal Recovery Watch** Windows task runs independently of the API,
worker and viewing PC. It checks local health every 30 seconds. Look in
**Event Viewer → Windows Logs → Application** for that source. Event 5101
opens an incident and 5102 reports recovery. A failed timed exit requires
checking the account, protection and orders directly in ProjectX. The monitor
has no broker actions. Host power loss or a network outage can prevent delivery.
Keep the separate receiver option above for whole-host monitoring.

The [one-time installer](../scripts/install-recovery-watch.ps1) runs from
the verified release with the protected service credential and an approved
Gmail address. It copies the read-only probe and its imports into a private
tool directory. Task priority is 7. Verify the task and
`C:\ProgramData\TopSignal\tools\recovery-watch\state\status.json` after
installation. Check the pinned files against a reviewed release before
upgrading them. The task does not follow API switches.

### Enable or rotate email

From a private terminal in the viewing checkout, run
`python scripts/enable-recovery-email.py`. Verify the displayed address.
Use a dedicated [Google app password](https://support.google.com/accounts/answer/185833)
for that account if available. Enter it only at the hidden prompt.
The helper uses the pinned host connection. The host tests delivery from
and to the same account before saving a Windows-protected credential in the
restricted tool directory. It picks up changes on the next cycle.
Check for the test email and verify that `email_configured` is true.
Revoke that app password in Google when retiring this integration.

Event Viewer and email track incidents separately. Without the daily summary,
enabling mail reports currently open, unmuted incidents once, then emails
each alert and recovery. A delivery failure leaves the transition pending
with a stable message ID for retries.

On peteamdpc, `"mute_backup_emails": true` in the protected
`C:\ProgramData\TopSignal\tools\recovery-watch\host.json` suppresses email
alerts, retries and recoveries for the local execution backup and off-device
backup freshness. The monitor reads this setting every cycle. Set it to
`false` or remove it to resume backup emails, including any active warning.
Check `email_muted` in `state\status.json` for the active exclusions.
Windows events, probe results, other mail and backup schedules are unchanged.

### Daily email on peteamdpc

Set `"daily_email_summary": true` in the same protected `host.json`. The
receiver sends one summary on the first check at or after **5 PM New York
time** each trading day, including quiet days and shortened sessions. It
skips Saturday, Sunday and full closures on TopSignal's MNQ calendar.
Weekend activity rolls into the next trading day's report.

Only a new **Order or exit reconciliation** alert goes out immediately,
including on weekends. This covers unresolved submissions, failed or
unconfirmed exits and emergency actions, and failure to read the execution
checks. Verify orders and protection in ProjectX. The next summary includes
the recovery. The worker, market, recorder and host health checks continue
to log changes immediately in Windows. Their email waits for the summary.
The existing backup mute applies to the whole report.

Recording issues must last **at least two minutes** to appear in the
summary. This covers trade progress, the depth recorder heartbeat, market
connection, depth updates, durable writes, order-book totals and recording
storage reserve. During MNQ hours the totals check requires a sample from
the current raw capture and a durable totals write within 30 seconds. An
active recovery or disabled totals stream fails the check. A reported
totals error remains visible during a scheduled closure.
Each check has its own timer from the first failed observation. A recovery
before 120 seconds excludes both changes, even if several short incidents
occur. A recovery at exactly 120 seconds qualifies. A newer incident still
under two minutes at 5 PM stays out of the open list and can qualify for
the next report. Timers survive restarts. Windows logs every change, and
the threshold never delays order or exit warnings.

On upgrade, check the current recording totals against Windows events.
The old summary stores no duration for completed incidents, so the new
receiver starts those counts fresh and keeps the last known start of
ongoing recording issues. Other checks retain their counts.

The report lists qualifying open checks, alert and recovery counts, and the last
change per check since the previous successful summary. The receiver saves
these counts and any pending urgent warning in `state\email.json` across
restarts. It retries a failed summary that evening with the same message ID.
If it misses the evening, the next scheduled report includes those counts.
Check `daily_email_summary`, `recording_min_seconds`, `last_summary` (last
successful date) and `email` in `state\status.json`. Set `daily_email_summary`
to `false` to return to individual messages.
Updating the independent task requires verifying both
`recovery_watch.py` and `recovery_host.py` against the reviewed release.

### Planned deployments

During a full release, the host delays new **worker** and **trade progress**
emails from the start of the graceful stop through startup checks or rollback.
Windows Event Viewer records both transitions. A check that recovers in that
window produces no email. If it still fails on the first fresh check after
the switch, the monitor applies the usual email rules. In daily mode
the two-minute trade progress timer starts on that fresh check.
It normally checks every 30 seconds. Existing incidents, pending deliveries
and all other checks keep their usual behavior.

The release script writes `release-switch.json` in the administrator-controlled
monitor directory after preflight. It removes its notice on success or error.
The monitor shows the commit in `state\status.json` under `release_switch`
while the notice applies. A missing, invalid or future-dated notice leaves
alerts on. A notice expires five minutes after it starts even if the release
process dies. Staging, research waits, dashboard updates and manual stops
never start this window.

## Full release proposal

December 23 timing receipts showed 29 of 55 activation attempts in regular
hours and 676 seconds of API interruption. During active trading, stage with
`--prepare-only` and resume the identical SHA in a quiet window. Before
adoption, agree on the monitored account roster and require fresh read-only
positions and orders for every account, including manual accounts outside bot
scope. Missing evidence or exposure defers activation. The simulation in
`scripts/test_release.py` exercises this proposal separately from the production
gates. Dashboard eligibility, research waits and all switch checks are unchanged.
