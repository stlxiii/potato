import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from flask import Flask, Request, flash, g, has_request_context, jsonify, redirect, render_template, request, session, url_for
from flask.sessions import SecureCookieSessionInterface
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markupsafe import Markup

import db
import detect
import hardware
import media
import merging
import presets
import settings
import texts
import volumes


class Discard(io.BytesIO):
    """Takes a file nobody asked for, and keeps nothing."""

    def write(self, data) -> int:
        return len(data)


class PotatoRequest(Request):
    """Uploads wait in the folder upload() picks (g.spool), not in the container's own /tmp: that is
    Docker's disk, which every container shares. Files sent anywhere else are thrown away."""

    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        if not g.get("spool"):
            return Discard()
        file = tempfile.TemporaryFile("w+b", dir=g.spool)  # has no name, and is gone once closed
        g.spooled.append(file)
        return file


app = Flask(__name__)
app.request_class = PotatoRequest


def load_secret_key() -> str:
    """The key that signs sign-in cookies, kept in /config so sign-ins survive a recreate.

    SECRET_KEY overrides it. Without a writable /config the key is random per start.
    """
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = db.DB_PATH.parent / "secret_key"
    for _ in range(2):
        try:
            key = path.read_text().strip()
            if key:
                return key
        except FileNotFoundError:
            pass
        except OSError:
            break
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # never replaces a key
            with os.fdopen(fd, "x") as f:
                f.write(secrets.token_hex(32))
        except FileExistsError:
            continue  # made at the same moment elsewhere: read that one
        except OSError:
            break
    print("[app] /config is not writable: sign-ins end when the container restarts", flush=True)
    return secrets.token_hex(32)


app.secret_key = load_secret_key()
# POTATO_DEV=1: the test copy (see dev/). No password, and its own cookie, because cookies are
# shared by every port on a host and the dev copy must not sign you out of the real one.
DEV = os.environ.get("POTATO_DEV") == "1"
app.config.update(
    SESSION_COOKIE_NAME="potato_dev_session" if DEV else "potato_session",  # other apps on the same host must not share the cookie
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,   # everything but /upload, which checks the free space instead
    MAX_FORM_MEMORY_SIZE=2 * 1024 * 1024,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)


def over_https() -> bool:
    """Whether this page came over HTTPS: directly, or through a proxy that says so (NginxProxyManager
    and others send X-Forwarded-Proto). A visitor can fake the header, but only to make their own
    cookie stricter."""
    proto = request.headers.get("X-Forwarded-Proto", "")
    return request.is_secure or "https" in {p.strip().lower() for p in proto.split(",")}


class SessionCookie(SecureCookieSessionInterface):
    """Marks the sign-in cookie Secure when the page came over HTTPS, so the browser never sends it
    back over plain HTTP. Not over plain HTTP itself: browsers refuse a Secure cookie there, and
    http://your-server:8383 would never stay signed in."""

    def get_cookie_secure(self, app) -> bool:
        return has_request_context() and over_https()


app.session_interface = SessionCookie()

PASSWORD = os.environ.get("POTATO_PASSWORD", "")
# What a sign-in cookie holds: it only counts for the password it was made with, so changing or
# removing the password signs every device out.
SIGN_IN = hmac.new(app.secret_key.encode(), PASSWORD.encode(), "sha256").hexdigest()
if not PASSWORD and not DEV:
    print("[app] POTATO_PASSWORD is not set: potato is locked until you add it to the container settings", flush=True)
MAX_FAILURES, LOCKOUT_SECONDS = 10, 15 * 60
failures: dict[str, list[float]] = {}
failures_lock = threading.Lock()  # gunicorn serves requests on several threads
ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
ROOT.mkdir(parents=True, exist_ok=True)

KINDS = {
    "video": media.VIDEO_EXTS,
    "audio": {".mp3", ".flac", ".aac", ".m4a", ".wav", ".ogg", ".opus", ".wma", ".alac"},
    "image": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp", ".svg", ".tif", ".tiff"},
    "text": {".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx", ".txt", ".nfo", ".md", ".log", ".json", ".xml", ".csv", ".pdf"},
    "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".iso"},
}


# potato shows text files, whatever their name ends in: as a page of text, never as the file itself.
# Only the contents tell (read_text), and those are read when a file is tapped, not to list a folder,
# which would wake sleeping disks. Files of these kinds aren't text, so they're never read.
NOT_TEXT = {"video", "audio", "image", "archive"}
VIEW_MAX = 1024 * 1024  # bytes shown; the rest of a bigger file is left out


def maybe_text(path: Path, subtitle_exts: frozenset[str]) -> bool:
    """Whether a file may be text, going by its name alone."""
    suffix = path.suffix.lower()
    return suffix == ".svg" or suffix in subtitle_exts or kind_of(path) not in NOT_TEXT


# Subtitles Plex picks up when they're named like the video: "Movie (2020).en.forced.srt".
SUBTITLE_FLAGS = {"forced", "sdh", "cc", "hi", "default"}
LANGUAGE_CODES = {
    "en", "eng", "fr", "fre", "fra", "es", "spa", "de", "ger", "deu", "it", "ita", "pt", "por", "nl", "dut", "nld",
    "sv", "swe", "no", "nor", "nb", "nob", "nn", "da", "dan", "fi", "fin", "is", "ice", "isl", "pl", "pol", "cs", "cze",
    "ces", "sk", "slo", "slk", "hu", "hun", "ro", "rum", "ron", "bg", "bul", "hr", "hrv", "sr", "srp", "sl", "slv",
    "ru", "rus", "uk", "ukr", "el", "gre", "ell", "tr", "tur", "ar", "ara", "he", "heb", "fa", "per", "fas", "hi", "hin",
    "bn", "ben", "ta", "tam", "te", "tel", "th", "tha", "vi", "vie", "id", "ind", "ms", "may", "msa", "tl", "fil",
    "zh", "chi", "zho", "ja", "jpn", "ko", "kor", "ca", "cat", "eu", "baq", "eus", "gl", "glg", "et", "est", "lv", "lav",
    "lt", "lit", "und",
}
LANGUAGE_NAMES = {
    "english": "en", "french": "fr", "francais": "fr", "français": "fr", "spanish": "es", "espanol": "es",
    "español": "es", "german": "de", "deutsch": "de", "italian": "it", "portuguese": "pt", "dutch": "nl",
    "swedish": "sv", "norwegian": "no", "danish": "da", "finnish": "fi", "polish": "pl", "czech": "cs",
    "hungarian": "hu", "romanian": "ro", "russian": "ru", "ukrainian": "uk", "greek": "el", "turkish": "tr",
    "arabic": "ar", "hebrew": "he", "hindi": "hi", "thai": "th", "vietnamese": "vi", "indonesian": "id",
    "chinese": "zh", "japanese": "ja", "korean": "ko",
}


def subtitle_tags(stem: str) -> list[str]:
    """The language and flags at the end of a subtitle's name, to keep when it's renamed:
    "Movie.en.forced" → ["en", "forced"], "English" → ["en"]."""
    parts, tags = stem.split("."), []
    while len(parts) > 1 and len(tags) < 3:
        part = parts[-1]
        base = part.split("-")[0].lower()
        if not (part.lower() in SUBTITLE_FLAGS or (base in LANGUAGE_CODES and re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z]{2})?", part))):
            break
        tags.insert(0, parts.pop())
    if not any(t.split("-")[0].lower() in LANGUAGE_CODES for t in tags):
        if len(parts) == 1 and parts[0].lower() in LANGUAGE_CODES:  # "en.srt"
            return [parts[0]] + tags
        words = re.findall(r"[^\W\d_]+", parts[-1])
        if words and words[-1].lower() in LANGUAGE_NAMES:
            tags.insert(0, LANGUAGE_NAMES[words[-1].lower()])
    return tags


def subtitle_suffix(name: str) -> str:
    """What a subtitle keeps when it's named like another file: its language, flags and extension.
    "English.srt" → ".en.srt"."""
    stem, ext = posixpath.splitext(name)
    return "".join("." + t for t in subtitle_tags(stem)) + ext


def kind_of(path: Path) -> str:
    suffix = path.suffix.lower()
    for kind, suffixes in KINDS.items():
        if suffix in suffixes:
            return kind
    return "file"


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def safe_path(rel: str = "") -> Path:
    rel = (rel or "").replace("\\", "/")
    candidate = (ROOT / rel).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        raise ValueError("Invalid path")
    if volumes.is_trash(candidate.relative_to(ROOT).as_posix()):
        raise ValueError("Invalid path")  # what's in the trash is only reached through its list
    return candidate


def relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def folder_arg(path: Path) -> str:
    """The ?path= value for a folder: empty for the root."""
    rel = relative(path)
    return "" if rel == "." else rel


def item_at(rel_in: str) -> tuple[Path, Path]:
    """The folder an item is in (resolved, inside ROOT) and the item itself, not following a link."""
    parent = safe_path(posixpath.dirname(rel_in))
    name = posixpath.basename(rel_in)
    path = parent / name
    if not name or name in (".", "..", volumes.TRASH) or not (path.exists() or path.is_symlink()):
        raise ValueError("it's no longer there")
    return parent, path


def mark_for(rel: str, marks):
    """The mark that makes rel deleted: its own, or one on a folder above it."""
    while rel:
        if rel in marks:
            return marks[rel]
        rel = posixpath.dirname(rel)
    return None


def delay_text() -> str:
    seconds = settings.delete_delay()
    if seconds < 60:
        return "a few seconds"
    if seconds < 3600:
        minutes = round(seconds / 60)
        return f"{minutes} minute{'' if minutes == 1 else 's'}"
    hours = seconds / 3600
    return f"{hours:g} hour{'' if hours == 1 else 's'}"


def read_only() -> bool:
    return bool(settings.get("read_only"))


READ_ONLY_MESSAGE = "Read-only mode is on. Turn it off in Options to change files."


def save_new(upload, directory: Path, name: str) -> Path:
    """Save an upload without ever replacing an existing file: "a.txt" becomes "a (1).txt".
    One that can't be finished (a full disk, say) is left for the worker to remove."""
    stem, suffix = posixpath.splitext(name)
    for n in range(1000):
        candidate = directory / (name if n == 0 else f"{stem} ({n}){suffix}")
        try:
            out = open(candidate, "xb")  # "x": fails if the name is taken
        except FileExistsError:
            continue
        try:
            with out:
                shutil.copyfileobj(upload.stream, out, 1024 * 1024)
        except OSError:
            st = candidate.stat()
            db.mark(relative(candidate), False, st.st_size, int(st.st_mtime), 0)
            raise
        return candidate
    raise OSError("No free file name")


def can_write(directory: Path) -> bool:
    """Whether uploads and new folders belong here: writable, and on a mounted volume.

    Folders outside any mount live inside the container and vanish on recreate, such as
    /data itself when only subfolders of it are mounted.
    """
    if read_only() or not os.access(directory, os.W_OK):
        return False
    path = directory
    while True:
        if os.path.ismount(path):
            return True
        if path == ROOT:
            return False
        path = path.parent


def on_read_only_mount(path: Path) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def can_remove(path: Path) -> bool:
    """Whether an item can be deleted or moved away: its folder is writable, and a folder is
    writable itself, not a mounted volume and has none inside. index() works this out the same way
    for a list."""
    if not can_write(path.parent):
        return False
    if path.is_symlink() or not path.is_dir():
        return True
    return os.access(path, os.W_OK) and not volumes.has_volume(path)


def only_folder() -> str | None:
    """The one folder on the main page, when there's nothing else there and nothing can be added:
    the main page is then skipped. None if the main page is worth showing."""
    if can_write(ROOT):
        return None
    try:
        with os.scandir(ROOT) as entries:
            found = list(islice(entries, 2))
        # It has to be one that opens: if it failed, its page would send the user back here, forever.
        if len(found) == 1 and found[0].is_dir(follow_symlinks=False) and os.access(found[0].path, os.R_OK | os.X_OK):
            return found[0].name
    except OSError:
        pass
    return None


def note(message: str) -> None:
    """A line for the container log and the Log page (run.py keeps a copy)."""
    print(db.one_line(message), flush=True)


def whole_number(text: str | None) -> int | None:
    """An id from a request, or None if it isn't a plain number that fits the database."""
    return int(text) if text and len(text) <= 18 and text.isascii() and text.isdigit() else None


def wants_json() -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def savings_text() -> str:
    """The running total shown at the bottom of every page."""
    totals = db.stats()
    count = totals.get("shrunk_count", 0)
    if not count:
        return "No videos shrunk yet"
    since = datetime.fromtimestamp(totals.get("created_at", time.time()))
    # No-break spaces keep the size and the date in one piece when the line wraps.
    size = human_size(max(totals.get("saved_bytes", 0), 0)).replace(" ", "\u00a0")
    return f"Saved {size} on {count} video{'' if count == 1 else 's'} since {since:%b}\u00a0{since.day},\u00a0{since.year}"


@app.context_processor
def savings():
    return {"savings_text": savings_text()} if request.endpoint not in ("login", "static") else {}


@app.context_processor
def asset_version():
    try:
        return {"asset_v": int((Path(app.static_folder) / "app.css").stat().st_mtime)}
    except OSError:
        return {"asset_v": 0}


# Not logged: assets, and what the Log page and trash list fetch while they're open.
QUIET_GETS = ("/log/data", "/view/check", "/upload/check", "/trash", "/jobs", "/folders", "/sizes", "/detect", "/potato/jobs", "/potato/preview")


@app.context_processor
def script_nonce():
    """Only scripts carrying this page's random value may run (see protect)."""
    g.nonce = secrets.token_urlsafe(16)
    return {"nonce": g.nonce}


@app.after_request
def protect(response):
    """Tell the browser to run only potato's own scripts and never show potato inside another site."""
    script = f"'nonce-{g.nonce}'" if g.get("nonce") else "'none'"
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src {script}; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "private, no-cache"
    return response


@app.after_request
def log_request(response):
    if not (request.method == "GET" and (request.path.startswith("/static/") or request.path in QUIET_GETS)):
        target = request.full_path.rstrip("?")
        note(f"{request.method} {target} → {response.status_code} ({request.remote_addr})")
    return response


@app.context_processor
def inject_dev():
    return {"dev": DEV}


@app.before_request
def session_length():
    app.permanent_session_lifetime = timedelta(days=settings.get("session_days"))


def sign_in_id() -> str:
    """How this device's sign-in is kept in the database: a hash, so the database can't be used to sign in."""
    return hashlib.sha256(str(session.get("device", "")).encode()).hexdigest()


def signed_in() -> bool:
    """Whether the cookie was made with today's password and that device hasn't signed out."""
    if DEV:
        return True
    return (bool(PASSWORD) and hmac.compare_digest(str(session.get("auth", "")).encode(), SIGN_IN.encode())
            and "device" in session and db.sign_in_valid(sign_in_id(), settings.get("session_days") * 86400))


def from_potato() -> bool:
    """Whether a request that changes something comes from potato's own pages. Other sites can make a
    browser send one along with its cookie, and so can other apps on the same server: to a browser
    they're the same site, whatever their port."""
    if wants_json():
        return True  # browsers don't let another site add this header
    origin = request.headers.get("Origin")
    if origin is None:  # not a browser, or an old one
        return request.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")
    hosts = {request.host, request.headers.get("Host", ""), request.headers.get("X-Forwarded-Host", "")}
    return urlsplit(origin).netloc.lower() in {h.strip().lower() for h in hosts if h.strip()}


@app.before_request
def refuse_other_sites():
    # Signing in needs no check: it takes the password.
    if request.method in ("GET", "HEAD", "OPTIONS") or request.endpoint == "login" or from_potato():
        return None
    note(f"refused a request from another site: {request.headers.get('Origin', 'unknown')}")
    return "This request didn't come from one of potato's own pages, so it was refused.\n", 403, {"Content-Type": "text/plain"}


@app.before_request
def require_login():
    if request.endpoint in ("login", "static", "favicon") or signed_in():
        return None
    if wants_json() or request.method != "GET":
        return jsonify(ok=False, error="Sign in required"), 401
    return redirect(url_for("login", next=request.full_path))


def recent_failures(ip: str) -> list[float]:
    now = time.monotonic()
    times = [t for t in failures.get(ip, []) if now - t < LOCKOUT_SECONDS]
    failures[ip] = times
    return times


def safe_next(target: str) -> str:
    # Only same-site paths, never "//host" or a full URL. Browsers drop tabs and line breaks from
    # addresses, so "/<tab>/host" would become "//host".
    if target.startswith("/") and not target.startswith("//") and not re.search(r"[\x00-\x1f\x7f\\]", target):
        return target
    return url_for("index")


@app.route("/favicon.ico")
def favicon():
    """Browsers ask for this on their own, before any page says where the icon is."""
    return redirect(url_for("static", filename="favicon-64.png"))


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = safe_next(request.values.get("next", ""))
    if signed_in():
        return redirect(next_url)
    error = None
    status = 200
    if request.method == "POST" and PASSWORD:
        ip = request.remote_addr or "?"
        with failures_lock:
            locked = len(recent_failures(ip)) >= MAX_FAILURES
            correct = not locked and hmac.compare_digest(
                request.form.get("password", "").encode(), PASSWORD.encode()
            )
            if correct:
                failures.pop(ip, None)
            elif not locked:
                failures.setdefault(ip, []).append(time.monotonic())
        if locked:
            note(f"sign-in refused, locked out: {ip}")
            error, status = "Too many wrong passwords. Try again in 15 minutes.", 429
        elif correct:
            note(f"signed in: {ip}")
            session.clear()
            session.permanent = True
            session["auth"] = SIGN_IN
            session["device"] = secrets.token_urlsafe(32)
            db.add_sign_in(sign_in_id())
            return redirect(next_url)
        else:
            note(f"wrong password: {ip}")
            time.sleep(1)
            error, status = "Wrong password.", 401
    return render_template("login.html", configured=bool(PASSWORD), error=error, next=next_url,
                           tap_to_type=settings.get("tap_to_type")), status


@app.route("/logout", methods=["POST"])
def logout():
    if "device" in session:
        db.end_sign_in(sign_in_id())  # a copy of the cookie stops working too
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a directory")

        rel_path = folder_arg(directory)
        skip_home = only_folder()
        if skip_home and not rel_path:
            return redirect(url_for("index", path=skip_home))
        parts = Path(rel_path).parts if rel_path else ()
        breadcrumbs = [{"name": name, "path": "/".join(parts[:i + 1])} for i, name in enumerate(parts)]

        marks = db.active_marks()
        folder_mark = mark_for(rel_path, marks)
        options = settings.current()
        size_option = next(o for o in options if o["option"].key == "show_sizes")
        show_sizes = size_option["value"]
        # None: being counted in the background. Turned off, nothing is read from the disks for it.
        sizes = folder_sizes(directory) if show_sizes else {}
        writable, mounted, locked = can_write(directory), volumes.mounts(), on_read_only_mount(directory)
        read_mode = read_only()
        subtitle_exts = settings.subtitle_exts()
        items = []
        for path in directory.iterdir():
            if path.name == volumes.TRASH:
                continue
            try:
                st = path.stat()
                is_dir = path.is_dir()
                # What can_remove() says, plus whether potato could work here. A folder only has to
                # be off a read-only mount: folders inside it may differ, and the dialog says so.
                is_mount = is_dir and str(path) in mounted
                holds_volume = is_dir and not path.is_symlink() and volumes.has_volume(path, mounted)
                removable = writable and (not is_dir or path.is_symlink() or (not holds_volume and os.access(path, os.W_OK)))
                shrinkable = writable if not is_dir else not read_mode and not (on_read_only_mount(path) if is_mount else locked)
            except OSError:
                continue
            modified = datetime.fromtimestamp(st.st_mtime)
            rel = relative(path)
            mark = mark_for(rel, marks)
            subtitle = not is_dir and path.suffix.lower() in subtitle_exts
            kind = "folder" if is_dir else kind_of(path)
            items.append({
                "name": path.name,
                "rel": rel,
                "hidden": path.name.startswith("."),
                "deleted": mark is not None,
                "own_mark": rel in marks,
                "purge_at": mark["next_try"] if mark else 0,
                "mark_error": (mark["last_error"] or "") if mark else "",
                "is_dir": is_dir,
                "removable": removable,
                "shrinkable": shrinkable,
                "mounted": "self" if is_mount else "inside" if holds_volume else "",
                "kind": "text" if subtitle and kind == "file" else kind,
                "viewable": not is_dir and maybe_text(path, subtitle_exts),
                "subtitle": subtitle_suffix(path.name) if subtitle else "",
                "size": (sizes or {}).get(rel, 0) if is_dir else st.st_size,
                "size_h": (human_size(sizes[rel]) if sizes and rel in sizes else "") if is_dir else human_size(st.st_size),
                "mtime": int(st.st_mtime),
                "mtime_iso": modified.isoformat(timespec="minutes"),
                "mtime_text": modified.strftime("%b %d, %Y %H:%M"),
            })
        items.sort(key=lambda i: (not i["is_dir"], i["name"].lower()))
        detect_on = settings.get("detect")
        checks = detect.active()
        found = detect_flags(rel_path, checks)
        if detect_on:
            db.set_detect_focus(rel_path)  # detect.py looks here first
        for item in items:
            item["flags"] = found.flags.get(item["rel"], [])
            item["flag_inside"] = item["rel"] in found.inside
            item["checked"] = found.checked.get(item["rel"], [])
            item["checked_inside"] = item["rel"] in found.checked_inside
        shrinks = db.shrinks_view(1)
        return render_template("index.html", root=str(ROOT), rel_path=rel_path, breadcrumbs=breadcrumbs,
                               skip_home=skip_home is not None,
                               items=items, folder_mark=folder_mark, delay_text=delay_text(),
                               ask_delete=not settings.get("delete_unasked"),
                               writable=writable, trash_count=len(marks), any_deleted=any(i["deleted"] for i in items),
                               read_only=read_only(), options=options, sizes_ready=sizes is not None,
                               show_sizes=show_sizes, sizes_locked=size_option["source"] == "env",
                               sizes_sort=settings.get("sizes_sort"), tap_to_type=settings.get("tap_to_type"),
                               detect_on=detect_on, detect_checks=bool(checks),
                               detect_locked=next(o for o in options if o["option"].key == "detect")["source"] == "env",
                               jobs_active=any(j["status"] in db.JOB_ACTIVE for j in db.jobs_view(0)),
                               presets=presets_view(), cpu_count=len(settings.AVAILABLE_CPUS),
                               custom_checks=checks_view(), check_kinds=detect.CUSTOM_KINDS,
                               video_exts=sorted(e[1:] for e in media.VIDEO_EXTS),
                               hw_status=hardware.describe(hardware.load()),
                               potato_on=settings.get("shrink_on"),
                               potato_locked=next(o for o in options if o["option"].key == "shrink_on")["source"] == "env",
                               potato_active=any(s["status"] in db.SHRINK_ACTIVE for s in shrinks))
    except (ValueError, OSError):
        flash("That folder doesn't exist.", "error")
        return redirect(url_for("index"))


# Uploads arrive in the work folder, or in the folder they're for when there isn't one, and are then
# saved under their own name. Their full size is known up front, so one that won't fit is refused.
UPLOAD_MARGIN = 2 * 1024**3
uploading: dict[object, int] = {}   # uploads under way -> bytes
uploading_lock = threading.Lock()


def upload_folder(rel: str) -> Path:
    directory = safe_path(rel)
    if not directory.is_dir() or not can_write(directory):
        raise ValueError("Files can't be added to this folder.")
    return directory


def upload_spool(directory: Path, size: int) -> Path:
    """Where an upload of size bytes should arrive, or ValueError if it doesn't fit."""
    spool = directory if media.work_ready() else media.WORK
    with uploading_lock:
        size += sum(uploading.values()) + UPLOAD_MARGIN
    both = spool == directory or os.stat(spool).st_dev == os.stat(directory).st_dev
    for place in {spool, directory}:
        if shutil.disk_usage(place).free < (2 * size if both else size):
            raise ValueError("There isn't enough room for this upload"
                             + (" in the work folder." if place == media.WORK else "."))
    return spool


@app.route("/upload/check")
def upload_check():
    """Whether an upload of size bytes into path would be taken, asked before sending it."""
    try:
        size = whole_number(request.args.get("size"))
        if size is None:
            raise ValueError("Unknown size.")
        upload_spool(upload_folder(request.args.get("path", "")), size)
        return jsonify(ok=True)
    except (ValueError, OSError) as exc:
        return jsonify(ok=False, error=str(exc) if isinstance(exc, ValueError) else "Upload failed.")


@app.route("/upload", methods=["POST"])
def upload():
    """Save uploaded files in path, which is in the address so it's known before the files are read."""
    folder = request.args.get("path", "")
    saved, ticket = 0, object()
    g.spooled = []
    try:
        directory = upload_folder(folder)
        size = request.content_length
        if size is None:
            raise ValueError("Unknown size.")
        g.spool = upload_spool(directory, size)
        with uploading_lock:
            uploading[ticket] = size
        request.max_content_length = size + 1  # reading up to the limit counts as going over it
        for upload in request.files.getlist("files"):
            name = Path(upload.filename or "").name
            if name and name not in (".", ".."):
                save_new(upload, directory, name)
                saved += 1
        if not saved:
            raise ValueError("No files")
        note(f"uploaded {saved} file{'' if saved == 1 else 's'} to {folder_arg(directory) or 'Home'}")
        flash(f"Uploaded {saved} file{'' if saved == 1 else 's'}.", "success")
        ok = True
    except (ValueError, OSError):
        flash("Upload failed.", "error")
        ok = False
    finally:
        for file in g.spooled:  # at once, also when the upload broke off: it frees the space
            file.close()
        with uploading_lock:
            uploading.pop(ticket, None)
    if wants_json():
        return jsonify(ok=ok, saved=saved), (200 if ok else 400)
    return redirect(url_for("index", path=folder))


@app.route("/mkdir", methods=["POST"])
def mkdir():
    folder = request.form.get("path", "")
    try:
        parent = safe_path(folder)
        if not can_write(parent):
            raise ValueError("Not a writable folder")
        name = Path(request.form.get("name", "").strip()).name
        if not name or name in (".", "..", volumes.TRASH):
            raise ValueError("Invalid name")
        (parent / name).mkdir()
        note(f"created folder: {relative(parent / name)}")
        flash(f"Created folder “{name}”.", "success")
    except FileExistsError:
        flash("A file or folder with that name already exists.", "error")
    except (ValueError, OSError):
        flash("Could not create folder.", "error")
    return redirect(url_for("index", path=folder))


def sentence(text: str) -> str:
    """An error from a check, as a sentence for the page."""
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "?", "!")) else text + "."


def new_name(raw: str) -> str:
    """A name typed for renaming, or ValueError. Spaces at either end are dropped."""
    name = raw.strip()
    if not name:
        raise ValueError("Type a name.")
    if name in (".", "..") or "/" in name or any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError("Names can't be “.” or “..”, or contain “/” or control characters.")
    if name == volumes.TRASH:
        raise ValueError("That's the name of potato's own trash folder.")
    if len(name.encode()) > 255:
        raise ValueError("That name is too long.")
    return name


RENAME_WAIT = 10  # seconds to wait for the worker


@app.route("/rename", methods=["POST"])
def rename_item():
    """Rename an item (path) to name, in the same folder. worker.py does it; this waits for the outcome,
    so the page can show it at once. When another file has the name already, "taken" says so: for
    Rename like…, the page then offers to delete the item instead (never the other file)."""
    if read_only():
        return jsonify(ok=False, error=READ_ONLY_MESSAGE), 409
    try:
        parent, path = item_at(request.form.get("path", ""))
        rel = relative(path)
        name = new_name(request.form.get("name", ""))
        if name == path.name:
            raise ValueError("That's already its name.")
        marks = db.active_marks()
        if mark_for(rel, marks):
            raise ValueError("It's in the trash. Restore it first.")
        if not can_remove(path):
            raise ValueError("It's read-only or has a mounted volume inside, so it can't be renamed.")
        dest = parent / name
        # A change of capitals only, on a disk that ignores them, finds the item itself: fine.
        if (dest.exists() or dest.is_symlink()) and not os.path.samestat(path.lstat(), dest.lstat()):
            if mark_for(relative(dest), marks):  # on its way out, so never a reason to delete this one too
                raise ValueError(f"“{name}” is in the trash, so its name is still taken. Restore it, or delete it now from the trash.")
            return jsonify(ok=False, error=f"There's already something called “{name}” here.",
                           taken=dest.is_file() and not dest.is_symlink()), 400
        busy = db.in_use(rel)
        if busy:
            raise ValueError(busy)
    except (ValueError, OSError) as exc:
        return jsonify(ok=False, error=sentence(str(exc)) if isinstance(exc, ValueError) else "Couldn't rename it."), 400
    job_id = db.add_rename(rel, relative(dest), path.is_dir() and not path.is_symlink())
    note(f"rename requested: {rel} → {name}")
    deadline = time.monotonic() + RENAME_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.2)
        row = db.job(job_id)
        if row["status"] == "done":
            return jsonify(ok=True, message=f"Renamed to “{name}”.")
        if row["status"] == "failed":
            return jsonify(ok=False, error=row["note"]), 409
    db.cancel_job(job_id)  # one the worker never picked up is dropped, not done some time later
    if db.job(job_id)["status"] == "cancelled":
        return jsonify(ok=False, error="The worker didn't answer, so nothing was renamed. Check the Log."), 503
    return jsonify(ok=True, message="The rename is taking longer than usual. Reload in a moment to see it.")


TRASH_WAIT = 3  # seconds to wait for the worker to move deleted items; they're hidden from the start anyway


@app.route("/delete", methods=["POST"])
def delete():
    """Mark one or more items (path, repeated) for deletion. Only worker.py touches them: it moves them to
    the trash folder at once, and removes them after the delay."""
    paths = request.form.getlist("path")
    back, marked, rels, failed, blocked = "", [], [], 0, 0
    if read_only():
        flash(READ_ONLY_MESSAGE, "error")
        return redirect(url_for("index", path=posixpath.dirname(paths[0]) if paths else ""))
    delay = settings.delete_delay()
    for rel_in in paths:
        try:
            parent, path = item_at(rel_in)
            back = folder_arg(parent)
            if not can_remove(path):
                blocked += 1
                continue
            st = path.stat() if path.exists() else path.lstat()
            db.mark(relative(path), path.is_dir() and not path.is_symlink(), st.st_size, int(st.st_mtime), delay)
            note(f"marked for deletion in {delay_text()}: {relative(path)}")
            marked.append(path.name)
            rels.append(relative(path))
        except (ValueError, OSError):
            failed += 1
    deadline = time.monotonic() + TRASH_WAIT
    while rels and time.monotonic() < deadline and db.being_moved(rels):
        time.sleep(0.1)
    if marked:
        what = f"“{marked[0]}”" if len(marked) == 1 else f"{len(marked)} items"
        flash(f"{what} will be deleted in {delay_text()}. Until then you can restore "
              f"{'it' if len(marked) == 1 else 'them'} from the trash.", "success")
    if blocked:
        flash("That item is read-only or has a mounted volume inside, so it can't be deleted." if len(paths) == 1
              else f"{blocked} of the items are read-only or have a mounted volume inside, so they can't be deleted.", "error")
    if failed or not paths:
        flash("Could not delete that item." if len(paths) <= 1 else f"Could not delete {failed} of the items.", "error")
    return redirect(url_for("index", path=back))


def put_back(row) -> tuple[bool, str]:
    """Ask the worker to put an item in the trash folder back where it was, and wait for the outcome."""
    name = posixpath.basename(row["origin"])
    job_id = db.add_restore(row)
    note(f"restore requested: {row['origin']}")
    deadline = time.monotonic() + RENAME_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.1)
        job = db.job(job_id)
        if job["status"] == "done":
            new = posixpath.basename(job["dest"] or row["origin"])
            return True, f"Restored “{name}”" + ("." if new == name else f" as “{new}”, because its name was taken.")
        if job["status"] == "failed":
            return False, job["note"]
    db.cancel_job(job_id)
    if db.job(job_id)["status"] == "cancelled":
        return False, "The worker didn't answer, so nothing was restored. Check the Log."
    return True, "The restore is taking longer than usual. Reload in a moment to see it."


@app.route("/restore", methods=["POST"])
def restore():
    """Take an item (path) out of the trash: the worker moves it back, or, if it's still where it was, it's unmarked."""
    rel = request.form.get("path", "")
    back = posixpath.dirname(rel)
    marks = db.active_marks()
    parent = posixpath.dirname(rel)
    while parent and parent not in marks:
        parent = posixpath.dirname(parent)
    if db.unmark(rel):
        note(f"restored: {rel}")
        ok, message = True, f"Restored “{posixpath.basename(rel)}”."
    elif row := db.trashed(rel):
        ok, message = put_back(row)
    elif parent:
        ok, message = False, f"It's inside “{parent}”, which is marked for deletion. Restore that folder instead."
    else:
        ok, message = False, "Could not restore that item. The cleanup worker may already be removing it."
    if wants_json():
        return jsonify(ok=ok, message=message), (200 if ok else 409)
    flash(message, "success" if ok else "error")
    return redirect(url_for("index", path=back))


@app.route("/trash")
def trash():
    """What's waiting for the cleanup worker, for the trash list."""
    items = []
    for row in db.queue():
        rel, was = row["rel"], row["origin"] or row["rel"]
        items.append({
            "rel": rel,
            "name": posixpath.basename(was),
            "folder": posixpath.dirname(was),
            "is_dir": bool(row["is_dir"]),
            "size_h": "" if row["is_dir"] else human_size(row["size"]),
            "status": row["status"],
            "next_try": row["next_try"],
            "attempts": row["attempts"],
            "error": row["last_error"] or "",
        })
    return jsonify(ok=True, now=int(time.time()), items=items)


@app.route("/trash/now", methods=["POST"])
def delete_now():
    """Make one marked item (path) or all of them (all=1) due now. worker.py deletes them."""
    if read_only():
        return jsonify(ok=False, error=READ_ONLY_MESSAGE), 409
    if request.form.get("all") == "1":
        count = db.expedite()
        note(f"delete now: everything ({count} item{'' if count == 1 else 's'})")
    else:
        rel = request.form.get("path", "")
        count = db.expedite(rel)
        note(f"delete now: {rel}" if count else f"delete now: nothing to do for {rel}")
    return jsonify(ok=count > 0, count=count), (200 if count else 409)


@app.route("/folders")
def folders():
    """A folder and its subfolders, for choosing where to copy or move to."""
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        directory = ROOT
    marks = db.active_marks()
    rel = folder_arg(directory)
    if mark_for(rel, marks):
        directory, rel = ROOT, ""
    skip_home = only_folder()
    if skip_home and not rel:
        directory, rel = ROOT / skip_home, skip_home
    subfolders = []
    try:
        for path in directory.iterdir():
            try:
                if not path.is_dir():
                    continue
            except OSError:
                continue
            sub = relative(path)
            if path.name != volumes.TRASH and not mark_for(sub, marks):
                subfolders.append({"name": path.name, "path": sub, "hidden": path.name.startswith(".")})
    except OSError:
        pass
    subfolders.sort(key=lambda f: f["name"].lower())
    parts = Path(rel).parts if rel else ()
    crumbs = ([] if skip_home else [{"name": "Home", "path": ""}]) + [{"name": p, "path": "/".join(parts[:i + 1])} for i, p in enumerate(parts)]
    return jsonify(ok=True, path=rel, crumbs=crumbs, folders=subfolders, writable=can_write(directory))


# Folder sizes. Opening a folder queues a count of its subfolders on a background thread; the page
# asks /sizes until it's ready, then offers sorting by Largest. One count at a time, newest folder
# first. Every folder a count walks through is remembered, so going deeper is instant. A size is
# kept for SIZE_TTL seconds, or until a delete, restore, copy or move changes db.data_version.
SIZE_TTL = 600
size_cache: dict[str, tuple[float, tuple, int]] = {}  # folder rel -> (counted at, data version, bytes)
size_queue: list[str] = []                             # folders to count, newest last
size_cond = threading.Condition()
size_thread: threading.Thread | None = None
size_stop = threading.Event()                           # set when Show sizes is turned off


class CountingStopped(Exception):
    """Show sizes was turned off in the middle of a count."""


def subfolders(directory: Path) -> list[Path]:
    """Real folders inside directory (links to folders are left out: their size isn't theirs)."""
    found = []
    try:
        for path in directory.iterdir():
            try:
                if path.name != volumes.TRASH and not path.is_symlink() and path.is_dir():
                    found.append(path)
            except OSError:
                continue
    except OSError:
        pass
    return found


def cached_size(rel: str, version: tuple, now: float) -> int | None:
    entry = size_cache.get(rel)
    return entry[2] if entry and entry[1] == version and now - entry[0] < SIZE_TTL else None


def count_tree(path: Path, marks: dict, version: tuple, now: float) -> int:
    """Bytes in a folder and everything below it, leaving out items marked for deletion.
    Links are not followed. Remembers the size of every folder on the way."""
    if size_stop.is_set():
        raise CountingStopped
    rel = relative(path)
    known = cached_size(rel, version, now)
    if known is not None:
        return known
    total = 0
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    child = Path(entry.path)
                    if entry.name == volumes.TRASH or marks and relative(child) in marks:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += count_tree(child, marks, version, now)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        pass
    size_cache[rel] = (now, version, total)
    return total


def size_counter() -> None:
    while True:
        with size_cond:
            while not size_queue:
                size_cond.wait()
            rel = size_queue.pop()  # the folder opened most recently
        try:
            directory = safe_path(rel)
            version, marks, now = db.data_version(), db.active_marks(), time.time()
            if len(size_cache) > 50000:
                size_cache.clear()
            for path in subfolders(directory):
                count_tree(path, marks, version, now)
        except CountingStopped:
            pass
        except Exception as exc:  # keep counting other folders
            note(f"could not count folder sizes in {rel or 'Home'}: {exc!r}")


def folder_sizes(directory: Path) -> dict[str, int] | None:
    """Sizes of the folders in directory if they're all counted; otherwise queue a count and return None."""
    global size_thread
    version, now = db.data_version(), time.time()
    sizes = {}
    for path in subfolders(directory):
        rel = relative(path)
        known = cached_size(rel, version, now)
        if known is None:
            break
        sizes[rel] = known
    else:
        return sizes
    with size_cond:
        size_stop.clear()
        rel = folder_arg(directory)
        if rel in size_queue:
            size_queue.remove(rel)
        size_queue.append(rel)
        if size_thread is None:
            size_thread = threading.Thread(target=size_counter, daemon=True)
            size_thread.start()
        size_cond.notify()
    return None


def stop_counting() -> None:
    """Show sizes was turned off: leave the disks alone, even in the middle of a count."""
    with size_cond:
        size_queue.clear()
        size_stop.set()


def read_start(path: Path) -> tuple[bytes, bool]:
    """The start of a file, up to VIEW_MAX bytes, and whether some was left out."""
    with open(path, "rb") as f:
        data = f.read(VIEW_MAX + 1)
    return data[:VIEW_MAX], len(data) > VIEW_MAX


def read_text(path: Path) -> tuple[str, bool]:
    """The start of a text file as text, and whether some was left out. ValueError if it isn't text."""
    data, cut = read_start(path)
    return texts.decode(data, path.suffix, cut)[0], cut


def is_subtitle(path: Path) -> bool:
    """Whether the viewer shows a file line by line, to search and edit. Markdown stays formatted."""
    return path.suffix.lower() in settings.subtitle_exts() and path.suffix.lower() != ".md"


def why_not_editable(path: Path, data: bytes, cut: bool) -> str | None:
    """Why a subtitle file can't be edited now, or None."""
    if read_only():
        return READ_ONLY_MESSAGE
    if mark_for(relative(path), db.active_marks()):
        return "It's in the trash. Restore it first."
    if not can_remove(path):
        return "This file is read-only."
    if cut:
        return "This file is too long to edit here."
    if not texts.editable(data, path.suffix):
        return "This file has characters potato can't read, so it can't be edited here."
    return None


def text_file(rel_in: str) -> Path:
    """The file at rel_in if it may be text; ValueError if it can't be."""
    path = safe_path(rel_in)
    subtitle_exts = settings.subtitle_exts()
    # Both names count: rel_in can be a link to a file of another kind.
    if not (path.is_file() and maybe_text(path, subtitle_exts) and maybe_text(Path(rel_in), subtitle_exts)):
        raise ValueError("Only text files can be shown")
    return path


@app.route("/view/check")
def view_check():
    """Whether a file is text, asked when it's tapped: only then does the page open it."""
    try:
        read_text(text_file(request.args.get("path", "")))
        return jsonify(ok=True, text=True)
    except (ValueError, OSError):
        return jsonify(ok=True, text=False)


def md_link(self, tokens, idx, options, env):
    """Links in Markdown: web links open in a new tab; links to files that may be text open
    them in potato; other links to files on the server do nothing, as potato doesn't serve files."""
    token = tokens[idx]
    href = token.attrGet("href") or ""
    if urlsplit(href).scheme:
        token.attrSet("target", "_blank")
        token.attrSet("rel", "noopener noreferrer")
    elif not href.startswith("#"):
        parts = urlsplit(href)
        target = posixpath.normpath(posixpath.join(env["folder"], unquote(parts.path)))
        try:
            ok = not href.startswith("/") and maybe_text(Path(target), env["subtitle_exts"]) and safe_path(target).is_file()
        except (ValueError, OSError):
            ok = False
        if ok:
            token.attrSet("href", url_for("view", path=target) + (f"#{parts.fragment}" if parts.fragment else ""))
        else:
            token.attrs.pop("href", None)
            token.attrSet("title", "Potato only opens text files")
    return self.renderToken(tokens, idx, options, env)


def md_image(self, tokens, idx, options, env):
    """Images aren't shown (potato doesn't serve files, and pages may only load potato's own images):
    their description stands in."""
    alt = self.renderInlineAsText(tokens[idx].children or [], options, env)
    return f'<span class="img-alt">{escapeHtml("Picture" + (": " + alt if alt else ""))}</span>'


# CommonMark plus tables and strikethrough. html=False: HTML in a file is shown as text, never run.
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
MARKDOWN.add_render_rule("link_open", md_link)
MARKDOWN.add_render_rule("image", md_image)


@app.route("/view")
def view():
    """Show a text file as a page: Markdown formatted, the others as they are."""
    rel_in = request.args.get("path", "")
    try:
        path = text_file(rel_in)
        st = path.stat()
        data, cut = read_start(path)
        text = texts.decode(data, path.suffix, cut)[0]
        subtitle = is_subtitle(path)
        locked = why_not_editable(path, data, cut) if subtitle else None
    except (ValueError, OSError):
        flash("That file can't be shown.", "error")
        return redirect(url_for("index", path=posixpath.dirname(rel_in)))
    folder = folder_arg(path.parent)
    markdown = path.suffix.lower() == ".md"
    modified = datetime.fromtimestamp(st.st_mtime)
    return render_template("view.html", name=path.name, folder=folder, folder_name=Path(folder).name or "Files",
                           lines=texts.lines(text) if subtitle else None, rel=relative(path), version=texts.version(data),
                           locked=locked, tap_to_type=settings.get("tap_to_type"),
                           markdown=markdown, text=text, cut=cut, cut_h=human_size(VIEW_MAX), size_h=human_size(st.st_size),
                           mtime_text=modified.strftime("%b %d, %Y %H:%M"), mtime_iso=modified.isoformat(timespec="minutes"),
                           body=Markup(MARKDOWN.render(text, {"folder": folder, "subtitle_exts": settings.subtitle_exts()})) if markdown else None)


EDIT_WAIT = 10  # seconds to wait for the worker


@app.route("/view/edit", methods=["POST"])
def edit_lines():
    """Change lines of a subtitle file. The page sends the version it has and the lines that change;
    worker.py writes them, and this waits for the outcome."""
    asked = request.get_json(silent=True)
    try:
        if not isinstance(asked, dict) or not isinstance(asked.get("path"), str):
            raise ValueError("Couldn't save that. Reload the page and try again.")
        path = text_file(asked["path"])
        if not is_subtitle(path):
            raise ValueError("Only subtitle files can be edited.")
        data, cut = read_start(path)
        problem = why_not_editable(path, data, cut) or db.in_use(relative(path))
        if problem:
            raise ValueError(problem)
        if texts.version(data) != asked.get("version"):
            raise ValueError(texts.CHANGED)
        if len(texts.edit(data, path.suffix, asked.get("changes"))) > VIEW_MAX:
            raise ValueError("That would make the file too long to edit here.")
    except (ValueError, OSError) as exc:
        return jsonify(ok=False, error=sentence(str(exc)) if isinstance(exc, ValueError) else "Couldn't read the file."), 409
    job_id = db.add_edit(relative(path), asked["version"], asked["changes"])
    deadline = time.monotonic() + EDIT_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.05)
        row = db.job(job_id)
        if row["status"] == "done":
            return jsonify(ok=True, version=row["data"])
        if row["status"] == "failed":
            return jsonify(ok=False, error=sentence(row["note"])), 409
    db.cancel_job(job_id)  # one the worker never picked up is dropped, not done some time later
    return jsonify(ok=False, error="The worker didn't answer, so nothing was saved. Check the Log." if db.job(job_id)["status"] == "cancelled"
                   else "Saving is taking longer than usual. Reload the page in a moment to see it."), 503


@app.route("/video-info")
def video_info():
    """A video's format and technical details, for the bottom of its action sheet."""
    try:
        path = safe_path(request.args.get("path", ""))
        if not path.is_file() or not media.is_video(path):
            raise ValueError("Not a video")
        return jsonify(ok=True, specs=media.specs(media.probe(path, timeout=30), path))
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return jsonify(ok=False, error="Couldn't read this video's details."), 400


class Flags(NamedTuple):
    flags: dict[str, list[str]]      # the problems with items in the folder: {item: [messages]}
    inside: set[str]                 # its subfolders with a problem somewhere inside
    checked: dict[str, list[str]]    # the same two, for problems marked as checked
    checked_inside: set[str]


def detect_flags(rel_path: str, checks: dict[str, detect.Check]) -> Flags:
    """Detect mode's findings for a folder, for the checks that are on. Items in the trash don't count,
    also before detect.py has looked at their folder again."""
    marks = db.active_marks()
    found = Flags({}, set(), {}, set())
    order = {cid: i for i, cid in enumerate(checks)}
    for row in sorted(db.detect_findings(rel_path, list(checks)), key=lambda r: order[r["check_id"]]):
        if mark_for(row["rel"], marks):
            continue
        rest = row["rel"][len(rel_path) + 1:] if rel_path else row["rel"]
        top, deeper, _ = rest.partition("/")
        item = f"{rel_path}/{top}" if rel_path else top
        if deeper:
            (found.checked_inside if row["checked"] else found.inside).add(item)
        else:
            (found.checked if row["checked"] else found.flags).setdefault(item, []).append(
                checks[row["check_id"]].says(row["detail"]))
    return found


@app.route("/detect")
def detect_state():
    """What detect mode has found in a folder so far; the page asks now and then while it's open."""
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        return jsonify(ok=False, error="That folder doesn't exist."), 400
    if not settings.get("detect"):
        return jsonify(ok=True, on=False)
    found = detect_flags(folder_arg(directory), detect.active())
    return jsonify(ok=True, on=True, flags=found.flags, inside=sorted(found.inside),
                   checked=found.checked, checked_inside=sorted(found.checked_inside))


@app.route("/detect/checked", methods=["POST"])
def mark_checked():
    """Mark what detect mode found about an item, or about everything inside a folder, as checked, so it's
    no longer yellow (on=1), or take that back (on=0). Nothing on disk changes, so read-only mode allows it."""
    on, inside = request.form.get("on") == "1", request.form.get("inside") == "1"
    try:
        parent, path = item_at(request.form.get("path", ""))
    except (ValueError, OSError):
        return jsonify(ok=False, error="It's no longer there. Reload the page."), 404
    rel = relative(parent / path.name)
    count = db.set_checked(rel, list(detect.active()), inside, on)
    if count:
        what = f"{count} item{'' if count == 1 else 's'} inside {rel}" if inside else rel
        note(f"detect: {'marked as checked' if on else 'no longer marked as checked'}: {what}")
    return jsonify(ok=True, count=count)


@app.route("/sizes")
def sizes():
    """Sizes of the folders in a folder, keyed by relative path, once they're counted."""
    try:
        directory = safe_path(request.args.get("path", ""))
        if not directory.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        return jsonify(ok=False, error="That folder doesn't exist."), 400
    if not settings.get("show_sizes"):
        return jsonify(ok=True, ready=False, off=True, sizes={})
    result = folder_sizes(directory)
    return jsonify(ok=True, ready=result is not None, sizes=result or {})


REPLACED_SHOWN = 100  # files listed before asking; the rest are counted


@app.route("/transfer", methods=["POST"])
def transfer():
    """Queue copies or moves (kind) of the items (path, repeated) into dest. worker.py does them.
    If dest has items with the same names, nothing is queued: the answer has the files that would be
    replaced, the folders that would merge and a token. Sending the token back (confirm) says the user
    agreed to exactly that; if it changed meanwhile, the page asks again."""
    kind = request.form.get("kind")
    if kind not in ("copy", "move"):
        return jsonify(ok=False, error="Unknown action."), 400
    try:
        dest = safe_path(request.form.get("dest", ""))
        if not dest.is_dir():
            raise ValueError("Not a folder")
    except (ValueError, OSError):
        return jsonify(ok=False, error="That folder doesn't exist."), 400
    dest_rel = folder_arg(dest)
    marks = db.active_marks()
    if mark_for(dest_rel, marks):
        return jsonify(ok=False, error="That folder is marked for deletion."), 400
    if read_only():
        return jsonify(ok=False, error=READ_ONLY_MESSAGE), 409
    if not can_write(dest):
        return jsonify(ok=False, error="Files can't be added to that folder."), 400
    items, problems, replace = [], [], set()
    replaced, merged, shrinking = [], [], db.shrinking()
    for rel_in in request.form.getlist("path"):
        try:
            parent, path = item_at(rel_in)
            rel = relative(path)
            if mark_for(rel, marks):
                raise ValueError("it's marked for deletion")
            is_dir = path.is_dir() and not path.is_symlink()
            if is_dir and (dest == path.resolve() or path.resolve() in dest.parents):
                raise ValueError("a folder can't go inside itself")
            if kind == "move":
                if parent == dest:
                    raise ValueError("it's already in that folder")
                if not can_remove(path):
                    raise ValueError("it's read-only or has a mounted volume inside, so it can't be moved")
            there = dest / path.name
            # Not a conflict: itself or the folder it's in (it gets a number), or something already deleted.
            if ((there.exists() or there.is_symlink()) and there != path and there not in path.parents
                    and not mark_for(relative(there), marks) and path.name not in {posixpath.basename(r) for r in replace}):
                if not can_remove(there):
                    raise ValueError("the one that's already there is read-only or has a mounted volume inside, so it can't be changed")
                found = [relative(p) for p in merging.replaced(path, there, lambda p: mark_for(relative(p), marks) is not None)]
                busy = next((f"“{posixpath.basename(r)}” there is being shrunk. Try again once that's done" for r in found
                             if r in shrinking), None) or db.in_use(relative(there), shrinks=False)
                if busy:
                    raise ValueError(f"the one that's already there can't be changed now: {busy}")
                replaced += [r[len(dest_rel) + 1:] if dest_rel else r for r in found]
                if is_dir:
                    merged.append(path.name)
                replace.add(rel)
            items.append((rel, is_dir))
        except (ValueError, OSError) as exc:
            problems.append(f"“{posixpath.basename(rel_in)}”: {exc}")
    token = hashlib.sha256(json.dumps([dest_rel, replaced, merged]).encode()).hexdigest()
    if replace and request.form.get("confirm") != token:
        return jsonify(ok=False, confirm=token, replaced=replaced[:REPLACED_SHOWN], replaced_count=len(replaced),
                       merged=merged, count=len(items)), 409
    if items:
        db.add_jobs(kind, items, dest_rel, replace)
        note(f"queued {kind} to {dest_rel or 'Home'}: {', '.join(rel for rel, _ in items)}"
             + (f"; replacing {len(replaced)} and merging {len(merged)}" if replace else ""))
    return jsonify(ok=bool(items), count=len(items), problems=problems,
                   error=None if items else "Nothing could be " + ("copied." if kind == "copy" else "moved.")), \
        (200 if items else 400)


# ---- Potato: shrinking videos (worker.py does the work, one video at a time) ----

def videos_in(path: Path, marks: dict) -> list[tuple[str, int]]:
    """(relative path, size) of a video file, or of every video in a folder and below.
    Leaves out hidden items, links and anything in the trash."""
    if path.is_symlink():
        return []
    if path.is_file():
        return [(relative(path), path.stat().st_size)] if media.is_video(path) else []
    found = []
    for dirpath, dirnames, filenames in os.walk(path):  # doesn't follow links
        base = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not (base / d).is_symlink()
                             and relative(base / d) not in marks)
        for name in sorted(filenames):
            file = base / name
            if name.startswith(".") or file.is_symlink() or not media.is_video(file):
                continue
            rel = relative(file)
            if rel in marks:
                continue
            try:
                found.append((rel, file.stat().st_size))
            except OSError:
                continue
    return found


def potato_selection() -> tuple[list[tuple[str, int]], int, str | None]:
    """Videos in the chosen items (path, repeated) that can be shrunk, how many can't be because
    their folder is read-only, and a reason nothing can be done at all (or None)."""
    problem = media.work_ready() or (READ_ONLY_MESSAGE if read_only() else None)
    marks = db.active_marks()
    videos, seen = [], set()
    for rel_in in request.values.getlist("path"):
        try:
            _, path = item_at(rel_in)
        except (ValueError, OSError):
            continue
        if mark_for(relative(path), marks):
            continue
        for rel, size in videos_in(path, marks):
            if rel not in seen:
                seen.add(rel)
                videos.append((rel, size))
    writable: dict[str, bool] = {}
    ok, blocked = [], 0
    for rel, size in videos:
        folder = posixpath.dirname(rel)
        if folder not in writable:
            writable[folder] = can_write(safe_path(folder))
        if writable[folder]:
            ok.append((rel, size))
        else:
            blocked += 1
    return ok, blocked, problem


@app.route("/potato/preview")
def potato_preview():
    """How many videos the chosen items hold, for the potato dialog."""
    videos, blocked, problem = potato_selection()
    total = sum(size for _, size in videos)
    return jsonify(ok=True, count=len(videos), size=total, size_h=human_size(total), blocked=blocked,
                   problem=problem, presets=presets_view(), preset=settings.get("shrink_preset"),
                   min_saving=settings.get("shrink_min_saving"))


@app.route("/potato", methods=["POST"])
def potato_start():
    """Queue the videos in the chosen items for shrinking with the dialog's preset and minimum saving."""
    preset = presets.find(request.form.get("preset", ""))
    if preset is None:
        return jsonify(ok=False, error="That preset is gone: pick another one."), 400
    try:
        min_saving = float(request.form.get("min_saving", ""))
    except ValueError:
        return jsonify(ok=False, error="Minimum saving: not a number."), 400
    if not 0 <= min_saving <= 90:
        return jsonify(ok=False, error="Minimum saving: use 0 to 90 %."), 400
    options = presets.job_options(preset, min_saving)
    videos, blocked, problem = potato_selection()
    if problem:
        return jsonify(ok=False, error=problem), 409
    if not videos:
        return jsonify(ok=False, error="There are no videos here that can be shrunk."
                       + (" Their folders are read-only." if blocked else "")), 400
    added = db.add_shrinks(videos, options)
    note(f"potato: queued {added} video{'' if added == 1 else 's'} ({presets.job_label(options)})"
         + (f"; {len(videos) - added} already queued" if added < len(videos) else ""))
    return jsonify(ok=True, count=added, already=len(videos) - added, blocked=blocked,
                   on=settings.get("shrink_on"))


@app.route("/potato/jobs")
def potato_jobs():
    """The potato queue: waiting and running videos, and the last finished ones."""
    items = [{
        "id": r["id"], "name": posixpath.basename(r["src"]), "folder": posixpath.dirname(r["src"]),
        "src": r["src"], "status": r["status"], "stage": r["stage"] or "", "progress": r["progress"],
        "speed": r["speed"] or "", "src_size": r["src_size"], "new_size": r["new_size"] or 0,
        "src_size_h": human_size(r["src_size"]), "new_size_h": human_size(r["new_size"]) if r["new_size"] else "",
        "options": presets.job_label(r["options"]), "note": r["note"] or "",
        "started_at": r["started_at"] or 0, "finished_at": r["finished_at"] or 0,
    } for r in db.shrinks_view()]
    return jsonify(ok=True, now=int(time.time()), items=items, work_problem=media.work_ready(),
                   savings=savings_text(), on=settings.get("shrink_on"),
                   waiting_for=None if settings.shrink_window_open() else settings.get("shrink_from"))


@app.route("/potato/cancel", methods=["POST"])
def potato_cancel():
    """Cancel one video (id) or the whole queue (all=1)."""
    if request.form.get("all") == "1":
        count = db.cancel_shrinks()
        note(f"potato: cancelled everything ({count})")
    else:
        shrink_id = whole_number(request.form.get("id"))
        count = db.cancel_shrinks(shrink_id) if shrink_id is not None else 0
        if count:
            note(f"potato: cancel requested for {shrink_id}")
    return jsonify(ok=count > 0, count=count), (200 if count else 409)


@app.route("/potato/clear", methods=["POST"])
def potato_clear():
    """Forget finished videos in the potato list."""
    return jsonify(ok=True, count=db.clear_shrinks())


def presets_view() -> list[dict]:
    """Every preset for the dialogs, with a short description."""
    return [{**p, "summary": presets.describe(p)} for p in presets.all_presets()]


@app.route("/presets", methods=["POST"])
def save_preset():
    """Add a preset (no id) or change one of your own (id)."""
    preset_id = request.form.get("id") or None
    try:
        name = " ".join(request.form.get("name", "").split())
        clash = next((p for p in presets.all_presets()
                      if p["name"].casefold() == name.casefold() and p["id"] != preset_id), None)
        if clash:
            raise ValueError(f"There's already a preset called “{clash['name']}”.")
        preset = presets.store(request.form, preset_id)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    note(f"potato preset {'changed' if preset_id else 'added'}: {preset['name']} ({presets.describe(preset)})")
    return jsonify(ok=True, id=preset["id"], presets=presets_view(), default=settings.get("shrink_preset"))


@app.route("/presets/delete", methods=["POST"])
def delete_preset():
    """Remove one of your own presets. If it was the default, the default goes back to the first one."""
    preset_id = request.form.get("id", "")
    was_default = settings.get("shrink_preset") == preset_id
    gone = presets.remove(preset_id)
    if not gone:
        return jsonify(ok=False, error="Built-in presets can't be removed."), 409
    if was_default and settings.BY_KEY["shrink_preset"].env not in os.environ:
        db.write_settings({"shrink_preset": presets.DEFAULT_ID})
    note(f"potato preset removed: {gone['name']}")
    return jsonify(ok=True, presets=presets_view(), default=settings.get("shrink_preset"))


# Your own checks for detect mode (Options → Detect).
MAX_CHECKS, MAX_PATTERNS, MAX_PATTERN = 30, 10, 100


def checks_view() -> list[dict]:
    return [{"id": r["id"], "name": r["name"], "kind": r["kind"], "kind_label": detect.CUSTOM_KINDS[r["kind"]],
             "pattern": r["pattern"], "enabled": bool(r["enabled"])}
            for r in db.custom_checks() if r["kind"] in detect.CUSTOM_KINDS]


def check_fields(form) -> tuple[str, str, str]:
    """A check's name, kind and patterns from the form, tidied, or ValueError."""
    name = " ".join(form.get("name", "").split())
    if not name or len(name) > 60 or any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError("Give the check a name of up to 60 characters.")
    kind = form.get("kind", "")
    if kind not in detect.CUSTOM_KINDS:
        raise ValueError("Pick what the check looks at.")
    pats = [" ".join(p.split()) for p in form.get("pattern", "").split(",") if p.strip()]
    if not pats:
        raise ValueError("Add a name pattern, like *.nfo.")
    if len(pats) > MAX_PATTERNS:
        raise ValueError(f"Use up to {MAX_PATTERNS} patterns.")
    for p in pats:
        if len(p) > MAX_PATTERN or "/" in p or any(unicodedata.category(c) == "Cc" for c in p):
            raise ValueError(f"“{p[:40]}” can't be used: patterns are names, without /, up to {MAX_PATTERN} characters.")
    return name, kind, ", ".join(pats)


@app.route("/checks", methods=["POST"])
def save_check():
    """Add one of your checks (no id) or change one (id)."""
    check_id = whole_number(request.form.get("id")) if request.form.get("id") else None
    if request.form.get("id") and check_id is None:
        return jsonify(ok=False, error="That check is gone. Reload the page."), 404
    try:
        name, kind, pattern = check_fields(request.form)
        if check_id is None and len(db.custom_checks()) >= MAX_CHECKS:
            raise ValueError(f"There can be up to {MAX_CHECKS} checks.")
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    saved = db.save_custom_check(check_id, name, kind, pattern, request.form.get("enabled", "1") == "1")
    if saved is None:
        return jsonify(ok=False, error="That check is gone. Reload the page."), 404
    note(f"detect check {'changed' if check_id else 'added'}: {name} ({detect.CUSTOM_KINDS[kind].lower()} {pattern})")
    return jsonify(ok=True, id=saved, checks=checks_view())


@app.route("/checks/switch", methods=["POST"])
def switch_check():
    check_id = whole_number(request.form.get("id"))
    if check_id is None or not db.set_custom_check(check_id, request.form.get("enabled") == "1"):
        return jsonify(ok=False, error="That check is gone. Reload the page."), 404
    return jsonify(ok=True, checks=checks_view())


@app.route("/checks/delete", methods=["POST"])
def delete_check():
    check_id = whole_number(request.form.get("id"))
    gone = next((c for c in checks_view() if c["id"] == check_id), None)
    if gone is None or not db.delete_custom_check(check_id):
        return jsonify(ok=False, error="That check is gone. Reload the page."), 404
    note(f"detect check removed: {gone['name']}")
    return jsonify(ok=True, checks=checks_view())


@app.route("/jobs")
def jobs():
    """Copy and move jobs that are waiting, under way, or finished in the last few minutes."""
    items = [{
        "id": j["id"], "kind": j["kind"], "name": posixpath.basename(j["src"]), "src": j["src"],
        "dest_dir": j["dest_dir"], "dest": j["dest"], "is_dir": bool(j["is_dir"]), "status": j["status"],
        "total": j["total_bytes"], "done": j["done_bytes"], "note": j["note"] or "",
    } for j in db.jobs_view()]
    return jsonify(ok=True, jobs=items)


@app.route("/jobs/cancel", methods=["POST"])
def cancel_job():
    job_id = whole_number(request.form.get("id"))
    ok = job_id is not None and db.cancel_job(job_id)
    if ok:
        note(f"cancel requested for job {job_id}")
    return jsonify(ok=ok), (200 if ok else 409)


@app.route("/options", methods=["POST"])
def save_options():
    """Save options from the Options dialog. Ones set by an environment variable can't change here."""
    values, problems = {}, []
    for entry in settings.current():
        option = entry["option"]
        if option.key not in request.form:
            continue  # not sent: unchanged
        raw = request.form[option.key]
        if entry["source"] == "env":
            continue  # greyed out in the dialog: the variable decides
        try:
            value = settings.parse(option, raw)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if value != entry["value"]:
            values[option.key] = settings.to_text(option, value)
    if problems:
        return jsonify(ok=False, error=" ".join(problems)), 400
    if values:
        db.write_settings(values)
        if "show_sizes" in values and not settings.get("show_sizes"):
            stop_counting()
        for key, value in values.items():
            option = settings.BY_KEY[key]
            note(f"option changed: {option.label} → {settings.shown(option, settings.parse(option, value))}")
    return jsonify(ok=True, changed=len(values))


LOG_SOURCES = ("worker", "web", "system")


@app.route("/log")
def log_page():
    return render_template("log.html")


@app.route("/log/data")
def log_data():
    """Log lines for the Log page, newest first. source: worker, web, system, or all."""
    source = request.args.get("source", "all")
    source = source if source in LOG_SOURCES else None
    limit = 200

    rows = db.read_log(source, before=whole_number(request.args.get("before")),
                       after=whole_number(request.args.get("after")), limit=limit)
    items = [{"id": r["id"], "ts": r["ts"], "source": r["source"], "level": r["level"], "line": r["line"]} for r in rows]
    return jsonify(ok=True, items=items, more=len(rows) == limit)


if __name__ == "__main__":
    # Local development only; the container serves the app with gunicorn (see run.py).
    app.run(host="0.0.0.0", port=5000)
