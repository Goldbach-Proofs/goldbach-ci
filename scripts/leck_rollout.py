"""Host administrator for Leck. No repository checkout, GitHub token or inbound service."""
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import leck_release as release  # noqa: E402

REPO = "Goldbach-Proofs/goldbach-ci"
WORKFLOW = "leck-upgrade.yml"
STATE = Path("/var/lib/goldbach-leck-release")
TOOLS = Path("/opt/goldbach-toolchains")
CFG = Path("/etc/goldbach-ci-v4")
SYSTEM = Path("/run/systemd/system")
CLI = Path("/opt/goldbach-ci-v4/.venv/bin")
KEYS = {"leck_bin": "leck", "leck_worker_bin": "leck-worker"}


def approved(run, main):
    if not (run["event"] == "workflow_dispatch" and run["head_branch"] == "main"
            and run["head_sha"] == main and run["path"] == ".github/workflows/" + WORKFLOW
            and run["status"] == "completed" and run["conclusion"] == "success"
            and (run["head_repository"] or {}).get("full_name") == REPO):
        raise ValueError("unapproved workflow run")
    match = re.fullmatch(r"Leck (?P<tag>" + release.VERSION + r") (?P<sha>" + release.DIGEST + r")",
                         run["display_title"])
    if not match:
        raise ValueError("invalid dispatch")
    return match["tag"], match["sha"]


def run(*args, timeout=90):
    return subprocess.check_output(args, timeout=timeout, text=True, stderr=subprocess.DEVNULL).strip()


def put(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        os.fchmod(f.fileno(), mode)
    os.replace(f.name, path)


def update(data, tag):
    release.version(tag)
    doc = tomllib.loads(data.decode())
    for key, name in KEYS.items():
        old = doc[key]
        if not old.endswith("/bin/" + name) or not old.startswith(str(TOOLS) + "/leck-"):
            raise ValueError("nonstandard toolchain")
        current = old.removeprefix(str(TOOLS) + "/leck-").removesuffix("/bin/" + name)
        if release.version(current) > release.version(tag):
            raise ValueError("automatic downgrade refused")
        new = str(TOOLS / ("leck-" + tag) / "bin" / name)
        if data.count(old.encode() + b'"') != 1:
            raise ValueError("ambiguous path")
        data = data.replace(old.encode() + b'"', new.encode() + b'"')
        doc[key] = new
    if tomllib.loads(data.decode()) != doc:
        raise ValueError("unexpected configuration changes")
    return data


def install(tag, digest):
    dest = TOOLS / ("leck-" + tag)
    with tempfile.TemporaryDirectory(dir=TOOLS) as temp:
        candidate = Path(temp) / "verified"
        release.fetch(tag, digest, candidate, cache=STATE)
        if dest.exists():
            for name in release.BINS:
                target = dest / "bin" / name
                if target.is_symlink() or target.read_bytes() != (candidate / "bin" / name).read_bytes():
                    raise ValueError("existing binary mismatch")
        else:
            candidate.rename(dest)
    output = run("systemd-run", "--quiet", "--collect", "--wait", "--pipe", "--uid=goldbach-sandbox",
                 "-p", "PrivateTmp=yes", "-p", "PrivateNetwork=yes", "-p", "NoNewPrivileges=yes",
                 "-p", "WorkingDirectory=/tmp", "-p", "MemoryMax=3G", "-p", "CPUQuota=200%",
                 "-p", "RuntimeMaxSec=150", "/bin/bash", Path(__file__).with_name("leck-smoke.sh"), dest,
                 timeout=180)
    if output.splitlines() != ["leck " + tag[1:], "matched", "goal_mismatch"]:
        raise RuntimeError("Leck regression probe failed")


def show(unit, prop):
    return run("systemctl", "show", unit, "-p", prop, "--value")


def permitted_launcher(exe):
    return exe in {str(CLI / "goldbach-ci"), str(CLI / "python") + " -B -m goldbach_ci.cli",
                   "/opt/goldbach-ci-master-faf46a7/.venv/bin/goldbach-ci",
                   "/opt/goldbach-ci-worker-faf46a7/.venv/bin/goldbach-ci"}


def nodes():
    result = []
    output = run("systemctl", "list-units", "goldbach-ci-worker@*.service", "--no-legend", "--plain", "--no-pager")
    for line in output.splitlines():
        unit = line.split()[0]
        if not re.fullmatch(r"goldbach-ci-worker@[a-z0-9-]+\.service", unit):
            raise RuntimeError("unsupported unit")
        if (show(unit, "ActiveState") != "active" or show(unit, "NeedDaemonReload") != "no"
                or show(unit, "KillMode") != "process" or show(unit, "TimeoutStopUSec") != "17h"):
            raise RuntimeError("worker unavailable or not draining safely: " + unit)
        command = show(unit, "ExecStart").split("argv[]=")[1].split(" ;")[0]
        exe, sep, path = command.partition(" worker run --config ")
        if not sep or not permitted_launcher(exe) or not re.fullmatch(
                r"/(?:etc/goldbach-ci-v4/worker(?:-background)?|opt/goldbach-ci-audit-[a-f0-9-]+/worker)\.toml", path):
            raise RuntimeError("unknown worker layout: " + unit)
        config = Path(path)
        if config.is_symlink() or config.stat().st_uid or config.stat().st_mode & 0o022:
            raise RuntimeError("unsafe config")
        result.append((unit, exe, config, show(unit, "MainPID")))
    if not result:
        raise RuntimeError("no local workers")
    return sorted(result, key=lambda x: ("grh-" in x[0], "std-" not in x[0], x[0]))


def check(unit, exe, candidate):
    env = re.findall(r"(/[^ ]+) \(ignore_errors=no\)", show(unit, "EnvironmentFiles"))
    if not env:
        raise RuntimeError("missing worker environment")
    args = [arg for path in env for arg in ("-p", "EnvironmentFile=" + path)]
    run("systemd-run", "--quiet", "--wait", "--collect", "--pipe", *args,
        "--working-directory=" + show(unit, "WorkingDirectory"), *exe.split(), "worker", "check",
        "--config", candidate, timeout=180)


def switch(unit, exe, candidate, old_pid, drop):
    if show(unit, "MainPID") != old_pid or show(unit, "ActiveState") != "active":
        raise RuntimeError("concurrent change: " + unit)
    drop.parent.mkdir(exist_ok=True)
    command = f"{exe} worker run --config {candidate}"
    put(drop, f"[Service]\nExecStart=\nExecStart={command}\n".encode(), 0o644)
    run("systemctl", "daemon-reload")
    if "argv[]=" + command + " ;" not in show(unit, "ExecStart"):
        raise RuntimeError("unexpected worker override")
    run("systemctl", "restart", unit, timeout=18 * 3600)
    for _ in range(40):
        pid = show(unit, "MainPID")
        if pid != "0" and pid != old_pid and show(unit, "ActiveState") == "active":
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            log = run("journalctl", "--no-pager", "-o", "cat", "-u", unit, "_PID=" + pid, "-n", "120")
            if os.fsencode(candidate) in args and re.search(r'/heartbeat "HTTP/[\d.]+ 200 OK"', log):
                print("healthy", unit, pid, flush=True)
                return
        time.sleep(3)
    raise RuntimeError("no heartbeat: " + unit)


def deploy(tag, seq):
    workers = nodes()
    changes = {}
    for unit, exe, src, _ in workers:
        original = src.read_bytes()
        new = update(original, tag)
        if original == new:
            continue
        candidate = src.with_name(src.name + ".next-" + str(seq))
        if src not in changes:
            if candidate.exists() or candidate.is_symlink():
                raise RuntimeError("candidate already exists")
            put(candidate, new)
            changes[src] = (original, new, candidate, stat.S_IMODE(src.stat().st_mode))
        check(unit, exe, candidate)
    drops = {}
    try:
        for unit, exe, src, pid in workers:
            if src not in changes:
                continue
            drop = SYSTEM / (unit + ".d") / "zz-goldbach-leck-release.conf"
            if drop.exists() or drop.is_symlink() or src.read_bytes() != changes[src][0]:
                raise RuntimeError("configuration changed")
            drops[unit] = (drop, pid)
            switch(unit, exe, changes[src][2], pid, drop)
        for src, (original, new, candidate, mode) in changes.items():
            if src.read_bytes() != original or candidate.read_bytes() != new:
                raise RuntimeError("concurrent configuration edit")
            put(src.with_name(src.name + ".before-" + str(seq)), original)
            put(src, new, mode)
            link = candidate.with_suffix(".link-" + str(seq))
            link.symlink_to(src.name)
            os.replace(link, candidate)
        for drop, _ in drops.values():
            drop.unlink()
        if drops:
            run("systemctl", "daemon-reload")
    except Exception:
        for src, (original, new, _, mode) in changes.items():
            if src.read_bytes() == new:
                put(src, original, mode)
        for drop, _ in drops.values():
            drop.unlink(missing_ok=True)
        run("systemctl", "daemon-reload")
        for unit, (_, pid) in reversed(drops.items()):
            if show(unit, "MainPID") != pid and show(unit, "ActiveState") != "deactivating":
                run("systemctl", "restart", unit, timeout=18 * 3600)
        raise


def main():
    if (STATE / "pending").exists():
        raise RuntimeError("inspect interrupted or failed rollout before clearing pending")
    result = release.api(f"{REPO}/actions/workflows/{WORKFLOW}/runs?branch=main&event=workflow_dispatch&per_page=1")
    if not result["workflow_runs"]:
        return
    job = result["workflow_runs"][0]
    seq = int(job["id"])
    done = STATE / "applied.json"
    if done.exists() and seq <= json.loads(done.read_text())["run"]:
        return
    if job["conclusion"] != "success":
        return
    tag, digest = approved(job, release.api(REPO + "/commits/main")["sha"])
    if (CFG / "worker-release.toml").exists():
        raise RuntimeError("coordinate pinned audit builds first")
    receipt = json.dumps(dict(run=seq, version=tag, sha256=digest)).encode()
    install(tag, digest)
    put(STATE / "pending", receipt)
    deploy(tag, seq)
    os.replace(STATE / "pending", done)
    print("applied", tag, seq)


if __name__ == "__main__":
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
