# TopBot action log on peteamdpc

The worker keeps broker intents, verified fills and daily P&L stops together in
the same synchronous SQLite WAL database. PostgreSQL remains the execution
authority. This store has no connection to the retired Journal tab.

## One-time transition

Verify healthy local disks, space for two extra copies plus 20 GiB per drive,
the protected runtime and cache ACLs, and the expected owner directories.
Confirm no competing writers. Use the normal full release to deploy compatible
readers first. Only then run the following from the verified release as the
host administrator with its full Git commit.

```powershell
.\scripts\install-topbot-audit.ps1 -Commit <full-sha>
```

The separate installer locks publication, checks the active release, makes a
verified preflight backup, uses the normal broker, research and graceful stop
gates and copies the final stopped state. It checks every copy before publishing
`topbot-audit/active-ssd-v1.json` under the D drive cache. The old log stays
read-only there. The worker opens the existing, owner-bound log under
`C:\ProgramData\TopSignal\runtime\topbot-audit-v1` after restart. A new owner
requires explicit provisioning. Never roll back to a build that ignores this
route, remove the route to change drives, or rearm trading during maintenance.
Inspect the staging audit directory, task state, STOP ownership and both
stores after any interrupted transition. Preserve every copy.

## Backups and recovery

Check the result, next run and a fresh receipt after installing the task.
`TopSignal Action Log Backup` runs as the limited service at 17:05 local Eastern
time Monday through Friday, including holidays. Missed starts run when available.
Failures retry three times at five-minute intervals. Each run takes a new full
SQLite snapshot under `D:\TopSignal\data\databento\topbot-audit-backups-v1`.
UTC names record actual capture time, including late starts. A 20 GiB reserve
applies. Monitor free space and Task Scheduler results. There is no automatic
pruning. At 276 MiB per copy, 260 copies use 70 GiB before growth.

Only completed directories with `verified.json` count. Ignore partial directories.
For a recovery drill, copy the chosen file to an isolated location, compare its
SHA-256, run SQLite integrity_check and compare the event sequence, fill count,
guard digest and storage identity. A local copy covers this log only. Maintain
separate off-device and PostgreSQL disaster recovery. Actual restoration requires
an offline, broker-reconciled transition that accounts for any later actions and
retains the original for investigation. Never switch live trading to a snapshot.
