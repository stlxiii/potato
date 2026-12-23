"""Container entry point: runs the web app and the cleanup worker side by side.

Everything both print goes to the container log as usual and is also kept in the
database (db.py), so the Log page can show it. If either process exits, the other
is stopped and the container exits, so Docker's restart policy brings both back.
"""
import glob
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time

import db
import settings

# One gunicorn process keeps the sign-in lockout counts in one place; its threads serve
# requests side by side, so a long upload or a playing video doesn't hold up the rest.
# Extra gunicorn options can be given in GUNICORN_CMD_ARGS. Requests are logged by the
# app itself (app.py), which leaves out the Log page's own refreshes.
WEB = [
    sys.executable, "-m", "gunicorn", "app:app",
    "--bind", "0.0.0.0:5000",
    "--workers", "1",
    "--worker-class", "gthread",
    "--threads", "16",
    "--timeout", "60",
    "--graceful-timeout", "10",
    "--worker-tmp-dir", "/dev/shm", "--no-control-socket",
]

WORKER_PREFIX = re.compile(r"^\[worker [^\]]*\] ")
GUNICORN_PREFIX = re.compile(r"^\[[^\]]+\] \[\d+\] \[(\w+)\] ")
GUNICORN_LEVELS = {"WARNING": "warn", "ERROR": "error", "CRITICAL": "error"}
PRUNE_EVERY = 600

lines: queue.Queue = queue.Queue()
write_lock = threading.Lock()


def classify(source: str, text: str) -> tuple[str, str]:
    """The level and the message without the timestamp prefix (the database has the time)."""
    level = "info"
    if source == "worker":
        text = WORKER_PREFIX.sub("", text)
        if text.startswith(("deleted", "copied", "moved", "shrank", "finished shrinking")):
            level = "ok"
        elif text.startswith(("could not", "skipped", "cancelled")) or "interrupted by a restart" in text:
            level = "warn"
    else:
        match = GUNICORN_PREFIX.match(text)
        if match:
            level = GUNICORN_LEVELS.get(match.group(1), "info")
            text = text[match.end():]
    if text.startswith("error") or re.search(r"Traceback|\b\w*(Error|Exception)\b:", text):
        level = "error"
    elif level == "info" and re.search(r"wrong password|locked out", text, re.I):
        level = "warn"
    return level, text


def record(source: str, text: str) -> None:
    level, message = classify(source, text)
    lines.put((time.time(), source, level, message))


def say(message: str) -> None:
    print(f"[run] {message}", flush=True)
    lines.put((time.time(), "system", "warn" if "exited" in message else "info", message))


def pump(proc: subprocess.Popen, source: str) -> None:
    """Pass a child's output to the container log and keep a copy for the Log page."""
    for raw in proc.stdout:
        sys.stdout.write(raw)
        sys.stdout.flush()
        text = raw.rstrip("\n")
        if text.strip():
            record(source, text)


def drain() -> None:
    batch = []
    while True:
        try:
            batch.append(lines.get_nowait())
        except queue.Empty:
            break
    if batch:
        with write_lock:
            db.add_log(batch)


def writer() -> None:
    """Save collected lines about once a second, and trim old ones now and then."""
    last_prune = 0.0
    while True:
        time.sleep(1)
        try:
            drain()
            if time.time() - last_prune > PRUNE_EVERY:
                with write_lock:
                    db.prune_log(settings.get("history_days"))
                last_prune = time.time()
        except Exception as exc:  # the log must never stop the app
            print(f"[run] could not save log lines: {exc!r}", flush=True)


def start(source: str, args: list[str]) -> subprocess.Popen:
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, errors="replace")
    threading.Thread(target=pump, args=(proc, source), daemon=True).start()
    return proc


def become_user() -> None:
    """Unraid's convention: run as PUID:PGID (nobody:users) and create files with UMASK, so what
    potato writes stays editable over the network shares like everything else there."""
    try:
        os.umask(int(os.environ.get("UMASK", "000"), 8))
    except ValueError:
        say(f"UMASK {os.environ['UMASK']!r} is not an octal number like 000 or 022; using 000")
        os.umask(0)
    if os.getuid() != 0:
        return  # already started as a non-root user (docker --user)
    uid, gid = int(os.environ.get("PUID", "99")), int(os.environ.get("PGID", "100"))
    if uid == 0:
        say("PUID is 0: running as root")
        return
    # Only potato's own /config changes hands (its database and secret key).
    config = db.DB_PATH.parent
    config.mkdir(parents=True, exist_ok=True)
    for path in [config, *config.rglob("*")]:
        st = os.lstat(path)
        if (st.st_uid, st.st_gid) != (uid, gid):
            os.lchown(path, uid, gid)
    # The work folder for shrinking: Docker makes a missing host folder as root, so take it over
    # (the folder itself only; potato clears what's inside it at start).
    work = os.environ.get("POTATO_WORK", "/work")
    if os.path.ismount(work) and (os.stat(work).st_uid, os.stat(work).st_gid) != (uid, gid):
        os.chown(work, uid, gid)
        say(f"gave the work folder {work} to {uid}:{gid}")
    # Keep access to graphics devices passed to the container (hardware encoding): join their groups.
    devices = glob.glob("/dev/dri/*") + glob.glob("/dev/nvidia*")
    extra = sorted({os.stat(d).st_gid for d in devices if stat.S_ISCHR(os.stat(d).st_mode)} - {gid, 0})
    os.setgroups(extra)
    os.setgid(gid)
    os.setuid(uid)


become_user()
# Made (and switched to WAL) here, alone: on a new install the log writer, the worker and the web app
# would otherwise all create it at once, and SQLite refuses all but one of them.
db.connect().close()
threading.Thread(target=writer, daemon=True).start()
say("starting potato" + (" (dev copy: no password)" if os.environ.get("POTATO_DEV") == "1" else ""))
say(f"running as uid {os.getuid()}, gid {os.getgid()}, umask {os.umask(os.umask(0)):03o}")
# detect.py (detect mode) only reads, at the lowest priority; its lines go with the worker's.
procs = {"worker": start("worker", [sys.executable, "worker.py"]), "web": start("web", WEB),
         "detect": start("worker", [sys.executable, "detect.py"])}


def finish(code: int) -> None:
    for p in procs.values():
        if p.poll() is None:
            p.terminate()
    for p in procs.values():
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
    time.sleep(0.2)  # let the last lines through
    try:
        drain()
    except Exception:
        pass
    sys.exit(code)


def stop(*_):
    say("stopping")
    finish(0)


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

while all(p.poll() is None for p in procs.values()):
    time.sleep(1)
name, exited = next((n, p) for n, p in procs.items() if p.poll() is not None)
say(f"{name} exited with code {exited.returncode}; stopping the container")
finish(exited.returncode or 1)
