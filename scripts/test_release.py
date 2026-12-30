"""Executable release regressions: no broker, database or host connection."""
import hashlib
import base64
import contextlib
import importlib.util
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
import zipfile

import release
import ship
from release_lib import archive_members, extract_bundle, safe_name, sha256, verify_bundle, verify_files

spec = importlib.util.spec_from_file_location("release_host", Path(__file__).with_name("release-host.py"))
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)
spec = importlib.util.spec_from_file_location("benchmark", Path(__file__).with_name("benchmark-backend-tests.py"))
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="ts-release-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()

    def test_cloud_retirement_profile_preserves_local_settings_and_handles_multiline_secrets(self):
        for folder in ('backend','frontend'):
            (self.root/folder).mkdir()
        path = self.root/'backend/.env'
        local = ('DATABASE_URL=postgresql+psycopg://app:fixture@127.0.0.1:5433/topsignal\n'
                 'TOPSIGNAL_EXECUTION_STORAGE=local_postgres\nAUTH_REQUIRED=true\n'
                 'TOPSIGNAL_LOCAL_AUTH_MODE=trusted_device\nTOPSIGNAL_LOCAL_AUTH_DB=C:/private/auth.sqlite3\n'
                 'TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION=false\nCREDENTIALS_ENCRYPTION_KEY="keep$literal"\n')
        path.write_text(local+'SUPABASE_KEY="first\nsecond"\nJOURNAL_IMAGE_STORAGE_BACKEND=supabase\n')
        frontend = self.root/'frontend/.env.local'
        frontend.write_text('VITE_SUPABASE_URL=https://unused.invalid\nVITE_LOCAL_AUTH_ENABLED=true\n')
        host.retire_cloud_configuration(self.root)
        self.assertEqual(path.read_text(),local)
        self.assertEqual(frontend.read_text(),'VITE_LOCAL_AUTH_ENABLED=true\n')
        path.write_text(local.replace('AUTH_REQUIRED=true','AUTH_REQUIRED=false'))
        with self.assertRaisesRegex(ValueError,'local authority'):
            host.retire_cloud_configuration(self.root)

    def bundle_fixture(self, source=None):
        source = source or {"backend/app/main.py": b"tested source", "scripts/release.py": b"release command"}
        dist = {"frontend/dist/index.html": b"<html>tested</html>", "frontend/dist/assets/a.js": b"code"}
        manifest = {"version": 1, "validated": True, "git_commit": "a" * 40, "archives": {}}
        for name, key, files in (("source.zip", "source_sha256", source), ("frontend.zip", "dist_sha256", dist)):
            with zipfile.ZipFile(self.bundle / name, "w") as archive:
                for path, data in files.items():
                    archive.writestr(path, data)
            manifest[key] = {p: hashlib.sha256(data).hexdigest() for p, data in files.items()}
            manifest["archives"][name] = sha256(self.bundle / name)
        (self.bundle / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    def test_environment_copy_is_independent_and_rejects_links_and_copy_failures(self):
        source = self.root / "environment"
        (source / "Lib/site-packages/__pycache__").mkdir(parents=True)
        (source / "Lib/site-packages/package.py").write_text("original")
        ignored = source / "Lib/site-packages/__pycache__/package.pyc"
        ignored.write_bytes(b"ignored bytecode")
        before = host.inventory(source)
        destination = self.root / "copy"
        host.copy_environment(source, destination)
        self.assertEqual(host.inventory(destination), before)
        self.assertFalse((destination / "Lib/site-packages/__pycache__").exists())
        (destination / "Lib/site-packages/package.py").write_text("changed")
        self.assertEqual(host.inventory(source), before)
        with patch.object(host, "is_link", side_effect=lambda path: path == ignored):
            with self.assertRaisesRegex(ValueError, "Nested links"):
                host.copy_environment(source, self.root / "linked")
        self.assertFalse((self.root / "linked").exists())
        with patch.object(host.shutil, "copy2", side_effect=OSError("disk failure")):
            with self.assertRaisesRegex(OSError, "disk failure"):
                host.copy_environment(source, self.root / "failed")
        self.assertEqual(host.inventory(source), before)

    def test_parallel_inventory_matches_serial_and_never_accepts_links_or_read_failure(self):
        root = self.root / "tree"
        root.mkdir()
        expected = {}
        for number in range(40):
            file = root / f"file-{number}.py"
            file.write_bytes(bytes([number]) * 100)
            expected[file.name] = sha256(file)
        self.assertEqual(host.inventory(root, workers=1), expected)
        self.assertEqual(host.inventory(root), expected)
        with patch.object(host, "is_link", side_effect=lambda path: path.name == "file-1.py"):
            with self.assertRaisesRegex(ValueError, "Linked release"):
                host.inventory(root)
        with patch.object(host, "sha256", side_effect=OSError("unreadable")):
            with self.assertRaisesRegex(OSError, "unreadable"):
                host.inventory(root)

    def test_extracts_verified_bundle_without_changing_previous_release(self):
        self.bundle_fixture()
        previous = self.root / "previous"
        previous.mkdir()
        sentinel = previous / "keep"
        sentinel.write_bytes(b"old source")
        destination = self.root / "new"
        extract_bundle(self.bundle, destination, sha256(self.bundle / "manifest.json"))
        self.assertEqual((destination / "backend/app/main.py").read_bytes(), b"tested source")
        self.assertEqual(sentinel.read_bytes(), b"old source")
        with self.assertRaisesRegex(ValueError, "already exists"):
            extract_bundle(self.bundle, destination, sha256(self.bundle / "manifest.json"))

    def test_archive_tampering_writes_nothing(self):
        self.bundle_fixture()
        with (self.bundle / "frontend.zip").open("ab") as stream:
            stream.write(b"tampered")
        destination = self.root / "new"
        with self.assertRaisesRegex(ValueError, "checksum"):
            extract_bundle(self.bundle, destination, sha256(self.bundle / "manifest.json"))
        self.assertFalse(destination.exists())

    def test_unexpected_files_missing_files_case_aliases_and_traversal_rejected(self):
        for files in ({"../outside": b"x"}, {"A.py": b"x", "a.py": b"x"}, {"backend/.env": b"private"}, {"backend/storage/data": b"history"}):
            with self.subTest(files=list(files)):
                self.bundle_fixture(files)
                with self.assertRaises(ValueError):
                    verify_bundle(self.bundle)
        self.bundle_fixture()
        with self.assertRaisesRegex(ValueError, "inventory"):
            archive_members(self.bundle / "source.zip", {"missing.py": "0" * 64,
                "backend/app/main.py": hashlib.sha256(b"tested source").hexdigest(),
                "scripts/release.py": hashlib.sha256(b"release command").hexdigest()})

    def test_windows_path_escapes_and_devices_rejected(self):
        for path in ("C:/escape", "/escape", "a\\b", "a/../b", "a//b", "./a", "a./b", "NUL.txt", "a/COM1"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                safe_name(path)

    def test_file_drift_detected(self):
        file = self.root / "model.py"
        file.write_text("approved model")
        expected = {file.name: sha256(file)}
        verify_files(self.root, expected)
        file.write_text("different model")
        with self.assertRaisesRegex(ValueError, "drift"):
            verify_files(self.root, expected)

    def test_broker_gate_rejects_exposure_uncertainty_and_changed_settings(self):
        good = {"config_sha256": "a", "runs": {"1": {"id": 2, "status": "running"}},
                "unresolved_attempts": 0, "accounts": [{"simulated": True, "can_trade": True, "positions": 0, "orders": 0}]}
        host.check_gate_snapshot(good, good, True)
        for key, value in (("positions", 1), ("orders", 1), ("simulated", None), ("can_trade", False)):
            bad = json.loads(json.dumps(good))
            bad["accounts"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                host.check_gate_snapshot(bad, good, True)
        for key, value in (("config_sha256", "b"), ("runs", {}), ("unresolved_attempts", 1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                host.check_gate_snapshot(dict(good, **{key: value}), good, True)
        exposed = json.loads(json.dumps(good))
        exposed["accounts"][0]["positions"] = 1
        host.check_gate_snapshot(exposed, good, False)  # Legitimate post-start trading is preserved.

    def test_proposed_full_switch_waits_for_manual_account_even_with_flat_bot(self):
        flat = dict(positions=0, orders=0)
        snapshot = dict(unresolved_attempts=0, accounts=[dict(flat, simulated=True, can_trade=True)])
        host.check_gate_snapshot(snapshot, None, True)
        for manual in (dict(flat, positions=1), dict(flat, orders=1), {}, dict(flat, orders=None)):
            with self.assertRaisesRegex(host.WaitForSwitch, "Monitored accounts"):
                host.review_full_switch(snapshot, [manual], active_trading=False)
        with self.assertRaisesRegex(host.WaitForSwitch, "quiet window"):
            host.review_full_switch(snapshot, [flat], active_trading=True)
        host.review_full_switch(snapshot, [flat], active_trading=False)
        with self.assertRaises(ValueError):
            host.review_full_switch(dict(snapshot, unresolved_attempts=1), [flat], active_trading=False)

    def test_open_research_windows_block_activation_unless_explicitly_accepted(self):
        observed = {"open_research_windows": [{"entry_id": 7, "account_id": 1, "cutoff": "2026-11-11T17:25:00+00:00"},
                                              {"entry_id": 8, "account_id": 1, "cutoff": "2026-11-11T18:05:00+00:00"}]}
        with self.assertRaisesRegex(ValueError, "2 post-exit research windows are open until 2026-11-11T18:05"):
            host.check_research_windows(observed, {})
        with self.assertRaises(ValueError):
            host.check_research_windows(observed, {"accept_research_window_gaps": "yes"})
        host.check_research_windows(observed, {"accept_research_window_gaps": True})
        host.check_research_windows({"open_research_windows": []}, {})

    def test_research_approval_is_scoped_to_one_wait_and_the_exact_host_commit(self):
        revision = "a" * 40
        wait = ship.ResearchWait(self.root, revision, "full-1")
        sample = {"ready": False, "research": True, "reason": "Two open research windows"}
        wait.report(sample)
        ship.approve_research_gaps(self.root, revision)
        # Abandoned approval must not carry into a resumed invocation of the same SHA.
        resumed = ship.ResearchWait(self.root, revision, "full-1")
        self.assertFalse(resumed.consume())
        with self.assertRaisesRegex(ValueError, "No research-window"):
            ship.approve_research_gaps(self.root, revision)

        resumed.report(sample)
        with self.assertRaisesRegex(ValueError, "Invalid research-window"):
            ship.approve_research_gaps(self.root, "b" * 40)
        ship.approve_research_gaps(self.root, revision)
        self.assertTrue(resumed.consume())
        observed = {"open_research_windows": [{"cutoff": "tomorrow"}]}
        with self.assertRaisesRegex(ValueError, "different release"):
            host.check_research_windows(observed, {"git_commit": "b" * 40}, resumed.approved_commit)
        host.check_research_windows(observed, {"git_commit": revision}, resumed.approved_commit)
        self.assertEqual(observed["research_gap_approved_for"], revision)
        resumed.report({"ready": False, "reason": "Broker exposure"})
        with self.assertRaisesRegex(ValueError, "No research-window"):
            ship.approve_research_gaps(self.root, revision)

    def test_prepared_dashboard_reuses_only_exact_stage_and_still_verifies_view(self):
        revision = "a" * 40
        base = "b" * 40
        files = {"index.html": "digest"}
        config = self.root / "connection.json"
        config.write_text(json.dumps(dict(key="fixture", host="viewer@host", repository="owner/repo",
                                          staging_root="C:/staging")))
        from argparse import Namespace
        args = Namespace(host_config=config, rollback=None, prepare_only=False, install_publisher=False,
                         recover_market_session=False)
        run = dict(url="ci", createdAt="2026-11-19T12:00:00Z", attempt=1, databaseId=3,
                   jobs=[dict(name="Frontend quality", startedAt="2026-11-19T12:00:00Z",
                              completedAt="2026-11-19T12:01:00Z", conclusion="success")])
        for staged, actions in ((dict(digest="hash", files=files), ["activate"]),
                                (dict(digest="hash", files={}), ["stage", "activate"]),
                                (dict(digest="old", files=files), ["stage", "activate"])):
            with self.subTest(staged=staged), contextlib.ExitStack() as stack:
                target = Mock(staging="C:/staging")
                target.state.return_value = dict(backend=base, active=None, publisher=True, complete=True,
                                                 companions={}, files={}, release="C:/running")
                target.ps.return_value = json.dumps(staged)
                target.dashboard.return_value = {}
                for name, value in dict(ROOT=self.root, Host=lambda _: target, git=lambda *args: revision,
                                        select_commit=lambda *args: revision, ci_status=lambda *args: run,
                                        ci_artifact=lambda *args: (self.bundle, "hash"), inspect_artifact=lambda *args: files,
                                        verify_dashboard_attempt=lambda *args: None,
                                        output=lambda *args, **kwargs: b'{"lane":"dashboard","reason":"label"}').items():
                    stack.enter_context(patch.object(ship, name, value))
                view = stack.enter_context(patch.object(ship, "verify_page"))
                ship.ship(args, stack)
                self.assertEqual([c.args[0] for c in target.dashboard.call_args_list], actions)
                view.assert_any_call(files, revision, route=f"/dashboard-builds/{revision}/index.html")
                view.assert_called_with(files, revision)
                self.assertEqual(target.upload.call_count, 1 + (staged["digest"] != "hash"))

    def test_interrupted_switch_cannot_stage_another_release(self):
        from argparse import Namespace
        revision = "a"*40
        config = self.root / "connection.json"
        config.write_text(json.dumps(dict(key="fixture", host="viewer@host", repository="owner/repo",
                                          staging_root="C:/staging")))
        for state in (dict(complete=False), dict(complete=True, active="b"*40, dashboard_verified=False)):
            with self.subTest(state=state), contextlib.ExitStack() as stack:
                target = Mock()
                target.state.return_value = state
                with patch.multiple(ship, ROOT=self.root, Host=lambda _: target, git=lambda *args: revision,
                                    select_commit=lambda *args: revision), self.assertRaisesRegex(ValueError, "lacks"):
                    ship.ship(Namespace(host_config=config, rollback=None), stack)
                target.dashboard.assert_not_called()
                target.upload.assert_not_called()

    def test_gate_validates_every_time_and_only_uses_legacy_code_for_old_previous(self):
        previous, candidate = self.root / "old", self.root / "candidate"
        old, security, access = Mock(), Mock(), Mock()
        with patch.dict("sys.modules", {"app.main": old, "app.runtime_security": security,
                                       "app.projectx_access": access}):
            self.assertIs(host.gate_client_factory(previous, previous), old._projectx_client_for_user)
            old._validate_runtime_security_configuration.assert_called_once_with()
            self.assertIs(host.gate_client_factory(candidate, previous), access.projectx_client_for_user)
            installed = previous / "backend/app/runtime_security.py"
            installed.parent.mkdir(parents=True)
            installed.touch()
            self.assertIs(host.gate_client_factory(previous, previous), access.projectx_client_for_user)
            self.assertEqual(security.validate_runtime_security_configuration.call_count, 2)
            security.validate_runtime_security_configuration.side_effect = RuntimeError("unsafe")
            for root in (candidate, previous):
                with self.assertRaisesRegex(RuntimeError, "unsafe"):
                    host.gate_client_factory(root, previous)
            with patch.dict("sys.modules", {"app.runtime_security": None}), self.assertRaises(ImportError):
                host.gate_client_factory(candidate, previous)
            old._validate_runtime_security_configuration.assert_called_once_with()

    def test_recording_gate_rejects_loss_restart_missing_state_and_durability_regression(self):
        first = {"1": {"state": "recording", "capture_id": "same", "durable_events": 10, "dropped_events": 0}}
        host.check_recording(first, {"1": dict(first["1"], durable_events=20)})
        for key, value in (("capture_id", "different"), ("state", "error"), ("durable_events", 9), ("dropped_events", 1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                host.check_recording(first, {"1": dict(first["1"], **{key: value})})
        with self.assertRaises(ValueError):
            host.check_recording({}, {})

    def test_restart_disarm_is_allowed_only_after_start_and_without_settings_drift(self):
        before = {"config_sha256": "before", "configs": {"1": {"id": "1", "enabled": "True",
                  "updated_at": "before", "order_size": "1"}},
                  "runs": {"1": {"id": 2, "status": "running", "dry_run": False, "stop_reason": None}},
                  "unresolved_attempts": 0,
                  "accounts": [{"simulated": True, "can_trade": True, "positions": 0, "orders": 0}]}
        after = json.loads(json.dumps(before))
        after["config_sha256"] = "after"
        after["configs"]["1"].update(enabled="False", updated_at="after")
        after["runs"]["1"].update(status="stopped", stop_reason="worker_restart_requires_rearm")
        with self.assertRaises(ValueError):
            host.check_gate_snapshot(after, before, True)
        host.check_gate_snapshot(after, before, True, allow_restart_disarm=True)
        for area, key, value in (("configs", "order_size", "2"), ("configs", "enabled", "True"),
                                 ("runs", "id", 3), ("runs", "status", "error"),
                                 ("runs", "stop_reason", "manual_stop"), ("runs", "dry_run", True)):
            bad = json.loads(json.dumps(after))
            bad[area]["1"][key] = value
            with self.subTest(area=area, key=key), self.assertRaises(ValueError):
                host.check_gate_snapshot(bad, before, True, allow_restart_disarm=True)
        after["accounts"][0]["positions"] = 1
        with self.assertRaises(ValueError):
            host.check_gate_snapshot(after, before, True, allow_restart_disarm=True)

    def test_practice_capture_requires_live_review_and_uses_exact_dates(self):
        candidate = dict(config_id=1, run_id=2, account_id=3, name="PRAC-V2-111-222", scheduled=True)
        observed = dict(configs={"1": dict(enabled="True", order_size="1", updated_at="old")},
                        runs={"1": dict(id=2)}, accounts=[dict(account_id=3, orders=0, positions=0)])
        dates = ["2026-12-24T18:00:00Z", "2026-12-28T19:30:00Z"]
        review = dict(approved=True, provider_name=candidate["name"], expires_at=dates[-1], session_ends=dates)
        activity = dict(config=dict(enabled=True), runs=[dict(id=2, status="running", dry_run=False)],
                        profit_guard=dict(available=True, trigger=None, error=None), practice_review=review)
        with patch.object(host, "local_headers"), patch.object(host, "practice_read", return_value=activity) as read:
            def capture():
                return host.capture_practice(candidate, observed, "ship-1")
            self.assertEqual(capture()["ends"], dates)
            self.assertEqual(capture()["settings"], {"order_size": "1"})
            for fields in ({"approved": False}, {"session_ends": []}, {"expires_at": dates[0]},
                           {"provider_name": "EXPRESS-V2-111-222"}):
                with patch.dict(review, fields):
                    self.assertIsNone(capture())
            with patch.dict(activity["profit_guard"], trigger="daily_loss_limit_reached"):
                self.assertIsNone(capture())
            with patch.dict(activity["runs"][0], id=4):
                self.assertIsNone(capture())
            with patch.dict(observed["accounts"][0], orders=1):
                self.assertIsNone(capture())
            activity["practice_review"] = None
            self.assertIsNone(capture())
            candidate["scheduled"] = False
            stats = dict(account_id=3, exit_settings=dict(open_trades=[], future_entries=dict(
                bot_enabled=True, reviewed_entry_cutoff=dates[0])))
            read.side_effect = [activity, stats]
            self.assertEqual(capture()["ends"], dates[:1])
            stats["exit_settings"]["future_entries"]["reviewed_entry_cutoff"] = None
            read.side_effect = [activity, stats]
            self.assertIsNone(capture())

    def test_practice_handoff_is_one_shot_and_requires_all_receipts(self):
        dates = ["2030-01-02T19:30:00+00:00"]
        transfer = dict(release="ship-1", config_id=1, run_id=2, account_id=3, ends=dates)
        config = dict(release_id="ship-1")
        before = dict(practice=transfer, configs={"1": {"enabled": "True"}}, config_sha256="old",
                      runs={"1": dict(id=2, status="running", dry_run=False)})
        after = dict(configs={"1": {"enabled": "False"}}, config_sha256="new", restart_disarmed=True,
                     runs={"1": dict(id=2, status="stopped", dry_run=False, stop_reason="worker_restart_requires_rearm")},
                     unresolved_attempts=0, accounts=[dict(positions=0, orders=0, simulated=True, can_trade=True)])
        for name, obj in (("broker-before", before), ("broker-latest", after), ("practice-stopped", transfer),
                          ("recording-verification", {"verified": False})):
            host.write_json(self.root / (name + ".json"), obj)
        def finish():
            return host.resume_practice(self.root, config, "a" * 32)
        with patch.object(host, "local_headers", return_value={}), patch.object(host, "urlopen") as send, \
                patch.object(host, "practice_read") as read:
            with self.assertRaises(ValueError):
                finish()
            (self.root / "task-after.xml").touch()
            with self.assertRaises(ValueError):
                finish()
            host.write_json(self.root / "recording-verification.json", {"verified": True})
            with patch.dict(after["accounts"][0], positions=1):
                host.write_json(self.root / "broker-latest.json", after)
                with self.assertRaises(ValueError):
                    finish()
            host.write_json(self.root / "broker-latest.json", after)
            send.assert_not_called()
            send.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"run_id": 3, "previous_id": 2, "status": "running"})
            heartbeat = host.datetime.fromtimestamp(host.time.time() + 5, host.timezone.utc).isoformat()
            read.return_value = dict(config={"enabled": True}, practice_review=dict(
                approved=True, session_verified=False, session_ends=["2030-01-02T19:30:00Z"]),
                runs=[dict(id=3, account_id=3, dry_run=False, status="running",
                             last_heartbeat_at=heartbeat)])
            self.assertEqual(finish()["run_id"], 3)
            with self.assertRaises(FileExistsError):
                finish()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(json.loads(send.call_args.args[0].data), {"nonce": "a" * 32})

    def test_independent_recording_rejects_restart_loss_stale_status_and_regression(self):
        before = {"pid": 123, "capture_id": "capture", "rejected_events": 0, "errors": 0, "durable_events": 100}
        host.check_independent_recording(before, dict(before, durable_events=101))
        for key, value in (("pid", 124), ("capture_id", "new"), ("rejected_events", 1),
                           ("errors", 1), ("durable_events", 99)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                host.check_independent_recording(before, dict(before, **{key: value}))
        path = self.root / "depth-recorder/status.json"
        path.parent.mkdir()
        status = {"at": host.datetime.now(host.timezone.utc).isoformat(), "state": "recording", "pid": 123,
                  "recording": {"run_id": "capture", "durable_event_index": 100}, "errors": 0, "storage": {}}
        path.write_text(json.dumps(status))
        self.assertEqual(host.independent_recording({"runtime_root": str(self.root)})["pid"], 123)
        status["at"] = "2000-01-01T00:00:00+00:00"
        path.write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, "stale"):
            host.independent_recording({"runtime_root": str(self.root)})

    def test_capacity_recovery_requires_current_mnq_429_and_quiet_storage(self):
        path = self.root / "depth-recorder/status.json"
        path.parent.mkdir()
        stamp = host.datetime.now(host.timezone.utc).isoformat()
        status = dict(at=stamp, state="reconnecting", pid=123, schema="mnq-depth-recorder-status-v1",
                      contract_id="CON.F.US.MNQ.Z26", paper_only=True, broker_mutation_calls=0,
                      errors=3, last_error=dict(at=stamp, status_code=429),
                      recording=dict(run_id="capture", durable_event_index=80, counts={}), storage={})
        cfg = {"runtime_root": str(self.root)}
        path.write_text(json.dumps(status))
        self.assertTrue(host.interrupted_market_session(cfg)["capacity_rejection"])
        for change in (dict(last_error=dict(at=stamp, status_code=401)),
                       dict(last_error=dict(at="2000-01-01T00:00:00+00:00", status_code=429)),
                       dict(state="recording"), dict(contract_id="CON.F.US.ES.Z26"),
                       dict(storage={"blocked_reason": "low_space"}), dict(broker_mutation_calls=1)):
            path.write_text(json.dumps({**status, **change}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                host.interrupted_market_session(cfg)
        path.write_text(json.dumps(status))
        path.with_name("STOP").touch()
        with self.assertRaises(ValueError):
            host.interrupted_market_session(cfg)

    def test_market_recovery_requires_same_capture_and_two_advancing_market_samples(self):
        cfg = {"runtime_root": str(self.root)}
        (self.bundle / "owned-stop.txt").write_text("owned")
        (self.root / "STOP").write_text("owned")
        before = dict(state="reconnecting", pid=123, capture_id="capture", contract="CON.F.US.MNQ.Z26",
                      rejected_events=0, errors=4, durable_events=90, capacity_rejection=True,
                      counts={"depth": 3, "trade": 2, "quote": 1})
        (self.bundle / "recorder-session-interrupted.json").write_text(json.dumps(before))
        def live(n):
            return dict(before, state="recording", fresh_depth=True, subscribed=True, durable_events=90+n,
                        counts={k: v+n for k, v in before["counts"].items()})

        one, two = live(4), live(8)
        for change in (dict(capture_id="another"), dict(rejected_events=1), dict(errors=5),
                       dict(pid=22), dict(contract="CON.F.US.MNQ.H27")):
            with self.subTest(change=change), patch.object(host, "time") as clock, \
                    patch.object(host, "market_recovery_reading", side_effect=[one, {**two, **change}]):
                clock.monotonic.side_effect = [0, 1, 2]
                with self.assertRaises(ValueError):
                    host.restore_market_session(self.bundle, cfg)
                self.assertFalse((self.bundle / "recorder-before.json").exists())
        for change in (dict(subscribed=False), dict(fresh_depth=False), dict(durable_events=one["durable_events"]),
                       dict(counts={**two["counts"], "trade": one["counts"]["trade"]})):
            self.assertFalse(host.market_advanced(one, {**two, **change}))
        with patch.object(host.time, "sleep"), patch.object(host, "market_recovery_reading",
                                                          side_effect=[before, one, one, two]):
            host.restore_market_session(self.bundle, cfg)
        self.assertEqual(json.loads((self.bundle / "recorder-before.json").read_bytes()), two)
        self.assertEqual(json.loads((self.bundle / "recorder-session-interrupted.json").read_bytes()), before)

    def test_recording_startup_precedes_all_three_verified_samples(self):
        self.bundle.mkdir(exist_ok=True)
        baseline = {"pid": 123, "capture_id": "independent", "rejected_events": 0, "errors": 0, "durable_events": 10}
        (self.bundle / "host.json").write_text("{}")
        (self.bundle / "broker-latest.json").write_text(json.dumps({"configs": {"1": {
            "account_id": "100", "enabled": "True"}}, "runs": {"1": {"status": "running"}}}))
        (self.bundle / "recorder-before.json").write_text(json.dumps(baseline))
        app = dict(state="recording", capture_id="worker", dropped_events=0, durable_events=1)
        samples = [{"100": {k: None for k in app}}] + [{"100": dict(app, durable_events=i)} for i in range(1, 5)]
        warming = host.StudyStarting("reconnecting")
        receipt = self.bundle / "recording-verification.json"
        with patch.object(host, "independent_recording", return_value=baseline) as independent, \
                patch.object(host, "recording", side_effect=samples), patch.object(host.time, "sleep") as sleep, \
                patch.object(host, "study_freshness", side_effect=[warming, warming, ["ready"], ["fresh"]]):
            host.monitor_recording(self.bundle)
            self.assertEqual(independent.call_count, 5)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 5, 10, 10])
        result = json.loads(receipt.read_text())
        self.assertEqual(len(result["startup_samples"]), 2)
        self.assertEqual([row["100"]["durable_events"] for row in result["samples"]], [2, 3, 4])
        self.assertEqual(result["study_freshness"], ["fresh"])
        receipt.unlink()
        with patch.object(host, "independent_recording", return_value=baseline), \
                patch.object(host, "recording", return_value={"100": app}), patch.object(host.time, "sleep"), \
                patch.object(host, "study_freshness", side_effect=[["fresh"], warming]):
            with self.assertRaises(host.StudyStarting):
                host.monitor_recording(self.bundle)
        self.assertFalse(receipt.exists())

    def test_recording_startup_does_not_retry_capture_faults_or_ignore_timeout(self):
        raw = dict(pid=123, capture_id="independent", rejected_events=0, errors=0, durable_events=15)
        app = dict(state="recording", capture_id="worker", dropped_events=0, durable_events=10)
        for fault in (dict(dropped_events=1), dict(capture_id="new"), dict(durable_events=9),
                      dict(state="failed"), {k: None for k in app}):
            with self.subTest(fault=fault), patch.object(host, "independent_recording", return_value=raw), \
                    patch.object(host, "recording", side_effect=[{"100": app}, {"100": {**app, **fault}}]), \
                    patch.object(host.time, "sleep"), patch.object(host, "study_freshness", side_effect=host.StudyStarting):
                with self.assertRaises(ValueError):
                    host.recording_startup({}, {}, [100], raw)
        with patch.object(host, "recording", return_value={"100": app}), patch.object(host.time, "sleep"), \
                patch.object(host, "study_freshness", side_effect=host.StudyStarting) as study:
            with patch.object(host, "independent_recording", side_effect=[dict(raw, durable_events=19), raw]):
                with self.assertRaisesRegex(ValueError, "regressed"):
                    host.recording_startup({}, {}, [100], raw)
            with patch.object(host, "independent_recording", return_value=raw), \
                    patch.object(host.time, "monotonic", side_effect=[0, 91]):
                with self.assertRaisesRegex(ValueError, "timed out"):
                    host.recording_startup({}, {}, [100], raw)
            study.side_effect = ValueError("scope mismatch")
            with patch.object(host, "independent_recording", return_value=raw):
                with self.assertRaisesRegex(ValueError, "scope mismatch"):
                    host.recording_startup({}, {}, [100], raw)

    def test_only_processing_or_scheduled_closure_passes_freshness(self):
        sample = dict(account=100, config=1, contract_id="MNQ", last_raw_at="now", helper_fresh=True)
        with patch.object(host, "local_headers", return_value={}), patch.object(host, "urlopen"), \
                patch.object(host.json, "load", return_value={"independent_studies": [sample]}):
            for state in ("processing", "scheduled_closure"):
                sample.update(state=state, helper_fresh=True)
                self.assertEqual(host.study_freshness({"1": {"account_id": "100"}}), [sample])
                sample["helper_fresh"] = False
                with self.assertRaises(host.StudyStarting):
                    host.study_freshness({"1": {"account_id": "100"}})
            sample.update(state="waiting_for_progress", helper_fresh=True)
            with self.assertRaises(host.StudyStarting):
                host.study_freshness({"1": {"account_id": "100"}})
            for fault in (dict(state="study_stalled"), dict(state="raw_feed_stale"), dict(account=42),
                          dict(last_raw_at=None), dict(contract_id=None)):
                with patch.dict(sample, fault), self.assertRaises(ValueError) as error:
                    host.study_freshness({"1": {"account_id": "100"}})
                self.assertNotIsInstance(error.exception, host.StudyStarting)

    def test_startup_requires_committed_progress_after_reconnect(self):
        sample = dict(account=100, config=1, contract_id="MNQ", last_raw_at="now",
                      state="processing", helper_fresh=True)
        configs = {"1": {"account_id": "100"}}
        start = host.datetime.fromisoformat("2025-01-07T16:00:00+00:00")
        with patch.object(host, "local_headers", return_value={}), patch.object(host, "urlopen"), \
                patch.object(host.json, "load", return_value={"independent_studies": [sample]}):
            for previous in ("2025-01-07T15:59:59+00:00", start.isoformat()):
                sample["last_processed_at"] = previous
                with self.assertRaises(host.StudyStarting):
                    host.study_freshness(configs, processed_after=start)
            for invalid in ("", "2025-01-07T16:00:01", "2999-01-07T16:00:01+00:00"):
                sample["last_processed_at"] = invalid
                with self.assertRaises(ValueError) as error:
                    host.study_freshness(configs, processed_after=start)
                self.assertNotIsInstance(error.exception, host.StudyStarting)
            sample["last_processed_at"] = "2025-01-07T16:00:01+00:00"
            self.assertEqual(host.study_freshness(configs, processed_after=start), [sample])
            sample.update(state="scheduled_closure", last_processed_at=None)
            self.assertEqual(host.study_freshness(configs, processed_after=start), [sample])

    def test_stopped_bots_still_require_independent_recording(self):
        self.bundle.mkdir(exist_ok=True)
        (self.bundle / "host.json").write_text(json.dumps({"runtime_root": str(self.root)}))
        (self.bundle / "broker-latest.json").write_text(json.dumps({"configs": {"1": {
            "account_id": "100", "enabled": "False"}}, "runs": {"1": {"status": "stopped"}}}))
        sample = {"pid": 123, "capture_id": "capture", "rejected_events": 0, "errors": 0, "durable_events": 100}
        (self.bundle / "recorder-before.json").write_text(json.dumps(sample))
        with patch.object(host, "independent_recording", return_value=sample) as independent, \
                patch.object(host, "recording") as application, patch.object(host, "study_freshness", return_value=[]) as study, patch.object(host.time, "sleep"):
            host.monitor_recording(self.bundle)
            self.assertEqual(independent.call_count, 3)
            application.assert_not_called()
            self.assertEqual(study.call_count, 2)
            self.assertIsNotNone(study.call_args_list[0].kwargs["processed_after"])
            self.assertEqual(study.call_args_list[1].kwargs, {})
        self.assertTrue(json.loads((self.bundle / "recording-verification.json").read_text())["verified"])
        receipt = self.bundle / "recording-verification.json"
        receipt.unlink()
        with patch.object(host, "independent_recording", return_value=sample), patch.object(host, "study_freshness", return_value=[]), \
                patch.object(host.time, "sleep") as sleep, patch.object(host.time, "monotonic", side_effect=[0, 1, 2, 3, 4, 6, 8]):
            with self.assertRaisesRegex(ValueError, "drift"):
                host.monitor_recording(self.bundle, Mock(side_effect=ValueError("drift")))
            self.assertFalse(receipt.exists())
            verified = Mock()
            host.monitor_recording(self.bundle, verified)
            verified.assert_called_once()
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [8, 10])
        self.assertEqual(json.loads(receipt.read_text())["integrity_seconds"], 2)

    def test_disarmed_study_must_commit_before_both_intervals_and_remain_fresh(self):
        baseline = dict(pid=123, capture_id="independent", rejected_events=0, errors=0, durable_events=10)
        (self.bundle / "host.json").write_text("{}")
        (self.bundle / "broker-latest.json").write_text(json.dumps({"configs": {"1": {
            "account_id": "100", "enabled": "False"}}, "runs": {}}))
        (self.bundle / "recorder-before.json").write_text(json.dumps(baseline))
        receipt = self.bundle / "recording-verification.json"
        with patch.object(host, "independent_recording", return_value=baseline) as raw, \
                patch.object(host, "recording") as app, patch.object(host.time, "sleep") as sleep, \
                patch.object(host, "study_freshness", side_effect=[host.StudyStarting] * 6 + [["ready"], ["fresh"]]) as study:
            host.monitor_recording(self.bundle)
            self.assertEqual(raw.call_count, 9)
            app.assert_not_called()
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [5] * 6 + [10, 10])
            self.assertEqual(len({c.kwargs["processed_after"] for c in study.call_args_list[:-1]}), 1)
            result = json.loads(receipt.read_text())
            self.assertEqual(result["samples"], [])
            self.assertEqual(len(result["independent_samples"]), 3)
            self.assertEqual(len(result["startup_samples"]), 6)
            self.assertEqual(result["study_freshness"], ["fresh"])
        receipt.unlink()
        with patch.object(host, "independent_recording", return_value=baseline), \
                patch.object(host.time, "sleep"), patch.object(host, "study_freshness", side_effect=[["ready"], host.StudyStarting]):
            with self.assertRaises(host.StudyStarting):
                host.monitor_recording(self.bundle)
        self.assertFalse(receipt.exists())
        with patch.object(host, "independent_recording", side_effect=[baseline, dict(baseline, errors=1)]), \
                patch.object(host.time, "sleep"), patch.object(host, "study_freshness", side_effect=host.StudyStarting):
            with self.assertRaisesRegex(ValueError, "errors/loss"):
                host.monitor_recording(self.bundle)
        self.assertFalse(receipt.exists())

    def test_ci_requires_all_jobs_and_exact_commit_and_latest_success(self):
        jobs = [{"name": name, "conclusion": "success"} for name in
                ("Database migrations", "Backend tests", "Frontend tests", "Frontend quality", "Windows compatibility", "verify")]
        listing = [{"databaseId": 5, "headSha": "a" * 40, "conclusion": "success"}]
        detail = {"headSha": "a" * 40, "conclusion": "success", "jobs": jobs, "url": "https://github.com/example/run"}
        with patch.object(release, "capture", side_effect=[json.dumps(listing), json.dumps(detail)]):
            self.assertEqual(release.check_ci("a" * 40, "owner/repo")["run_id"], 5)
        with patch.object(release, "capture", return_value=json.dumps([dict(listing[0], conclusion="failure"), *listing])):
            with self.assertRaises(RuntimeError):
                release.check_ci("a" * 40, "owner/repo")
        for changed in (dict(detail, headSha="b" * 40), dict(detail, jobs=jobs[:-1])):
            with patch.object(release, "capture", side_effect=[json.dumps(listing), json.dumps(changed)]):
                with self.assertRaises(RuntimeError):
                    release.check_ci("a" * 40, "owner/repo")

    def test_dashboard_gate_waits_for_frontend_and_rejects_failed_or_wrong_push(self):
        revision = "a"*40
        listing = [dict(databaseId=12, headSha=revision)]
        detail = dict(databaseId=12, headSha=revision, attempt=1, event="push", headBranch="main",
                      url="ci", conclusion="", jobs=[dict(name=name, conclusion="success")
                      for name in ("Frontend quality", "Frontend tests")] +
                      [dict(name="Windows tests (1)", status="in_progress", conclusion="")])
        def observed(run, dashboard=True):
            with patch.object(ship, "gh", side_effect=[listing, run]):
                return ship.ci_status(revision, "owner/repo", dashboard, lambda _: None)
        self.assertEqual(observed(detail), detail)
        for run in (dict(detail, databaseId=11), dict(detail, event="pull_request"),
                    dict(detail, headSha="b"*40), dict(detail, headBranch="dev")):
            with self.assertRaises(ValueError):
                observed(run)
        for run in (dict(detail, conclusion="failure"), dict(detail, conclusion="success", jobs=detail["jobs"][:1]),
                    dict(detail, jobs=[*detail["jobs"][:2], dict(name="Backend tests", conclusion="failure")]),
                    dict(detail, jobs=[dict(name="Frontend tests", conclusion="skipped")])):
            with self.assertRaises(RuntimeError):
                observed(run)
        with self.assertRaises(RuntimeError):
            observed(dict(detail, conclusion="success"), dashboard=False)

    def test_partial_rerun_or_unrelated_failure_blocks_publication(self):
        run = dict(databaseId=12, headSha="a"*40, attempt=2)
        jobs = [dict(name=name, head_sha=run["headSha"], run_id=12, conclusion="success") for name in
                ("Frontend suite (1/2)", "Frontend suite (2/2)", "Frontend tests", "Frontend quality")]
        with patch.object(ship, "gh", return_value=dict(jobs=jobs)) as fetch:
            ship.verify_dashboard_attempt("owner/repo", run)
            self.assertIn("/12/attempts/2/", fetch.call_args.args[-1])
        for stale in (jobs[1:], jobs+jobs, jobs+[dict(name="Backend", conclusion="failure")],
                      [dict(jobs[0], head_sha="b"*40), *jobs[1:]]):
            with patch.object(ship, "gh", return_value=dict(jobs=stale)), self.assertRaises(ValueError):
                ship.verify_dashboard_attempt("owner/repo", run)

    def test_dashboard_artifact_pins_attempt_commit_run_and_digest(self):
        revision = "a"*40
        run = dict(databaseId=12, attempt=2)
        path = self.root / "dashboard.zip"
        path.write_bytes(b"verified")
        item = dict(id=1, name=f"dashboard-{revision}-2", expired=False, digest="sha256:"+sha256(path),
                    workflow_run=dict(head_sha=revision, id=12))
        def load(items):
            with patch.object(ship, "gh", return_value=dict(artifacts=items)):
                return ship.ci_artifact(self.root, revision, "owner/repo", run)
        self.assertEqual(load([item]), (path, sha256(path)))
        for items in ([item, item], [dict(item, expired=True)], [dict(item, name=f"dashboard-{revision}-1")],
                      [dict(item, workflow_run=dict(head_sha=revision, id=11))], [dict(item, digest=None)]):
            with self.assertRaises(ValueError):
                load(items)
        path.write_bytes(b"tampered")
        with patch.object(ship.subprocess, "run"), self.assertRaisesRegex(ValueError, "digest mismatch"):
            load([item])

    def test_connecting_page_is_not_dashboard_uptime(self):
        import hashlib
        indexes = {hashlib.sha256(html).hexdigest() for html in (b"old", b"new")}
        for html in (b"old", b"new"):
            self.assertTrue(ship.probe_ok("dashboard", 200, html, indexes))
        self.assertFalse(ship.probe_ok("dashboard", 200, b"Connecting to peteamdpc", indexes))
        self.assertFalse(ship.probe_ok("dashboard", 503, b"new", indexes))
        self.assertFalse(ship.probe_ok("worker", 503, b"unavailable", indexes))
        self.assertTrue(ship.probe_ok("api", 200, b"ok", indexes))

    def test_availability_never_reports_unbounded_gaps_as_uptime(self):
        for samples in ([], [(0, False), (5, True)], [(1, True), (3, False)]):
            self.assertIsNone(ship.availability(samples)["unavailable_seconds"])
        self.assertEqual(ship.availability([(1, True), (3, False), (4, False), (7, True),
                                            (8, False), (9, True)])["unavailable_seconds"], 5)

    def test_windows_shards_cover_every_file_once_including_new_tests(self):
        path = Path(__file__).resolve().parents[1] / "backend/windows_shards.py"
        spec = importlib.util.spec_from_file_location("schedule", path)
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        paths = [*path.parent.glob("tests/test_*.py"), Path("tests/test_future.py")]
        weights = json.loads(path.with_name("windows-durations.json").read_bytes())
        plan = plugin.schedule(paths, weights)
        self.assertEqual(plugin.schedule(reversed(paths), weights), plan)
        self.assertEqual(set(plan.values()), {1, 2, 3})
        self.assertCountEqual([p for i in (1,2,3) for p in plan if plan[p] == i], paths)

    def test_benchmark_rejects_missing_skipped_or_duplicate_tests(self):
        from collections import Counter
        baseline = Counter({("suite", "a", "passed"): 1, ("suite", "b", "skipped"): 1})
        benchmark.compare(baseline, baseline.copy())
        for candidate in (Counter({("suite", "a", "passed"): 1}),
                          Counter({("suite", "a", "skipped"): 1, ("suite", "b", "skipped"): 1}),
                          Counter({("suite", "a", "passed"): 2, ("suite", "b", "skipped"): 1})):
            with self.assertRaises(ValueError):
                benchmark.compare(baseline, candidate)

    def test_package_real_git_snapshot_reuses_only_exact_validation_and_build(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "backend").mkdir()
        (repo / "backend/app.py").write_text("tested source")
        (repo / "frontend/dist/assets").mkdir(parents=True)
        (repo / "frontend/dist/index.html").write_text("built")
        (repo / "frontend/dist/assets/a.js").write_text("asset")
        (repo / ".gitignore").write_text("frontend/dist/\nfrontend/.env*\n")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "fixture"], check=True)
        original_capture = release.capture
        def local_capture(command, cwd=None):
            return original_capture(command, repo if cwd is None else cwd)
        with patch.object(release, "ROOT", repo), patch.object(release, "capture", side_effect=local_capture):
            receipt = self.root / "validation.json"
            validation = {"validated": True, "input_sha256": release.input_fingerprint(),
                          "git_commit": local_capture(["git", "rev-parse", "HEAD"]),
                          "steps": [{"name": n, "exit_code": 0} for n in
                                    ("backend", "frontend", "lint", "scripts", "root-audit", "frontend-audit", "production-build")],
                          "dist_sha256": {p.relative_to(repo).as_posix(): sha256(p) for p in (repo / "frontend/dist").rglob("*") if p.is_file()}}
            receipt.write_text(json.dumps(validation))
            output = self.root / "packaged"
            release.package(output, receipt, 4)
            self.assertEqual(verify_bundle(output)["git_commit"], validation["git_commit"])
            (repo / "frontend/dist/assets/a.js").write_text("changed artifact")
            with self.assertRaisesRegex(RuntimeError, "assets changed"):
                release.package(self.root / "changed-build", receipt, 4)
            (repo / "frontend/dist/assets/a.js").write_text("asset")
            (repo / "frontend/.env.production.local").write_text("VITE_API_BASE_URL=http://invalid")
            with self.assertRaisesRegex(RuntimeError, "exact source/build"):
                release.package(self.root / "changed-env", receipt, 4)
            (repo / "backend/app.py").write_text("uncommitted source")
            with self.assertRaisesRegex(RuntimeError, "dirty"):
                release.package(self.root / "dirty", receipt, 4)

    def test_resume_only_successful_tests_for_unchanged_inputs(self):
        calls = []
        def lane(name, *args):
            calls.append(name)
            if name == "frontend" and calls.count(name) == 1:
                raise RuntimeError("injected frontend failure")
            return {"name": name, "seconds": 1, "exit_code": 0}
        first = self.root / "first"
        with patch.object(release, "check_output"), patch.object(release, "run_logged", side_effect=lane), patch.object(release, "ROOT", self.root), \
             patch.object(release, "capture", return_value="a"*40), patch.object(release, "input_fingerprint", return_value="same"):
            with self.assertRaisesRegex(RuntimeError, "injected frontend"):
                release.validate(first, 4)
            release.validate(self.root / "retry", 4, first / "partial.json")
            self.assertEqual(calls.count("backend"), 1)
            self.assertEqual(calls.count("frontend"), 2)
            self.assertEqual(calls.count("production-build"), 2)
            with patch.object(release, "input_fingerprint", return_value="changed"):
                release.validate(self.root / "other", 4, first / "partial.json")
            self.assertEqual(calls.count("backend"), 2)

    def test_host_prepares_private_owned_environment_preserves_assets_and_rechecks_every_file(self):
        previous = self.root / "previous"
        candidate = self.root / "candidate"
        for folder in ("backend/.venv/Scripts", "frontend/dist/assets"):
            (previous / folder).mkdir(parents=True)
        (previous / "backend/.env").write_text("AUTH_REQUIRED=true\n")
        (previous / "frontend/.env.production.local").write_text("VITE_DEMO_MODE=false\n")
        (previous / "backend/requirements.txt").write_text("fixture==1\n")
        (previous / "backend/.venv/Scripts/python.exe").write_bytes(b"fixture interpreter")
        (previous / "backend/.venv/dependency.py").write_bytes(b"value = 42\n")
        old_cache = previous / "bc/backend/.venv/old.pyc"
        old_cache.parent.mkdir(parents=True)
        old_cache.write_bytes(b"previous")
        (previous / "frontend/dist/index.html").write_text("previous UI")
        (previous / "frontend/dist/assets/previous.js").write_text("previous asset")
        source = {"backend/requirements.txt": b"fixture==1\n", "backend/app/__init__.py": b"",
                  "backend/app/main.py": (b"import os, sys\nassert os.environ['PYTHON_DOTENV_DISABLED']=='1'\n"
                                          b"sys.path.insert(0, os.path.abspath('backend/.venv'))\nimport dependency\n"),
                  "backend/app/runtime_security.py": b"", "backend/app/projectx_access.py": b"",
                  "backend/app/services/probabilistic_observation.py": b"", "backend/uvicorn.py": b"",
                  "scripts/precompile-release.py": Path(__file__).with_name("precompile-release.py").read_bytes(),
                  "scripts/preserve-frontend-assets.py": Path(__file__).with_name("preserve-frontend-assets.py").read_bytes()}
        self.bundle_fixture(source)
        config = {"manifest_sha256": sha256(self.bundle / "manifest.json"), "git_commit": "a" * 40, "companion_files": {}}
        (self.bundle / "host.json").write_text(json.dumps(config))
        baseline = host.inventory(previous)
        commands = []
        run = subprocess.run
        def command(args, **kwargs):
            commands.append(args)
            if args[0] == "icacls.exe":
                self.assertFalse((candidate / "backend/.env").exists())
            if args[-1].endswith("precompile-release.py"):
                self.assertEqual(args[0], str(candidate / "backend/.venv/Scripts/python.exe"))
                self.assertEqual(kwargs["cwd"], candidate.resolve())
                self.assertEqual(args[4], f"pycache_prefix={candidate.resolve() / 'bc'}")
                return run([sys.executable, *args[1:]], **kwargs)
            return subprocess.CompletedProcess(args, 0)
        with patch.object(host.subprocess, "run", side_effect=command), patch.object(host.subprocess, "check_output", return_value=str(candidate / "backend/.venv") + "\n"):
            host.prepare(self.bundle, config, candidate, previous)
        self.assertEqual(host.inventory(previous), baseline)
        self.assertEqual((candidate / "backend/.env").read_bytes(), (previous / "backend/.env").read_bytes())
        self.assertEqual((candidate / "frontend/.env.production.local").read_bytes(), (previous / "frontend/.env.production.local").read_bytes())
        self.assertTrue((candidate / "frontend/dist/assets/previous.js").is_file())
        self.assertFalse((candidate / "backend/.venv").is_symlink())
        self.assertEqual(commands[0][0], "icacls.exe")
        self.assertEqual(commands[-2][-3:], ["-m", "pip", "check"])
        self.assertEqual(commands[-1][1:4], ["-I", "-B", "-X"])
        host.verify(self.bundle, candidate, previous)
        # Idempotent only after preparation completed and all hashes still match.
        host.prepare(self.bundle, config, candidate, previous)
        receipt = json.loads((self.bundle / "prepared.json").read_text())
        cache = next((candidate / "bc").rglob("dependency.*.pyc"))
        data = cache.read_bytes()
        self.assertEqual(data[:8], importlib.util.MAGIC_NUMBER + (3).to_bytes(4, "little"))
        self.assertEqual(data[8:16], importlib.util.source_hash(b"value = 42\n"))
        self.assertEqual(receipt["candidate_files"][cache.relative_to(candidate).as_posix()], sha256(cache))
        self.assertTrue(list((candidate / "bc").rglob("main.*.pyc")))
        # Preserve the CPython header and size. Only whole-file verification
        # detects modified executable bytes with a matching source hash.
        cache.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            host.verify(self.bundle, candidate, previous)
        cache.unlink()
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            host.verify(self.bundle, candidate, previous)
        cache.write_bytes(data)
        extra = cache.parent / "__pycache__/untracked.pyc"
        extra.parent.mkdir()
        extra.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            host.verify(self.bundle, candidate, previous)
        extra.unlink()
        old_cache.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            host.verify(self.bundle, candidate, previous)
        old_cache.write_bytes(b"previous")
        with patch.object(host, "is_link", side_effect=lambda path: path == cache.parent):
            with self.assertRaisesRegex(ValueError, "Linked release"):
                host.verify(self.bundle, candidate, previous)
        host.verify(self.bundle, candidate, previous)
        (candidate / "backend/.venv/Scripts/python.exe").write_bytes(b"tampered interpreter")
        with self.assertRaisesRegex(ValueError, "dependency files"):
            host.verify(self.bundle, candidate, previous)
        self.assertEqual(host.inventory(previous), baseline)

    def test_remote_stages_tested_bootstrap_and_never_activates_without_ci(self):
        source = {f"scripts/{name}": b"validated bootstrap " + name.encode() for name in
                  ("release-host.ps1", "release-host.py", "release_lib.py")}
        self.bundle_fixture(source)
        config = {"host": "user@host", "key": "C:/keys/deploy", "staging_root": "C:/staging",
                  "releases_root": "C:/releases", "previous_release": "C:/releases/previous",
                  "runtime_root": "C:/runtime", "release_id": "candidate", "repository": "owner/repo",
                  "credential_script": "C:/private/credential.ps1", "bot_config_ids": [1], "companion_files": {}}
        config_path = self.root / "host.json"
        config_path.write_text(json.dumps(config))
        commands = []
        def run(args, **kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0)
        with patch.object(release.subprocess, "run", side_effect=run), patch.object(release, "check_ci", side_effect=RuntimeError("CI pending")):
            with self.assertRaisesRegex(RuntimeError, "CI pending"):
                release.remote(self.bundle, config_path, True)
        bodies = [base64.b64decode(c[-1]).decode("utf-16le") for c in commands if c[0] == "ssh"]
        self.assertTrue(any("-Phase Prepare" in body for body in bodies))
        self.assertFalse(any("-Phase Activate" in body for body in bodies))
        self.assertEqual((self.bundle / "bootstrap/release-host.ps1").read_bytes(), source["scripts/release-host.ps1"])
        self.assertTrue(all("StrictHostKeyChecking=yes" in c for c in commands))
        commands.clear()
        ci = {"commit": "a" * 40, "run_id": 5, "url": "https://github.com/owner/repo/actions/runs/5", "verified_at": 1}
        with patch.object(release.subprocess, "run", side_effect=run), patch.object(release, "check_ci", return_value=ci):
            release.remote(self.bundle, config_path, True)
        last = base64.b64decode(commands[-1][-1]).decode("utf-16le")
        self.assertIn("-Phase Activate", last)
        self.assertIn(sha256(self.bundle / "bootstrap/ci.json"), last)
        commands.clear()
        with patch.object(release.subprocess, "run", side_effect=run), patch.object(release, "check_ci", return_value=ci):
            release.remote(self.bundle, config_path, True, prepared=True)
        self.assertEqual(len(commands), 2)  # CI receipt transfer, then guarded activation only.
        last = base64.b64decode(commands[-1][-1]).decode("utf-16le")
        self.assertIn("-BundleHash", last)
        self.assertNotIn("-Phase Prepare", last)


if __name__ == "__main__":
    unittest.main()
