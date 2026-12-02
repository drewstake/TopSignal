"""Run the viewing-PC supervisor without allocating a console window."""

import os
import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    directory = Path(__file__).resolve().parent
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [
                powershell, "-NoProfile", "-NonInteractive", "-File",
                directory / "maintain-host-connection.ps1", *sys.argv[1:],
            ],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as error:
        (directory / "host-connection-launcher.error.log").write_text(str(error), encoding="utf-8")
        sys.exit(1)
    sys.exit(result.returncode)
