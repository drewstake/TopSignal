"""Offline test defaults independent of a developer's trading environment."""
import os
import pytest


@pytest.fixture
def practice_review(monkeypatch):
    """Only explicit synthetic owner/account pairs are eligible in routing tests."""
    from datetime import datetime, timedelta, timezone
    import json
    import socket
    from app.services import practice_accounts

    def approve(owner="00000000-0000-0000-0000-000000000001", account_id=9001,
                provider_name="Practice 9001", **changes):
        now = datetime.now(timezone.utc)
        row = dict(owner=owner, account_id=account_id, provider_name=provider_name,
                   host=socket.gethostname(), personal_device=True, account_type="practice", copy_role="none",
                   reviewed_at=(now-timedelta(minutes=5)).isoformat(), expires_at=(now+timedelta(hours=1)).isoformat())
        monkeypatch.setenv(practice_accounts.SETTING, json.dumps([{**row, **changes}]))
        return row

    approve()
    return approve


@pytest.fixture
def dispatch_approval(practice_review):
    from app.services import practice_accounts
    row = practice_review()
    return practice_accounts.verify(row["owner"], 9001, [
        dict(id=9001, name=row["provider_name"], status="ACTIVE", can_trade=True, simulated=True)
    ], practice_accounts.monotonic())


if os.name == "nt":
    @pytest.fixture
    def tmp_path(tmp_path_factory):
        # Owner/artifact hashes already consume 128 characters. Pytest's full
        # test-name directory can push these fixtures beyond Windows MAX_PATH.
        # Numbered directories remain unique and use pytest's normal retention.
        return tmp_path_factory.mktemp("t")


@pytest.fixture(autouse=True)
def isolated_action_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_TOPBOT_AUDIT_DIR", str(tmp_path / "action-audit"))


@pytest.fixture(autouse=True)
def closed_archive_writers():
    # The archive keeps writer connections open between transactions; release
    # them so temporary directories can be removed (required on Windows).
    yield
    import sys
    module = sys.modules.get("app.services.market_archive")
    if module is not None:
        module.close_writers()

# Set before application imports (.env never overrides existing variables).
for name in ("TOPSIGNAL_LIVE_EXECUTION_ENABLED", "TOPSIGNAL_BOT_WORKER_ENABLED",
             "TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION"):
    os.environ[name] = "false"
# Existing strategy characterization tests deliberately exercise the opt-in
# legacy implementation. Retirement-gate tests explicitly turn this off.
os.environ["TOPSIGNAL_ENABLE_LEGACY_STRATEGIES"] = "true"
os.environ.pop("TOPSIGNAL_PRACTICE_APPROVALS", None)
