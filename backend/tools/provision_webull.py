"""One-time Webull enrollment. Run on peteamdpc via the private SSH input pipe."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from cryptography.fernet import Fernet
from dotenv import load_dotenv

from app.services.webull_tape import PURPOSE, FeedFailure, owner_hash, request


def authenticate(config):
    settings = request(config, "/openapi/config")
    if settings["token_check_enabled"] is False:
        return
    if settings["token_check_enabled"] is not True:
        raise ValueError("Unknown verification setting")
    result = request(config, "/auth/tokens/create", {})
    deadline = time.monotonic()+300
    if result["status"] == "PENDING":
        print("verify", flush=True)
    while result["status"] == "PENDING" and time.monotonic() < deadline:
        time.sleep(5)
        result = request(config, "/auth/tokens/check", {"token": result["token"]})
    if result["status"] != "NORMAL" or not isinstance(result["token"], str) or not result["token"]:
        raise FeedFailure("verification_failed")
    config["access_token"] = result["token"]


def install():
    load_dotenv(".env", override=True)
    runtime = Path("C:/ProgramData/TopSignal/runtime")
    path = runtime/(PURPOSE+".fernet")
    if os.name != "nt" or not runtime.is_dir() or path.exists():
        raise FeedFailure("cannot_install")
    root = Path(os.environ["TOPSIGNAL_DATABENTO_CACHE_DIR"])
    cipher = Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"].encode("ascii"))
    supplied = json.loads(sys.stdin.buffer.readline(4096))
    cfg = dict(purpose=PURPOSE, owner=owner_hash(root))
    for key in ("app_key", "app_secret"):
        value = supplied[key].strip()
        if not (8 <= len(value) <= 512 and value.isascii() and value.isprintable() and " " not in value):
            raise FeedFailure("invalid_input")
        cfg[key] = value
    authenticate(cfg)
    # Apply the same restricted access as public-qqq.fernet before publication.
    temp = runtime/(uuid4().hex+".pending")
    with temp.open("xb") as f:
        f.write(cipher.encrypt(json.dumps(cfg).encode()))
    try:
        subprocess.run(["icacls.exe", str(temp), "/inheritance:r", "/grant:r",
                        "*S-1-5-18:F", "*S-1-5-32-544:F", "TopSignalSvc:R"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        temp.rename(path)  # Windows refuses to replace an existing credential
    finally:
        temp.unlink(missing_ok=True)
    print("installed", flush=True)


if __name__ == "__main__":
    try:
        install()
    except FeedFailure as exc:
        print(str(exc), flush=True)
        sys.exit(1)
    except Exception:
        print("setup_failed", flush=True)
        sys.exit(1)
