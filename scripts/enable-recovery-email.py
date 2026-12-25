"""Interactive, one-time Gmail setup from the authorized viewing PC."""
from getpass import getpass, GetPassWarning
import json
import subprocess
import sys
import warnings

from ship import Host, ROOT


def main():
    if not sys.stdin.isatty():
        sys.exit("Open a private terminal to enter the app password.")
    host = Host(json.loads((ROOT / "tmp/release-host.json").read_text(encoding="utf-8-sig")))
    address = host.ps(r"""
$p='C:\ProgramData\TopSignal\tools\recovery-watch'
$task=Get-ScheduledTask -TaskName 'TopSignal Recovery Watch'
if ($task.State -ne 'Running' -or $task.Actions[0].WorkingDirectory -ine $p) {throw 'Check monitor installation'}
(Get-Content -Raw -LiteralPath "$p\host.json" | ConvertFrom-Json).email
""")
    print(f"Send a test and enable future TopSignal alerts from and to {address} on peteamdpc.")
    print("Press Ctrl+C to cancel. Enter only a Google app password for that account.")
    warnings.simplefilter("error", GetPassWarning)
    secret = "".join(getpass("App password (hidden): ").split())
    if not secret.isascii() or not secret.isalnum() or len(secret) != 16:
        sys.exit("Expected a 16-character app password.")
    result = subprocess.run(["ssh", *host.options, host.config["host"],
        "C:/ProgramData/TopSignal/tools/storage-remediation-v2/backend/.venv/Scripts/python.exe", "-I", "-B",
        "C:/ProgramData/TopSignal/tools/recovery-watch/backend/tools/recovery_host.py", "provision"],
        input=(secret+"\n").encode("ascii"), timeout=45, capture_output=True)
    if result.returncode:
        sys.exit("Setup failed. Check the Gmail app password and the monitor on peteamdpc.")
    print("Test email accepted. The monitor will pick up the protected credential on its next check.")


if __name__ == "__main__":
    main()
