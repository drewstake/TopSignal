"""Private, interactive QQQ feed setup on the Windows viewing PC."""
import json
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
from threading import Thread
import tkinter as tk
from tkinter import ttk

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = {
    "verify": "Approve the OpenAPI request in Webull on your phone within five minutes.",
    "installed": "Saved on peteamdpc. You can close this window. Verify the live data separately.",
    "invalid_input": "Enter the production App Key and App Secret.",
    "cannot_install": "No changes made. Check the host for an existing credential.",
    "verification_failed": "Verification did not complete. Check Webull before retrying.",
    "http_401": "Webull rejected the credentials. Check both production values.",
    "http_403": "Webull denied access. Check API permissions.",
    "http_417": "Webull declined verification. Check the developer console before retrying.",
    "failed": "Setup failed. Check the host and Webull API status before retrying.",
}


def send(values, updates):
    try:
        profile = json.loads((ROOT/"tmp/release-host.json").read_text(encoding="utf-8-sig"))
        ssh = ["ssh.exe", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", "-i", profile["key"], profile["host"]]
        query = """powershell.exe -NoProfile -NonInteractive -Command "(Get-ScheduledTask -TaskName 'TopSignal Personal Device').Actions.WorkingDirectory" """
        folder = subprocess.check_output([*ssh, query], text=True, timeout=20,
                                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW).strip()
        if not re.fullmatch(r"C:\\ProgramData\\TopSignal\\releases\\ship-[A-Za-z0-9-]+", folder, re.I):
            raise ValueError("Unexpected release")
        command = (rf"cd /d {folder}\backend && .venv\Scripts\python.exe -B -m tools.provision_webull")
        with subprocess.Popen([*ssh, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            proc.stdin.write(json.dumps(values).encode()+b"\n")
            proc.stdin.close()
            for line in proc.stdout:
                label = line.decode().strip()
                if label in MESSAGES:
                    updates.put(label)
                    if label != "verify":
                        return
    except Exception:
        pass
    updates.put("failed")


def main():
    window = tk.Tk()
    window.title("TopSignal   |   Connect Webull")
    box = ttk.Frame(window, padding=24)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="Nasdaq Basic   /   QQQ", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(box, text="Use your production OpenAPI credentials for market data.\n"
              "Sent over SSH to peteamdpc for encrypted storage.\n"
              "No trading password, orders, or purchases.", padding=(0, 10)).pack(anchor="w")
    entries = {}
    for key, label in (("app_key", "App Key"), ("app_secret", "App Secret")):
        ttk.Label(box, text=label).pack(anchor="w")
        entries[key] = ttk.Entry(box, show="*", width=52, exportselection=False)
        entries[key].pack(fill="x", pady=(4, 12))
    entries["app_key"].focus_set()
    status = tk.StringVar()
    updates = Queue()

    def poll():
        try:
            label = updates.get_nowait()
        except Empty:
            window.after(200, poll)
            return
        status.set(MESSAGES[label])
        if label == "verify":
            window.after(200, poll)
        elif label == "installed":
            button.configure(text="Close", state="normal", command=window.destroy)
        else:
            button.configure(state="normal")

    def connect():
        values = {key: entry.get().strip() for key, entry in entries.items()}
        if not all(8 <= len(v) <= 512 for v in values.values()):
            status.set(MESSAGES["invalid_input"])
            return
        button.configure(state="disabled")
        for entry in entries.values():
            entry.delete(0, tk.END)
        status.set("Checking credentials with Webull…")
        Thread(target=send, args=(values, updates), daemon=True).start()
        window.after(200, poll)

    button = ttk.Button(box, text="Connect to peteamdpc", command=connect)
    button.pack(anchor="w")
    ttk.Label(box, textvariable=status, wraplength=350, padding=(0, 10)).pack(anchor="w")
    window.mainloop()


if __name__ == "__main__":
    main()
