"""Ship reviewed changes to peteamdpc. Run via npm run release -- ship --help."""
from __future__ import annotations

import argparse
import base64
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib

from dashboard_release import commit, inspect_artifact, verify_page, write_atomic
from release import ROOT, NPM, ps_quote, remote
from release_lib import companion_digest, sha256, verify_bundle


def output(args, **kwargs):
    return subprocess.check_output(args, cwd=kwargs.pop("cwd", ROOT), **kwargs)


def git(*args, cwd=ROOT):
    return output(["git", *args], cwd=cwd, text=True).strip()


def gh(*args):
    return json.loads(output(["gh", *args]))


def now():
    return datetime.now(timezone.utc).isoformat()


class Timing:
    def __init__(self, folder):
        folder.mkdir(exist_ok=True, parents=True)
        self.path = folder / "timing.json"
        self.data = json.loads(self.path.read_bytes()) if self.path.exists() else {"started": now(), "steps": []}
        self.start = time.monotonic()
        self.offset = len(self.data["steps"])
        self.data["version"] = 2
        self.history = []
        # Old receipts used a different pipeline. Only estimate comparable
        # stages with at least three recent, uninterrupted observations.
        for path in sorted(folder.parent.glob("*/timing.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
            try:
                row = json.loads(path.read_bytes())
                if row.get("version") == 2 and row.get("verified") and row.get("attempts") == 1:
                    self.history.append(row)
            except (OSError, ValueError):
                continue
        self.data["attempts"] = self.data.get("attempts", 0) + 1

    def report(self, message):
        print(f"[+{time.monotonic()-self.start:.1f}s] {message}", flush=True)

    def estimate(self, stage):
        if stage == "wait for safe full switch":
            return ""
        values = [(datetime.fromisoformat(r["verified"]) - datetime.fromisoformat(s["start"])).total_seconds()
                  for r in self.history if r.get("route", {}).get("lane") == self.data.get("route", {}).get("lane")
                  for s in r["steps"] if s["step"] == stage and "error" not in s][:10]
        if len(values) >= 3 and min(values) > 0 and max(values) <= min(values) * 1.5:
            return f" (about {statistics.median(values):.0f}s left based on {len(values)} releases)"
        return ""

    def verified(self):
        end = datetime.now(timezone.utc)
        self.data["verified"] = end.isoformat()
        for key, label in (("push_started", "push_to_verified_seconds"), ("ship_started", "ship_to_verified_seconds"),
                           ("deploy_requested", "deploy_to_verified_seconds")):
            if key in self.data:
                self.data[label] = round((end - datetime.fromisoformat(self.data[key])).total_seconds(), 3)
        elapsed = {step["step"]: step["seconds"] for step in self.data["steps"][self.offset:] if "seconds" in step}
        self.data["last_invocation"] = {
            "preparation_seconds": round(sum(elapsed.get(k, 0) for k in (
                "validate and package full release", "stage full release", "stage exact CI dashboard")), 3),
            "ci_wait_seconds": elapsed.get("wait for exact-commit CI", 0),
            "activation_seconds": elapsed.get("guarded full activation", elapsed.get("activate dashboard", 0)),
            "verification_seconds": sum(v for k, v in elapsed.items() if k.endswith("through viewing connection")),
        }
        write_atomic(self.path, self.data)
        self.report("Verification passed. " + json.dumps(self.data["last_invocation"]))
        if "push_to_verified_seconds" in self.data:
            self.report(f"Push to verified in {self.data['push_to_verified_seconds']:.1f}s")

    @contextlib.contextmanager
    def step(self, name):
        self.report(name + self.estimate(name))
        start = time.monotonic()
        row = {"step": name, "start": now()}
        self.data["steps"].append(row)
        write_atomic(self.path, self.data)
        try:
            yield
        except BaseException as error:
            row["error"] = str(error)
            print(f"Failed at {name}. Receipt: {self.path}", file=sys.stderr)
            raise
        finally:
            row.update(end=now(), seconds=round(time.monotonic() - start, 3))
            write_atomic(self.path, self.data)
            if "error" not in row:
                self.report(f"Completed {name} in {row['seconds']}s")


def availability(samples):
    """Sum observed failed-to-next-success intervals. Never infer unobserved uptime."""
    gaps, failed = [], None
    for at, ok in samples:
        if not ok and failed is None:
            failed = at
        if ok and failed is not None:
            gaps.append([failed, at])
            failed = None
    bounded = bool(samples and samples[0][1] and failed is None)
    return dict(samples=len(samples), unavailable_seconds=round(sum(b-a for a, b in gaps), 3) if bounded else None,
                intervals=gaps, bounded=bounded, max_interval_seconds=round(max(
                    (b[0]-a[0] for a, b in zip(samples, samples[1:])), default=0), 3))


def probe_ok(name, status, body, index_digests):
    # The viewing proxy can return a temporary "Connecting" page with HTTP 200.
    return status == 200 and bool(body) and (
        name != "dashboard" or hashlib.sha256(body).hexdigest() in index_digests)


@contextlib.contextmanager
def observe_switch(timing, index_digests):
    # Measure the user's actual loopback path. These observations never
    # substitute for the host's readiness, broker or recording gates.
    start = time.monotonic()
    stop = threading.Event()
    def watch(name, port, path):
        samples = []
        while not stop.is_set():
            at = round(time.monotonic()-start, 3)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1.5)
            try:
                connection.request("GET", path)
                response = connection.getresponse()
                ok = probe_ok(name, response.status, response.read(), index_digests)
            except (http.client.HTTPException, OSError):
                ok = False
            finally:
                connection.close()
            if not samples or samples[-1][1] != ok:
                timing.report(f"Viewing probe {name} {'available' if ok else 'unavailable'}")
            samples.append((at, ok))
            stop.wait(1)
        return availability(samples)

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {name: pool.submit(watch, name, port, path) for name, port, path in (
            ("api", 8000, "/health"), ("worker", 8000, "/health/worker?require_enabled=true"), ("dashboard", 4173, "/bot"))}
        try:
            yield
        finally:
            stop.set()
            timing.data["viewing_availability"] = {name: job.result() for name, job in jobs.items()}


# Executed with the running release's interpreter. Only non-secret fields of
# protected receipts leave peteamdpc. Verify the task, source and served HTML.
DISCOVER = """
import hashlib,json,sys,re,urllib.request
from pathlib import Path
r,s,recorder=map(Path,sys.argv[1:])
s=s/r.name
m=json.loads((s/'manifest.json').read_bytes())
c=json.loads((s/'host.json').read_bytes())
assert hashlib.sha256((s/'manifest.json').read_bytes()).hexdigest()==c['manifest_sha256']
assert m['git_commit']==c['git_commit']
sys.path.insert(0,str(r/'scripts'))
from release_lib import verify_files
verify_files(r,m['source_sha256'])
f=r/'frontend'
p=f/'dashboard.json'
state=json.loads(p.read_bytes()) if p.exists() else {'active':None,'previous':None}
active=state['active']
assert active is None or re.fullmatch('[0-9a-f]{40}',active)
files=json.loads((f/'dashboard-receipts'/(active+'.json')).read_bytes()) if active else {n[14:]:h for n,h in m['dist_sha256'].items()}
verify_files(f/'dist/dashboard-builds'/active if active else f/'dist',files)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:4173/bot',timeout=5) as resp:
 assert hashlib.sha256(resp.read()).hexdigest()==files['index.html']
companions={}
source='backend/tools/record_market_depth.py'
old=Path(c['companion_files'][source]).resolve().parents[2]
current=recorder.resolve().parents[2]
if current != old or (current/'recorder.json').is_file():
 assert current.parent == old.parent and current.name.startswith('depth-recorder-')
 assert recorder.resolve() == current/source
 settings=json.loads((current/'recorder.json').read_text(encoding='utf-8-sig'))
 assert Path(settings['backend_root']).resolve() == current/'backend'
 assert Path(settings['runtime_root']).resolve() == Path(c['runtime_root']).resolve()/'depth-recorder'
 for name, target in list(c['companion_files'].items()):
  path=Path(target).resolve()
  if path.is_relative_to(old):
   assert path == old/name
   c['companion_files'][name]=(current/name).as_posix()
 if settings.get('shared_market_session') is True:
  for name in ('backend/app/services/projectx_market_session.py','backend/app/services/depth_capture.py'):
   c['companion_files'][name]=(current/name).as_posix()
for n,t in c['companion_files'].items():
 b=Path(t).read_bytes()
 companions[n]=hashlib.sha256(b.replace(b'\\r\\n',b'\\n') if n.endswith('.py') else b).hexdigest()
keys=['runtime_root','credential_script','bot_config_ids','companion_files','staging_root','releases_root']
log=s/'activation.log'
steps=[]
if log.is_file():
 raw=log.read_bytes()
 text=raw.decode('utf-16' if raw.startswith(bytes([255,254])) else 'utf-8-sig',errors='replace')
 steps=[dict(name=n,seconds=float(sec.replace(',','.'))) for n,sec in re.findall(r'Step ([a-z-]+): ([0-9]+[.,][0-9]+)s',text)]
print(json.dumps(dict(release=str(r),backend=m['git_commit'],publisher=(r/'scripts/dashboard_release.py').is_file(),
 host_steps=steps,preparation=json.loads((s/'preparation-seconds.json').read_bytes()) if (s/'preparation-seconds.json').exists() else {},
 complete=(s/'task-after.xml').exists() and (s/'recording-verification.json').exists(),
 dashboard_verified=not active or (f/'dashboard-receipts'/(active+'.verified.json')).is_file(),
 config={k:c[k] for k in keys}, companions=companions,files=files,**state)))
"""


class Host:
    def __init__(self, config):
        self.config = config
        self.staging = config["staging_root"].rstrip("/")
        if not re.fullmatch(r"[A-Za-z]:/[\w./-]+", self.staging) or ".." in self.staging.split("/"):
            raise ValueError("Invalid staging root")
        if not re.fullmatch(r"[\w.-]+@[\w.-]+", config["host"]):
            raise ValueError("Invalid SSH target")
        self.options = ["-i", config["key"], "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                        "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        self.identity = """
$t=Get-ScheduledTask -TaskName 'TopSignal Personal Device'
$r=$t.Actions[0].WorkingDirectory
if ($t.State -ne 'Running' -or $t.Settings.Priority -ne 4 -or $t.Actions.Count -ne 1 -or !$t.Actions[0].Arguments.Contains((Join-Path $r 'scripts\\run-production.ps1'))) {throw 'Unexpected running task'}
$py=Join-Path $r 'backend\\.venv\\Scripts\\python.exe'
"""

    def ps(self, code):
        script = "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';" + code
        encoded = base64.b64encode(script.encode("utf-16le")).decode()
        return output(["ssh", *self.options, self.config["host"], "powershell.exe", "-NoProfile", "-NonInteractive",
                       "-EncodedCommand", encoded], text=True).strip()

    def upload(self, path, directory):
        subprocess.run(["scp", *self.options, str(path), self.config["host"] + ":" + directory + "/"], check=True)

    def state(self):
        code = base64.b64encode(zlib.compress(DISCOVER.encode())).decode()
        return json.loads(self.ps(self.identity + f"""
$raw=Get-ScheduledTask -TaskName 'TopSignal Depth Recorder'
$runner=Join-Path $raw.Actions[0].WorkingDirectory 'record_market_depth.py'
$configFile=Join-Path (Split-Path (Split-Path $raw.Actions[0].WorkingDirectory)) 'recorder.json'
$expected='-B "'+$runner+'" --config "'+$configFile+'"'
if ($raw.Actions.Count -ne 1 -or $raw.Actions[0].Arguments -ine $expected -or $raw.Principal.UserId -ine $t.Principal.UserId -or $raw.Settings.Priority -ne 4) {{throw 'Unexpected independent recorder task'}}
& $py -B -c "import base64,zlib;exec(zlib.decompress(base64.b64decode('{code}')))" $r {ps_quote(self.staging)} $runner
if ($LASTEXITCODE) {{exit $LASTEXITCODE}}
"""))

    def window(self, release, directory, approved_commit):
        extra = " --research-gap-commit " + ps_quote(commit(approved_commit)) if approved_commit else ""
        result = self.ps(self.identity + f"""
if ($r -ine {ps_quote(release)}) {{throw 'Running release changed'}}
& $py -B {ps_quote(directory + '/release-host.py')} window --stage {ps_quote(directory)}{extra}
if ($LASTEXITCODE) {{exit $LASTEXITCODE}}
""")
        return json.loads(result.splitlines()[-1])

    def resume_practice(self, release, directory, bundle):
        result = self.ps(self.identity + f"""
if ($r -ine {ps_quote(release)}) {{throw 'Serving release changed after verification'}}
& {ps_quote(directory + '/release-host.ps1')} -Phase ResumePractice -Stage {ps_quote(directory)} -CIReceiptHash {ps_quote(sha256(bundle / 'bootstrap/ci.json'))} -BundleHash {ps_quote(sha256(bundle / 'manifest.json'))}
if (-not $?) {{exit 1}}
""")
        return json.loads(result.splitlines()[-1])

    def dashboard(self, action, state, folder, target, digest):
        directory = self.staging + "/" + folder
        args = " ".join(map(ps_quote, [action, state["release"], self.staging + "/" + Path(state["release"]).name,
                                       directory, state["active"] or "base", target or "base", digest]))
        return json.loads(self.ps(f"""
$guard=[IO.File]::Open({ps_quote(self.staging + '/publish.lock')},'OpenOrCreate','ReadWrite','None')
try {{
{self.identity}
if ($r -ine {ps_quote(state["release"])}) {{ throw 'Full release changed since classification' }}
& $py -B (Join-Path $r 'scripts/dashboard_release.py') {args}
if ($LASTEXITCODE) {{exit $LASTEXITCODE}}
}} finally {{$guard.Dispose()}}
"""))


def ci_status(revision, repo, dashboard, report=print, stop=None):
    required = {"Frontend tests", "Frontend quality"} if dashboard else {
        "Frontend tests", "Frontend quality", "Backend tests", "Database migrations", "Windows compatibility", "verify"}
    deadline = time.monotonic() + 1800
    stop = stop or threading.Event()
    previous = None
    while time.monotonic() < deadline:
        if stop.is_set():
            raise RuntimeError("Release stopped while CI was running")
        runs = gh("run", "list", "--repo", repo, "--workflow", "ci.yml", "--branch", "main", "--event", "push",
                  "--commit", revision, "--limit", "1", "--json", "databaseId,headSha")
        if runs and runs[0]["headSha"] == revision:
            run = gh("run", "view", str(runs[0]["databaseId"]), "--repo", repo, "--json",
                     "attempt,databaseId,createdAt,conclusion,headSha,jobs,url,event,headBranch")
            if (run["headSha"] != revision or run["databaseId"] != runs[0]["databaseId"] or
                    run["event"] != "push" or run["headBranch"] != "main"):
                raise ValueError("CI returned another commit or event")
            if run["conclusion"] not in ("", "success", None) or any(j["conclusion"] in {
                    "failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"} or
                    j["name"] in required and j["conclusion"] not in ("", None, "success") for j in run["jobs"]):
                report("CI blocked the release " + run["url"])
                raise RuntimeError("CI failed: " + run["url"])
            passed = {j["name"] for j in run["jobs"] if j["conclusion"] == "success"}
            running = sorted(j["name"] for j in run["jobs"] if j.get("status") == "in_progress")
            status = (run["attempt"], sorted(passed), running)
            if status != previous:
                report(f"CI attempt {run['attempt']} | {len(required & passed)}/{len(required)} gates passed | "
                       f"{', '.join(running) or run['conclusion'] or 'queued'} | {run['url']}")
                previous = status
            if required <= passed and (dashboard or run["conclusion"] == "success"):
                return run
            if run["conclusion"] == "success":
                raise RuntimeError("Required CI jobs missing: " + run["url"])
        stop.wait(2 if dashboard or not runs else 5)
    raise RuntimeError("Timed out waiting for exact-commit CI")


def ci_artifact(folder, revision, repo, run):
    name = f"dashboard-{revision}-{run['attempt']}"
    api = f"repos/{repo}/actions"
    artifacts = gh("api", f"{api}/runs/{run['databaseId']}/artifacts?name={name}")["artifacts"]
    matches = [a for a in artifacts if a["name"] == name and not a["expired"] and
               a["workflow_run"]["head_sha"] == revision and a["workflow_run"]["id"] == run["databaseId"]]
    if len(matches) != 1 or not re.fullmatch("sha256:[a-f0-9]{64}", matches[0].get("digest") or ""):
        raise ValueError("Missing or ambiguous exact-run CI artifact")
    item = matches[0]
    digest = item["digest"][7:]
    path = folder / "dashboard.zip"
    if not path.exists() or sha256(path) != digest:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
            subprocess.run(["gh", "api", f"{api}/artifacts/{item['id']}/zip"], stdout=temp, check=True)
        if sha256(Path(temp.name)) != digest:
            raise ValueError("Downloaded CI artifact digest mismatch")
        os.replace(temp.name, path)
    return path, digest


def verify_dashboard_attempt(repo, run):
    # A partial rerun can mix successes from older attempts in 'gh run view'.
    # Require both frontend suites, their aggregate gate and the artifact job
    # in this attempt, even when unrelated backend jobs are still running.
    path = f"repos/{repo}/actions/runs/{run['databaseId']}/attempts/{run['attempt']}/jobs?per_page=100"
    jobs = gh("api", path)["jobs"]
    for name in ("Frontend suite (1/2)", "Frontend suite (2/2)", "Frontend tests", "Frontend quality"):
        matches = [j for j in jobs if j["name"] == name]
        if (len(matches) != 1 or matches[0]["conclusion"] != "success"
                or matches[0]["head_sha"] != run["headSha"] or matches[0]["run_id"] != run["databaseId"]):
            raise ValueError(f"Missing successful {name} for this exact CI attempt")
    if any(j.get("conclusion") not in (None, "success") for j in jobs):
        raise ValueError("CI attempt has an unsuccessful job")


def clean_package(folder, revision, timing=None):
    bundle = folder / "bundle"
    if bundle.exists():
        if verify_bundle(bundle)["git_commit"] != revision:
            raise ValueError("Cached full bundle belongs to another commit")
        return bundle
    checkout = Path.home() / ".codex" / "worktrees" / ("ship-" + revision[:16]) / "TopSignal"
    with timing.step("isolated checkout") if timing else contextlib.nullcontext():
        if not checkout.exists():
            git("worktree", "add", "--detach", str(checkout), revision)
    if git("rev-parse", "HEAD", cwd=checkout) != revision or git("status", "--porcelain", cwd=checkout):
        raise ValueError("Private release checkout changed")
    env = dict(os.environ, TOPSIGNAL_TEST_PYTHON=sys.executable, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    if any(n.startswith("VITE_") for n in env) or any(p.name != ".env.example" for p in (checkout / "frontend").glob(".env*")):
        raise ValueError("Unexpected private Vite inputs in isolated release build")
    dependency_marker = folder / "installed"
    if not dependency_marker.exists() or not (checkout / "frontend/node_modules/typescript").exists():
        def install(location):
            subprocess.run([NPM, "ci", "--prefer-offline", "--no-audit", "--fund=false"], cwd=location, env=env, check=True)
        with timing.step("install locked dependencies") if timing else contextlib.nullcontext():
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(install, (checkout, checkout / "frontend")))
        dependency_marker.touch()
    # Keep failed attempts and their logs. A completed validation for these
    # exact inputs can be reused even if packaging was interrupted.
    attempts = sorted(folder.glob("package-*-validation/validation.json"), key=lambda p: p.stat().st_mtime)
    attempt = folder / f"package-{time.time_ns()}"
    cmd = [sys.executable, "-B", str(checkout / "scripts/release.py"), "package", "--output", str(attempt)]
    if attempts:
        cached = subprocess.run([*cmd, "--receipt", str(attempts[-1])], cwd=checkout, env=env)
        if cached.returncode:
            attempt = folder / f"package-{time.time_ns()}"
            cmd[-1] = str(attempt)
            subprocess.run(cmd, cwd=checkout, env=env, check=True)
    else:
        partials = sorted(folder.glob("package-*-validation/partial.json"), key=lambda p: p.stat().st_mtime)
        if partials and partials[-1].stat().st_mtime >= dependency_marker.stat().st_mtime:
            cmd += ["--resume-tests", str(partials[-1])]
        subprocess.run(cmd, cwd=checkout, env=env, check=True)
    attempt.rename(bundle)
    return bundle


def check_companions(revision, state):
    for name, expected in state["companions"].items():
        if companion_digest(name, output(["git", "show", revision + ":" + name])) != expected:
            raise ValueError(f"Independent helper differs on peteamdpc: {name}. Its reviewed rollout is required.")


def install_view(bundle):
    # Run only the tested viewer and installer from the approved full bundle.
    manifest = verify_bundle(bundle)
    with tempfile.TemporaryDirectory(prefix="ts-view-") as directory, zipfile.ZipFile(bundle / "source.zip") as source:
        root = Path(directory)
        for name in ("scripts/install-dashboard-view.ps1", "backend/tools/serve_imbalance_dashboard.py"):
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(source.read(name))
            if sha256(path) != manifest["source_sha256"][name]:
                raise ValueError("Viewing handoff source differs from the full candidate")
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                        str(root / "scripts/install-dashboard-view.ps1")], check=True)


def select_commit(args, upstream):
    if args.commit:
        return commit(git("rev-parse", "--verify", args.commit + "^{commit}"))
    if git("rev-parse", "HEAD") != upstream or git("branch", "--show-current") != "main":
        raise ValueError("Commit selection requires local main at origin/main")
    if not args.message:
        raise ValueError("Provide --message for the reviewed change")
    if args.paths:
        git("--literal-pathspecs", "commit", "--only", "-m", args.message, "--", *args.paths)
    else:
        if git("write-tree") != args.staged:
            raise ValueError("Staged snapshot differs from the reviewed tree")
        git("diff", "--cached", "--check")
        git("commit", "-m", args.message)
        if git("rev-parse", "HEAD^{tree}") != args.staged:
            raise ValueError("The commit differs from the reviewed tree; push refused")
    return commit(git("rev-parse", "HEAD"))


class ResearchWait:
    """A fresh request per ship invocation. Resuming never consumes an old approval."""

    def __init__(self, folder, revision, release_id):
        self.path = folder / "research-wait.json"
        self.request = dict(commit=revision, release_id=release_id, attempt=uuid.uuid4().hex)
        self.response = folder / ("approve-" + self.request["attempt"] + ".json")
        self.approved_commit = None
        self.close()

    def close(self):
        self.path.unlink(missing_ok=True)
        self.response.unlink(missing_ok=True)

    def report(self, sample):
        if sample["ready"]:
            print("Broker and research window checks passed.", flush=True)
        else:
            print(sample["reason"], flush=True)
        if sample.get("research") and self.approved_commit is None:
            write_atomic(self.path, self.request)
            print("After explicit approval to cut these windows short, run: npm run release -- ship "
                  "--approve-research-gaps " + self.request["commit"], flush=True)
        else:
            self.path.unlink(missing_ok=True)

    def consume(self):
        if not self.response.exists():
            return False
        if json.loads(self.response.read_bytes()) != self.request:
            raise ValueError("Research approval does not match this ship invocation")
        self.approved_commit = self.request["commit"]
        self.close()
        return True


def approve_research_gaps(folder, revision):
    path = folder / "research-wait.json"
    if not path.is_file():
        raise ValueError("No research-window decision pending for this commit")
    request = json.loads(path.read_bytes())
    if request["commit"] != revision or not re.fullmatch("[0-9a-f]{32}", request["attempt"]):
        raise ValueError("Invalid research-window request")
    write_atomic(folder / ("approve-" + request["attempt"] + ".json"), request)
    print("Approval submitted for the waiting release " + request["release_id"])


def main(argv):
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--staged", metavar="TREE", help="exact reviewed git write-tree including partial-file edits")
    group.add_argument("--paths", nargs="+", help="complete reviewed tracked files, ignoring other staged changes")
    group.add_argument("--commit", help="resume the reviewed commit")
    group.add_argument("--rollback", metavar="COMMIT", help="roll back only this currently displayed dashboard")
    group.add_argument("--approve-research-gaps", metavar="SHA", help="approve early closure for the waiting full release")
    messages = p.add_mutually_exclusive_group()
    messages.add_argument("--message")
    messages.add_argument("--message-file", type=Path, help="UTF-8 commit subject and Markdown body")
    p.add_argument("--host-config", type=Path, default=ROOT / "tmp/release-host.json")
    p.add_argument("--prepare-only", action="store_true")
    p.add_argument("--install-publisher", action="store_true", help="first full switch after explicit approval")
    p.add_argument("--recover-market-session", action="store_true",
                   help="coordinate an upgraded recorder's confirmed ProjectX 429 with the full switch")
    args = p.parse_args(argv)
    if args.message_file:
        args.message = args.message_file.read_text(encoding="utf-8-sig")
    if args.recover_market_session and (args.prepare_only or args.rollback or args.approve_research_gaps):
        p.error("--recover-market-session requires a deployment")
    lock_dir = ROOT / "tmp/releases/ship"
    lock_dir.mkdir(exist_ok=True, parents=True)
    if args.approve_research_gaps:
        revision = commit(args.approve_research_gaps)
        approve_research_gaps(lock_dir / revision, revision)
        return
    with (lock_dir / "ship.lock").open("a+b") as lock, contextlib.ExitStack() as cleanup:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ship(args, cleanup)


def ship(args, cleanup):
    started = now()
    supplied = json.loads(args.host_config.read_bytes())
    # Only connection settings survive. Resolve the current runtime profile
    # from the running task. Prior research/storage approvals never propagate.
    config = {key: supplied[key] for key in ("key", "host", "repository", "staging_root")}
    host = Host(config)
    if args.rollback:
        state = host.state()
        if state["active"] != commit(args.rollback):
            raise ValueError("Rollback commit is not the running dashboard")
        folder = ROOT / "tmp/releases/ship" / args.rollback
        timing = Timing(folder)
        with timing.step("rollback dashboard"):
            host.dashboard("rollback", state, "dashboard-" + args.rollback, state["previous"], "-")
        with timing.step("verify rollback through viewing connection"):
            after = host.state()
            if after["release"] != state["release"] or after["active"] != state["previous"]:
                raise ValueError("Dashboard changed during rollback verification")
            verify_page(after["files"], after["active"])
        print(f"Refresh peteamdpc. Verified rollback to {after['active'] or after['backend']}.")
        return
    git("fetch", "origin", "main")
    upstream = git("rev-parse", "origin/main")
    revision = select_commit(args, upstream)
    if upstream != revision and git("show", "-s", "--format=%P", revision) != upstream:
        raise ValueError("Release would push other commits or a divergent main")
    folder = ROOT / "tmp/releases/ship" / revision
    timing = Timing(folder)
    timing.data.setdefault("ship_started", started)
    with timing.step("push reviewed commit"):
        if upstream != revision:
            timing.data["push_started"] = now()
            git("push", "origin", revision + ":refs/heads/main")
    with timing.step("inspect peteamdpc"):
        state = host.state()
        if not state["complete"]:
            raise ValueError("Current full switch lacks final receipts; inspect activation.log")
        if state["active"] and not state["dashboard_verified"]:
            raise ValueError("Dashboard switch lacks its health receipt; inspect or roll it back")
        if (state["active"] or state["backend"]) == revision:
            verify_page(state["files"], state["active"])
            if "verified" not in timing.data:
                timing.verified()
            print(f"Refresh peteamdpc. Verified {revision}.")
            return
        check_companions(revision, state)
        if not args.prepare_only:
            timing.data["deploy_requested"] = started
        if state["publisher"]:
            classifier = output(["git", "show", state["backend"] + ":scripts/dashboard-eligibility.cjs"])
            rule = json.loads(output(["node", "-", state["backend"], state["active"] or state["backend"], revision],
                                     input=classifier))
        else:
            rule = {"lane": "full", "reason": "peteamdpc needs its first publisher installation"}
        timing.data.update(route=rule, backend=state["backend"], dashboard=state["active"] or state["backend"])
        print(rule["lane"] + " release: " + rule["reason"], flush=True)
    fast = rule["lane"] == "dashboard"
    if args.recover_market_session and fast:
        raise ValueError("Market-session recovery requires a full release")
    repo = config["repository"]
    # Report progress during preparation. The foreground re-reads the latest
    # attempt if CI finished earlier, and activation still checks CI afresh.
    stop_ci = threading.Event()
    pool = cleanup.enter_context(ThreadPoolExecutor(max_workers=1))
    cleanup.callback(stop_ci.set)
    observer = pool.submit(ci_status, revision, repo, fast, timing.report, stop_ci)
    # Re-key full preparation whenever the serving baseline changes.
    if not fast:
        with timing.step("validate and package full release"):
            bundle = clean_package(folder, revision, timing)
            manifest = json.loads((bundle / "manifest.json").read_bytes())
            timing.data["local_checks"] = manifest["validation"]["steps"]
            indexes = {state["files"]["index.html"], manifest["dist_sha256"]["frontend/dist/index.html"]}
            if observer.done():
                observer.result()
        with timing.step("stage full release"):
            prefix = f"ship-{revision[:12]}-{Path(state['release']).name[-12:]}-{(state['active'] or 'base')[:12]}"
            # An interrupted extraction has no integrity receipt. Preserve its
            # evidence and use a fresh directory for the already verified bundle.
            full_id = host.ps(f"""
$id={ps_quote(prefix)}
$n=1
while ((Test-Path (Join-Path {ps_quote(state['config']['releases_root'])} $id)) -and
       !(Test-Path (Join-Path {ps_quote(host.staging)} "$id/prepared.json"))) {{
    $n++; $id={ps_quote(prefix)} + "-r$n"
}}
$id
""")
            if not re.fullmatch(re.escape(prefix) + r"(?:-r[0-9]+)?", full_id):
                raise ValueError("Unexpected full candidate directory")
            directory = host.staging + "/" + full_id
            profile = dict(config, **{k:v for k,v in state["config"].items() if k not in config},
                           previous_release=state["release"], expected_dashboard=state["active"], release_id=full_id)
            profile_path = folder / (full_id + ".json")
            write_atomic(profile_path, profile)
            expected_config = dict(profile, manifest_sha256=sha256(bundle / "manifest.json"), git_commit=revision)
            for key in ("key", "host", "repository"):
                del expected_config[key]
            ready = host.ps(f"""
$p={ps_quote(directory)}
if (Test-Path "$p/ready.json") {{
 $ready=Get-Content -Raw "$p/ready.json"|ConvertFrom-Json
 if ($ready.config_sha256 -ne (Get-FileHash "$p/host.json").Hash -or $ready.manifest_sha256 -ne {ps_quote(expected_config["manifest_sha256"])}) {{throw 'Prepared candidate mismatch'}}
 Get-Content -Raw "$p/host.json"
}}
""")
            if ready:
                if json.loads(ready) != expected_config:
                    raise ValueError("Prepared host configuration differs from the requested release")
            else:
                remote(bundle, profile_path, False, timing=timing)
        if not args.prepare_only and (state["publisher"] or args.install_publisher):
            research = ResearchWait(folder, revision, full_id)
            cleanup.callback(research.close)
            with timing.step("inspect full switch window while CI runs"):
                sample = host.window(state["release"], directory, None)
                timing.data["window"] = sample
                research.report(sample)
                sampled_at = time.monotonic()
    with timing.step("wait for exact-commit CI"):
        already_done = observer.done()
        run = observer.result()
        if already_done and not fast:
            run = ci_status(revision, repo, fast, timing.report)
        timing.data["ci"] = {k:run[k] for k in ("url", "createdAt", "attempt")}
        timing.data["ci"]["jobs"] = [{k:j[k] for k in ("name","startedAt","completedAt","conclusion")} for j in run["jobs"]]
        completed = max(j["completedAt"] for j in run["jobs"] if not fast or j["name"] in {"Frontend quality", "Frontend tests"})
        timing.data["ci"]["gate_seconds"] = (datetime.fromisoformat(completed.replace("Z","+00:00"))
                                             - datetime.fromisoformat(run["createdAt"].replace("Z","+00:00"))).total_seconds()
    if fast:
        name = "dashboard-" + revision
        directory = host.staging + "/" + name
        with timing.step("stage exact CI dashboard"):
            verify_dashboard_attempt(repo, run)
            archive, digest = ci_artifact(folder, revision, repo, run)
            files = inspect_artifact(archive, revision)
            existing = host.ps(f"""
$p={ps_quote(directory)}
New-Item -Force -ItemType Directory -Path $p | Out-Null
$receipt=Join-Path {ps_quote(state["release"])} 'frontend/dashboard-receipts/{revision}.json'
$hash=if (Test-Path "$p/dashboard.zip") {{(Get-FileHash -LiteralPath "$p/dashboard.zip").Hash.ToLowerInvariant()}}
$files=if (Test-Path -LiteralPath $receipt) {{Get-Content -Raw -LiteralPath $receipt | ConvertFrom-Json}}
@{{digest=$hash;files=$files}} | ConvertTo-Json -Compress -Depth 3
""")
            staged = json.loads(existing)
            if staged["digest"] != digest:
                host.upload(archive, directory)
            # Activation checks the archive, inventory and every installed byte
            # under the publish lock. Reuse a matching stage on a held release.
            if args.prepare_only or staged != {"digest": digest, "files": files}:
                host.dashboard("stage", state, name, revision, digest)
    if args.prepare_only or (not state["publisher"] and not args.install_publisher):
        timing.data["prepared_at"] = now()
        write_atomic(timing.path, timing.data)
        print(f"Prepared {revision}. First publisher installation requires approval." if not state["publisher"]
              else f"Prepared {revision}.")
        return
    with timing.step("verify viewing connection before activation"):
        try:
            verify_page(state["files"], state["active"])
        except (ValueError, OSError):
            if state["publisher"] or not args.install_publisher:
                raise
            verify_page(state["files"], state["active"], port=4176)
            install_view(bundle)
            verify_page(state["files"], state["active"])
    if fast:
        with timing.step("verify immutable dashboard URLs before publication"):
            verify_page(files, revision, route=f"/dashboard-builds/{revision}/index.html")
        with timing.step("activate dashboard"):
            latest = ci_status(revision, repo, True, timing.report)
            if (latest["databaseId"], latest["attempt"]) != (run["databaseId"], run["attempt"]):
                raise ValueError("CI run or attempt changed while staging the dashboard")
            verify_dashboard_attempt(repo, latest)
            ci_path = folder / "dashboard-ci.json"
            write_atomic(ci_path, dict(commit=revision, run=run["databaseId"], attempt=run["attempt"],
                                       digest=digest, verified_at=time.time()))
            host.upload(ci_path, directory)
            timing.data["switch"] = host.dashboard("activate", state, name, revision, sha256(ci_path))
        with timing.step("verify dashboard through viewing connection"):
            try:
                verify_page(files, revision)
            except Exception:
                # The host rechecks release, current and previous pointers under
                # the lock. Never require a successful fetch of the failed page
                # as a prerequisite for that compare-and-swap rollback.
                host.dashboard("rollback", dict(state, active=revision), name, state["active"], "-")
                verify_page(state["files"], state["active"])
                raise
    else:
        with timing.step("wait for safe full switch"):
            while not sample["ready"] or time.monotonic() - sampled_at > 15:
                research.consume()
                sample = host.window(state["release"], directory, research.approved_commit)
                timing.data["window"] = sample
                research.report(sample)
                if sample["ready"]:
                    break
                for _ in range(45):
                    time.sleep(1)
                    if research.consume():
                        break
        with timing.step("guarded full activation"), observe_switch(timing, indexes):
            remote(bundle, profile_path, True, prepared=True, research_gap_commit=research.approved_commit,
                   recover_market_session=args.recover_market_session, timing=timing)
        with timing.step("verify full release through viewing connection"):
            after = host.state()
            timing.data["host_steps"] = after.get("host_steps", [])
            timing.data["host_preparation_seconds"] = after.get("preparation", {})
            if after["backend"] != revision or after["active"] is not None or not after["complete"]:
                raise ValueError("Unexpected serving identity after full switch")
            verify_page(after["files"], None)
    timing.verified()
    if not fast:
        with timing.step("confirm Practice continuation after verified full switch"):
            timing.data["practice"] = host.resume_practice(after["release"], directory, bundle)
            timing.report("Practice " + json.dumps(timing.data["practice"]))
    print(f"Refresh peteamdpc. Verified {revision}. Timing: {timing.path}")
