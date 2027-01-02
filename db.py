"""Shared SQLite store for items marked for deletion.

The web app only adds and removes marks here. worker.py is the only code that
deletes files or folders on disk.
"""
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("POTATO_DB", "/config/potato.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS marks (
    id INTEGER PRIMARY KEY,
    rel TEXT NOT NULL UNIQUE,        -- where it is now, relative to DATA_ROOT
    is_dir INTEGER NOT NULL,
    size INTEGER NOT NULL,           -- at marking time; the worker checks it again
    mtime INTEGER NOT NULL,          -- at marking time; the worker checks it again
    marked_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | moving | deleting | done | skipped
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    finished_at INTEGER,
    origin TEXT                      -- where it was before worker.py moved it to the trash folder (rel then
                                     -- points there); NULL: not moved yet; empty: waits where it is
);
-- Lines the web app and the worker printed, for the Log page (run.py saves them).
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    source TEXT NOT NULL,            -- worker | web | system
    level TEXT NOT NULL,             -- info | ok | warn | error
    line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_by_source ON log (source, id);
-- Copy, move, rename, restore and edit jobs. The web app queues them; worker.py carries them out.
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- copy | move | rename | restore | edit
    src TEXT NOT NULL,               -- item to copy or move, relative to DATA_ROOT (for a restore, in the trash)
    dest_dir TEXT NOT NULL,          -- folder to put it in
    dest TEXT,                       -- where it ended up (set by the worker; for a rename, the new path)
    is_dir INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | cancelling | done | failed | cancelled
    total_bytes INTEGER NOT NULL DEFAULT 0,
    done_bytes INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    finished_at INTEGER,
    note TEXT,                       -- how it went, or why it failed
    "replace" INTEGER NOT NULL DEFAULT 0,     -- 1: takes the place of a file with its name in dest_dir (that
                                     -- one goes to the trash), or merges with a folder
    data TEXT                        -- for an edit: the version to change and the changed lines, as JSON; once
                                     -- it's done, the new version
);
-- Options saved from the Options dialog (see settings.py).
-- Potato: videos to shrink. The web app queues them; worker.py does them one at a time.
CREATE TABLE IF NOT EXISTS shrinks (
    id INTEGER PRIMARY KEY,
    src TEXT NOT NULL,               -- video, relative to DATA_ROOT
    options TEXT NOT NULL,           -- JSON: codec, quality, height, audio, skip_same
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | running | cancelling | done | skipped | failed | cancelled
    stage TEXT,                      -- while running: copying | encoding | paused | checking | replacing
    progress REAL NOT NULL DEFAULT 0,          -- 0 to 1 within the stage
    speed TEXT,                      -- while encoding, e.g. "1.4x"
    src_size INTEGER NOT NULL DEFAULT 0,
    new_size INTEGER,
    dest TEXT,                       -- the new file, relative to DATA_ROOT
    old TEXT,                        -- where the original goes in the swap: the trash folder, or name.old
    temp TEXT,                       -- the new file's temporary name next to the original
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Devices that are signed in: a hash of the random value in each one's cookie.
CREATE TABLE IF NOT EXISTS sign_ins (
    id TEXT PRIMARY KEY,
    seen INTEGER NOT NULL            -- last used, to within an hour
);
-- Running totals that outlive the lists above: created_at, saved_bytes, shrunk_count.
CREATE TABLE IF NOT EXISTS stats (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
-- Detect mode (detect.py): the folders it has looked at, and what it found in them.
CREATE TABLE IF NOT EXISTS detect_folders (
    rel TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,       -- the folder's change time when it was listed
    checks TEXT NOT NULL,            -- the checks that ran then, like "partial,subtitles"
    dirs TEXT NOT NULL               -- its subfolders' names, as JSON
);
CREATE TABLE IF NOT EXISTS findings (
    rel TEXT NOT NULL,               -- the item that needs fixing
    check_id TEXT NOT NULL,
    folder TEXT NOT NULL,            -- the folder it is in
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (rel, check_id)
);
CREATE INDEX IF NOT EXISTS findings_folder ON findings (folder);
-- Videos without a subtitle file next to them, for the check that opens videos to look for subtitles
-- inside. What it saw stands until the file's size or time changes.
CREATE TABLE IF NOT EXISTS detect_videos (
    rel TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    state TEXT,                      -- NULL: not opened yet; yes, no, or error when it couldn't be read
    at INTEGER NOT NULL DEFAULT 0    -- when it was opened
);
CREATE INDEX IF NOT EXISTS detect_videos_folder ON detect_videos (folder);
CREATE INDEX IF NOT EXISTS detect_videos_state ON detect_videos (state);
-- Problems you marked as checked: detect mode no longer shows them on that item.
CREATE TABLE IF NOT EXISTS checked (
    rel TEXT NOT NULL,
    check_id TEXT NOT NULL,
    at INTEGER NOT NULL,
    PRIMARY KEY (rel, check_id)
);
-- Your own checks for detect mode (Options → Detect): see detect.CUSTOM_KINDS.
CREATE TABLE IF NOT EXISTS custom_checks (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,              -- files, folders, missing or misnamed
    pattern TEXT NOT NULL,           -- name patterns separated by commas, like *.nfo, *.txt
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
-- The folder last opened in potato while detect mode was on: detect.py looks there first.
CREATE TABLE IF NOT EXISTS detect_focus (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    rel TEXT NOT NULL,
    at REAL NOT NULL
);
"""
# Filled in once per database. For one made before the stats table existed, the start is the
# oldest time found in it, and the totals count the shrinks it still lists.
STATS_START = """
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'created_at', CAST(MIN(t) AS INTEGER) FROM (
        SELECT CAST(strftime('%s', 'now') AS INTEGER) AS t
        UNION ALL SELECT MIN(ts) FROM log UNION ALL SELECT MIN(marked_at) FROM marks
        UNION ALL SELECT MIN(created_at) FROM jobs UNION ALL SELECT MIN(created_at) FROM shrinks);
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'saved_bytes', COALESCE(SUM(MAX(src_size - new_size, 0)), 0) FROM shrinks
    WHERE status = 'done' AND new_size IS NOT NULL;
INSERT OR IGNORE INTO stats (key, value)
    SELECT 'shrunk_count', COUNT(*) FROM shrinks WHERE status = 'done';
"""
_started = False
LOG_KEEP_ROWS = 20000

ACTIVE = ("pending", "moving", "deleting")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    global _started
    conn.executescript(SCHEMA)
    if not _started:
        if "origin" not in [row["name"] for row in conn.execute("PRAGMA table_info(marks)")]:
            # From before the trash folder: what's in the trash already waits where it is, as it did.
            conn.executescript("ALTER TABLE marks ADD COLUMN origin TEXT; UPDATE marks SET origin = '';")
        if "replace" not in [row["name"] for row in conn.execute("PRAGMA table_info(jobs)")]:
            conn.executescript('ALTER TABLE jobs ADD COLUMN "replace" INTEGER NOT NULL DEFAULT 0;')
        if "data" not in [row["name"] for row in conn.execute("PRAGMA table_info(jobs)")]:
            conn.executescript("ALTER TABLE jobs ADD COLUMN data TEXT;")
        conn.executescript(STATS_START)
        _started = True
    return conn


def one_line(text: str) -> str:
    """Text for the log with line breaks and other control characters written out, so that an address
    or a file name can't pass for a line of its own."""
    return "".join(c if c.isprintable() or c == " " else repr(c)[1:-1] for c in text.replace("\u00a0", " "))


def add_sign_in(key: str) -> None:
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO sign_ins (id, seen) VALUES (?, ?)", (key, int(time.time())))


def sign_in_valid(key: str, max_age: float) -> bool:
    """Whether a device is still signed in: it hasn't signed out, and was used in the last max_age seconds."""
    now = int(time.time())
    with connect() as conn:
        row = conn.execute("SELECT seen FROM sign_ins WHERE id = ?", (key,)).fetchone()
        if row is None or now - row["seen"] > max_age:
            return False
        if now - row["seen"] > 3600:
            conn.execute("UPDATE sign_ins SET seen = ? WHERE id = ?", (now, key))
            conn.execute("DELETE FROM sign_ins WHERE seen < ?", (now - int(max_age),))
    return True


def end_sign_in(key: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sign_ins WHERE id = ?", (key,))


def count_shrink(conn: sqlite3.Connection, shrink_id: int) -> None:
    """Add a finished shrink's saving to the running totals, in the caller's transaction."""
    conn.execute("""UPDATE stats SET value = value + (SELECT MAX(src_size - COALESCE(new_size, src_size), 0)
                    FROM shrinks WHERE id = ?) WHERE key = 'saved_bytes'""", (shrink_id,))
    conn.execute("UPDATE stats SET value = value + 1 WHERE key = 'shrunk_count'")


def stats() -> dict[str, int]:
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM stats")}


def mark(rel: str, is_dir: bool, size: int, mtime: int, delay: int,
         conn: sqlite3.Connection | None = None, origin: str | None = None) -> None:
    """Mark an item for deletion in delay seconds (or re-mark one that was skipped or already handled).
    worker.py then moves it to the trash folder, unless origin says that's done (see the marks table).

    With conn, the mark joins that connection's transaction.
    """
    now = int(time.time())
    if conn is None:
        with connect() as own:
            return mark(rel, is_dir, size, mtime, delay, own, origin)
    conn.execute(
        """INSERT INTO marks (rel, is_dir, size, mtime, marked_at, status, next_try, origin)
           VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
           ON CONFLICT(rel) DO UPDATE SET is_dir=excluded.is_dir, size=excluded.size,
             mtime=excluded.mtime, marked_at=excluded.marked_at, status='pending', attempts=0,
             next_try=excluded.next_try, last_error=NULL, finished_at=NULL, origin=excluded.origin""",
        (rel, int(is_dir), size, mtime, now, now + delay, origin),
    )


def unmark(rel: str) -> bool:
    """Restore an item that's still where it was. Refused while the worker is moving or deleting it."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM marks WHERE rel = ? AND status = 'pending' AND COALESCE(origin, '') = ''", (rel,))
        return cur.rowcount > 0


def trashed(rel: str) -> sqlite3.Row | None:
    """The item in the trash folder at rel, or the last one that was moved there from rel."""
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM marks WHERE status = 'pending' AND origin != '' AND (rel = ? OR origin = ?) "
            "ORDER BY rel = ? DESC, id DESC LIMIT 1", (rel, rel, rel)).fetchone()


def to_move() -> list[sqlite3.Row]:
    """Marked items the worker hasn't moved to the trash folder yet."""
    with connect() as conn:
        return conn.execute("SELECT * FROM marks WHERE status = 'pending' AND origin IS NULL ORDER BY id").fetchall()


def being_moved(rels: list[str]) -> bool:
    """Whether any of these items just marked still waits to be moved to the trash folder."""
    with connect() as conn:
        return any(conn.execute("SELECT 1 FROM marks WHERE rel = ? AND origin IS NULL AND status IN ('pending', 'moving')",
                                (rel,)).fetchone() for rel in rels)


def potato_id() -> str:
    """This potato's own mark on what it puts in a trash folder, in case another one uses the same volume."""
    with connect() as conn:
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('potato_id', ?)", (secrets.token_hex(8),))
        return conn.execute("SELECT value FROM settings WHERE key = 'potato_id'").fetchone()["value"]


def active_marks() -> dict[str, sqlite3.Row]:
    """Marks the file manager should treat as deleted, keyed by relative path."""
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM marks WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE
        ).fetchall()
    return {row["rel"]: row for row in rows}


def queue() -> list[sqlite3.Row]:
    """Everything waiting for the worker, soonest first."""
    with connect() as conn:
        return conn.execute(
            f"SELECT * FROM marks WHERE status IN ({','.join('?' * len(ACTIVE))}) ORDER BY next_try, rel", ACTIVE
        ).fetchall()


def expedite(rel: str | None = None) -> int:
    """Make marked items due now (one, or all when rel is None). The worker still does the deleting."""
    now = int(time.time())
    with connect() as conn:
        if rel is None:
            cur = conn.execute("UPDATE marks SET next_try = ? WHERE status = 'pending'", (now,))
        else:
            cur = conn.execute("UPDATE marks SET next_try = ? WHERE status = 'pending' AND rel = ?", (now, rel))
        return cur.rowcount


def reschedule(delay: int) -> int:
    """Give items waiting in the trash the delay now in force, counted from when they were marked.

    Leaves alone items already due (Delete now) and ones waiting to retry after an error.
    """
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "UPDATE marks SET next_try = marked_at + ? WHERE status = 'pending' AND attempts = 0 "
            "AND next_try > ? AND next_try != marked_at + ?", (delay, now, delay))
        return cur.rowcount


def data_version() -> tuple:
    """Changes whenever potato deletes, restores, copies or moves something (for cached folder sizes)."""
    with connect() as conn:
        marks = conn.execute("SELECT COUNT(*), MAX(marked_at), MAX(finished_at) FROM marks").fetchone()
        jobs = conn.execute("SELECT MAX(finished_at) FROM jobs").fetchone()
        shrinks = conn.execute("SELECT MAX(finished_at) FROM shrinks WHERE status = 'done'").fetchone()
    return (*marks, *jobs, *shrinks)


def read_settings() -> dict[str, str]:
    with connect() as conn:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}


def write_settings(values: dict[str, str]) -> None:
    with connect() as conn:
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()))


def add_log(entries: list[tuple[float, str, str, str]]) -> None:
    """Save (time, source, level, line) entries."""
    with connect() as conn:
        conn.executemany("INSERT INTO log (ts, source, level, line) VALUES (?, ?, ?, ?)", entries)


def read_log(source: str | None, before: int | None = None, after: int | None = None,
             limit: int = 200) -> list[sqlite3.Row]:
    """Log lines, newest first: the latest ones, ones older than before, or ones newer than after."""
    where, args = [], []
    if source:
        where.append("source = ?")
        args.append(source)
    if after is not None:
        where.append("id > ?")
        args.append(after)
    if before is not None:
        where.append("id < ?")
        args.append(before)
    sql = "SELECT * FROM log" + (" WHERE " + " AND ".join(where) if where else "")
    # Newer than after: the oldest of those first, so a big gap is filled in order.
    sql += " ORDER BY id " + ("ASC" if after is not None else "DESC") + " LIMIT ?"
    with connect() as conn:
        rows = conn.execute(sql, (*args, limit)).fetchall()
    return rows[::-1] if after is not None else rows


def prune_log(days: float) -> None:
    """Keep the log to the last LOG_KEEP_ROWS lines and the given number of days."""
    with connect() as conn:
        conn.execute("DELETE FROM log WHERE ts < ?", (time.time() - days * 86400,))
        conn.execute("DELETE FROM log WHERE id <= (SELECT MAX(id) FROM log) - ?", (LOG_KEEP_ROWS,))


JOB_ACTIVE = ("pending", "running", "cancelling")


def add_jobs(kind: str, items: list[tuple[str, bool]], dest_dir: str, replace: set[str] = frozenset()) -> int:
    """Queue a copy or move of each (relative path, is folder) into dest_dir. The ones in replace take the
    place of a file with their name there, or merge with a folder; the others get a number if their name is taken."""
    now = int(time.time())
    with connect() as conn:
        conn.executemany(
            'INSERT INTO jobs (kind, src, dest_dir, is_dir, created_at, "replace") VALUES (?, ?, ?, ?, ?, ?)',
            [(kind, rel, dest_dir, int(is_dir), now, int(rel in replace)) for rel, is_dir in items],
        )
    return len(items)


def jobs_view(recent_seconds: int = 600) -> list[sqlite3.Row]:
    """Copies and moves still to do or under way, and ones that finished in the last few minutes."""
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM jobs WHERE kind IN ('copy', 'move') AND (status IN ({','.join('?' * len(JOB_ACTIVE))}) OR finished_at >= ?)
                ORDER BY id""",
            (*JOB_ACTIVE, int(time.time()) - recent_seconds),
        ).fetchall()


def cancel_job(job_id: int) -> bool:
    """Cancel a waiting job, or ask the worker to stop one under way."""
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status = 'cancelled', finished_at = ?, note = 'Cancelled.' WHERE id = ? AND status = 'pending'",
            (now, job_id),
        )
        if cur.rowcount:
            return True
        cur = conn.execute("UPDATE jobs SET status = 'cancelling' WHERE id = ? AND status = 'running'", (job_id,))
        return cur.rowcount > 0


SHRINK_ACTIVE = ("pending", "running", "cancelling")


def add_shrinks(paths: list[tuple[str, int]], options: str) -> int:
    """Queue each (relative path, size) for shrinking, unless it's already waiting or under way."""
    now = int(time.time())
    added = 0
    with connect() as conn:
        for rel, size in paths:
            busy = conn.execute(
                f"SELECT 1 FROM shrinks WHERE src = ? AND status IN ({','.join('?' * len(SHRINK_ACTIVE))})",
                (rel, *SHRINK_ACTIVE)).fetchone()
            if not busy:
                conn.execute("INSERT INTO shrinks (src, options, src_size, created_at) VALUES (?, ?, ?, ?)",
                             (rel, options, size, now))
                added += 1
    return added


def shrinks_view(finished: int = 100) -> list[sqlite3.Row]:
    """Shrinks waiting or under way, and the last finished ones (kept until they're cleared or older
    than "Keep history for"): the running one first, then the waiting ones in order, then the
    finished ones, newest first."""
    active = ','.join('?' * len(SHRINK_ACTIVE))
    with connect() as conn:
        return conn.execute(
            f"""SELECT * FROM shrinks WHERE status IN ({active}) OR id IN
                  (SELECT id FROM shrinks WHERE status NOT IN ({active}) ORDER BY finished_at DESC, id DESC LIMIT ?)
                ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'cancelling' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         CASE WHEN status = 'pending' THEN id ELSE -COALESCE(finished_at, 0) END, id DESC""",
            (*SHRINK_ACTIVE, *SHRINK_ACTIVE, finished),
        ).fetchall()


def cancel_shrinks(shrink_id: int | None = None) -> int:
    """Cancel one shrink, or every one (None): waiting ones at once, the running one via the worker."""
    now = int(time.time())
    one, args = ("AND id = ?", (shrink_id,)) if shrink_id is not None else ("", ())
    with connect() as conn:
        n = conn.execute(f"UPDATE shrinks SET status = 'cancelled', finished_at = ?, note = 'Cancelled.' "
                         f"WHERE status = 'pending' {one}", (now, *args)).rowcount
        n += conn.execute(f"UPDATE shrinks SET status = 'cancelling' WHERE status = 'running' {one}", args).rowcount
    return n


def clear_shrinks() -> int:
    """Forget finished shrinks (the list in the potato dialog)."""
    with connect() as conn:
        return conn.execute(f"DELETE FROM shrinks WHERE status NOT IN ({','.join('?' * len(SHRINK_ACTIVE))})",
                            SHRINK_ACTIVE).rowcount


def rename_marks(old: str, new: str, conn: sqlite3.Connection) -> None:
    """After an item is renamed or moved into place, keep what's known about it, and the marks of items
    inside it, pointing at them."""
    follow(old, new, conn)
    conn.execute(
        "UPDATE marks SET rel = ? || substr(rel, ?) WHERE rel LIKE ? ESCAPE '\\' AND status IN ('pending', 'deleting')",
        (new, len(old) + 1, old.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"),
    )


def follow(old: str, new: str, conn: sqlite3.Connection) -> None:
    """What you marked as checked, and what detect mode saw inside videos, goes along with an item."""
    cut, where = len(old) + 1, "rel > ? AND rel < ?"
    inside = (old + "/", old + "0")
    conn.execute("UPDATE OR REPLACE checked SET rel = ? WHERE rel = ?", (new, old))
    conn.execute(f"UPDATE OR REPLACE checked SET rel = ? || substr(rel, ?) WHERE {where}", (new, cut, *inside))
    conn.execute("UPDATE OR REPLACE detect_videos SET rel = ?, folder = ? WHERE rel = ?", (new, new.rpartition("/")[0], old))
    conn.execute(f"UPDATE OR REPLACE detect_videos SET rel = ? || substr(rel, ?), folder = ? || substr(folder, ?) WHERE {where}",
                 (new, cut, new, cut, *inside))


def copy_checked(old: str, new: str, conn: sqlite3.Connection) -> None:
    """Mark what's at new (and inside it) as checked where old is."""
    where, args = _inside("rel", old)
    conn.execute(f"INSERT OR IGNORE INTO checked (rel, check_id, at) SELECT ? || substr(rel, ?), check_id, at FROM checked WHERE {where}",
                 (new, len(old) + 1, *args))


def forget_item(rel: str, conn: sqlite3.Connection) -> None:
    """An item is deleted for good: something new with its name starts afresh."""
    where, args = _inside("rel", rel)
    conn.execute(f"DELETE FROM checked WHERE {where}", args)
    conn.execute(f"DELETE FROM detect_videos WHERE {where}", args)


def rename_origins(old: str, new: str, conn: sqlite3.Connection) -> None:
    """After a folder is renamed or moved, items deleted from inside it go back there when restored."""
    conn.execute("UPDATE marks SET origin = ? || substr(origin, ?) WHERE origin > ? AND origin < ?",
                 (new, len(old) + 1, old + "/", old + "0"))


def under(rel: str, top: str) -> bool:
    """Whether rel is top or something inside it."""
    return rel == top or rel.startswith(top + "/")


def in_use(rel: str, but: int | None = None, shrinks: bool = True) -> str | None:
    """Why the item at rel can't be renamed now (a copy, move or shrink involves it), or None. Leaves out
    the copy or move with the id in but, and shrinks if they don't matter."""
    with connect() as conn:
        jobs = conn.execute(
            f"""SELECT id, src, dest_dir, dest, "replace" FROM jobs
                WHERE kind IN ('copy', 'move') AND status IN ({','.join('?' * len(JOB_ACTIVE))})""",
            JOB_ACTIVE).fetchall()
        running = conn.execute(
            "SELECT src, temp, old, dest FROM shrinks WHERE status IN ('running', 'cancelling')").fetchall() if shrinks else []
    for job in jobs:
        if job["id"] == but:
            continue
        place = os.path.join(job["dest_dir"], os.path.basename(job["src"]))   # what it replaces or merges with
        if job["replace"] and (under(place, rel) or under(rel, place)):
            return "it's being copied or moved. Try again once that's done"
        if (under(job["src"], rel) or under(rel, job["src"]) or under(job["dest_dir"], rel)
                or (job["dest"] and (under(job["dest"], rel) or under(rel, job["dest"])))):
            return "it's being copied or moved. Try again once that's done"
    for shrink in running:
        if any(p and under(p, rel) for p in (shrink["src"], shrink["temp"], shrink["old"], shrink["dest"])):
            return "a video in it is being shrunk. Try again once that's done" if shrink["src"] != rel \
                else "it's being shrunk. Try again once that's done"
    return None


def shrinking() -> set[str]:
    """The files that videos being shrunk now involve."""
    with connect() as conn:
        rows = conn.execute("SELECT src, temp, old, dest FROM shrinks WHERE status IN ('running', 'cancelling')").fetchall()
    return {rel for row in rows for rel in row if rel}


def add_rename(src: str, dest: str, is_dir: bool) -> int:
    """Queue renaming src to dest (in the same folder) for the worker. Returns the job's id."""
    with connect() as conn:
        return conn.execute(
            "INSERT INTO jobs (kind, src, dest_dir, dest, is_dir, created_at) VALUES ('rename', ?, ?, ?, ?, ?)",
            (src, os.path.dirname(src), dest, int(is_dir), int(time.time()))).lastrowid


def add_edit(src: str, version: str, changes: list) -> int:
    """Queue changing lines of a text file (see texts.edit) for the worker. Returns the job's id."""
    with connect() as conn:
        return conn.execute(
            "INSERT INTO jobs (kind, src, dest_dir, is_dir, created_at, data) VALUES ('edit', ?, ?, 0, ?, ?)",
            (src, os.path.dirname(src), int(time.time()), json.dumps({"version": version, "changes": changes}))).lastrowid


def add_restore(row: sqlite3.Row) -> int:
    """Queue putting an item in the trash folder back where it was. Returns the job's id."""
    with connect() as conn:
        return conn.execute(
            "INSERT INTO jobs (kind, src, dest_dir, is_dir, created_at) VALUES ('restore', ?, ?, ?, ?)",
            (row["rel"], os.path.dirname(row["origin"]), row["is_dir"], int(time.time()))).lastrowid


def job(job_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def rename_shrinks(old: str, new: str, conn: sqlite3.Connection) -> None:
    """After an item is renamed, keep videos at or inside it that wait to be shrunk pointing at them."""
    conn.execute(
        "UPDATE shrinks SET src = ? || substr(src, ?) WHERE status = 'pending' AND (src = ? OR src LIKE ? ESCAPE '\\')",
        (new, len(old) + 1, old, old.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"),
    )


# ---- Detect mode ----------------------------------------------------------------------------
NO_SUBTITLES = "nosubs"   # the check that opens videos (detect.CHECKS)
CHECKED = "EXISTS (SELECT 1 FROM checked c WHERE c.rel = f.rel AND c.check_id = f.check_id)"


# Paths inside a folder are found by range: everything after "folder/" and before "folder0"
# ("0" comes right after "/"), which needs no escaping, unlike LIKE.

def _inside(column: str, rel: str) -> tuple[str, tuple]:
    """SQL for column being rel or anything inside it; everything for "" (Home)."""
    if not rel:
        return "1", ()
    return f"({column} = ? OR ({column} > ? AND {column} < ?))", (rel, rel + "/", rel + "0")


def set_detect_focus(rel: str) -> None:
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO detect_focus (id, rel, at) VALUES (1, ?, ?)", (rel, time.time()))


def detect_focus() -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT rel, at FROM detect_focus WHERE id = 1").fetchone()


def detect_folder(rel: str) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT mtime_ns, checks, dirs FROM detect_folders WHERE rel = ?", (rel,)).fetchone()


def detect_forget(rel: str, conn: sqlite3.Connection | None = None) -> None:
    """A folder is gone: drop what was known about it and everything inside it."""
    if conn is None:
        with connect() as conn:
            return detect_forget(rel, conn)
    where, args = _inside("rel", rel)
    conn.execute(f"DELETE FROM detect_folders WHERE {where}", args)
    where, args = _inside("folder", rel)
    conn.execute(f"DELETE FROM findings WHERE {where}", args)
    conn.execute(f"DELETE FROM detect_videos WHERE {where}", args)


def detect_drop(rel: str, conn: sqlite3.Connection) -> None:
    """An item was moved to the trash folder: drop what was found about it, and inside it."""
    detect_forget(rel, conn)
    conn.execute("DELETE FROM findings WHERE rel = ?", (rel,))
    conn.execute("DELETE FROM detect_videos WHERE rel = ?", (rel,))


def detect_save(rel: str, mtime_ns: int, checks: str, dirs: list[str], found: list[tuple], gone: list[str],
                videos: dict[str, tuple[int, int]] | None = None) -> None:
    """What one look at a folder found: found holds (item, check, detail); gone, subfolders no longer there;
    videos, the ones to open to look for subtitles ({item: (size, mtime_ns)}), or None with that check off."""
    with connect() as conn:
        if videos is not None:
            known = {r["rel"]: r for r in conn.execute("SELECT * FROM detect_videos WHERE folder = ?", (rel,))}
            rows = []
            for item, (size, changed) in videos.items():
                was = known.get(item)
                same = was is not None and (was["size"], was["mtime_ns"]) == (size, changed)
                rows.append((item, rel, size, changed, was["state"] if same else None, was["at"] if same else 0))
            conn.execute("DELETE FROM detect_videos WHERE folder = ?", (rel,))
            conn.executemany("INSERT OR REPLACE INTO detect_videos (rel, folder, size, mtime_ns, state, at) "
                             "VALUES (?, ?, ?, ?, ?, ?)", rows)
            found = found + [(row[0], NO_SUBTITLES, row[4]) for row in rows if row[4] in ("no", "error")]
        for sub in gone:
            detect_forget(sub, conn)
        conn.execute("DELETE FROM findings WHERE folder = ?", (rel,))
        conn.executemany("INSERT OR REPLACE INTO findings (rel, check_id, folder, detail) VALUES (?, ?, ?, ?)",
                         [(item, check, rel, detail) for item, check, detail in found])
        conn.execute("INSERT OR REPLACE INTO detect_folders (rel, mtime_ns, checks, dirs) VALUES (?, ?, ?, ?)",
                     (rel, mtime_ns, checks, json.dumps(dirs, ensure_ascii=False)))


# Videos still to open: new or changed ones, and after a while the ones that couldn't be read. Not what's
# in the trash folder, whose videos keep what was seen in them for when they're restored.
TO_OPEN = "(state IS NULL OR (state = 'error' AND at < ?)) AND '/' || rel NOT LIKE '%/.potato-trash/%'"


def next_video(folder: str, retry_before: float, only: bool = False) -> sqlite3.Row | None:
    """The next video to open: one in folder first, then inside it, then by path (or, with only, none)."""
    where, args = _inside("folder", folder)
    with connect() as conn:
        return conn.execute(f"SELECT * FROM detect_videos WHERE {TO_OPEN} {f'AND {where}' if only else ''} "
                            f"ORDER BY folder = ? DESC, CASE WHEN {where} THEN 0 ELSE 1 END, rel LIMIT 1",
                            (int(retry_before), *(args if only else ()), folder, *args)).fetchone()


def videos_to_open(retry_before: float) -> int:
    with connect() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM detect_videos WHERE {TO_OPEN}", (int(retry_before),)).fetchone()[0]


def video_opened(row: sqlite3.Row, state: str | None) -> None:
    """Save what was seen inside a video; None when it's gone or has changed since it was listed. Nothing is
    saved for one that was moved meanwhile: it's opened where it is now."""
    key = (row["rel"], row["size"], row["mtime_ns"])
    with connect() as conn:
        if state is None:
            conn.execute("DELETE FROM detect_videos WHERE rel = ? AND size = ? AND mtime_ns = ?", key)
            conn.execute("DELETE FROM detect_folders WHERE rel = ?", (row["folder"],))  # so it's listed again
        elif conn.execute("UPDATE detect_videos SET state = ?, at = ? WHERE rel = ? AND size = ? AND mtime_ns = ?",
                          (state, int(time.time()), *key)).rowcount:
            conn.execute("DELETE FROM findings WHERE rel = ? AND check_id = ?", (row["rel"], NO_SUBTITLES))
            if state != "yes":
                conn.execute("INSERT INTO findings (rel, check_id, folder, detail) VALUES (?, ?, ?, ?)",
                             (row["rel"], NO_SUBTITLES, row["folder"], state))


def set_checked(rel: str, checks: list[str], inside: bool, on: bool) -> int:
    """Mark what was found about an item (or about everything inside it) as checked, or take that back.
    Returns how many items it changed something for."""
    if not checks:
        return 0
    where, args = ("(rel > ? AND rel < ?)", (rel + "/", rel + "0")) if inside else ("rel = ?", (rel,))
    where += f" AND check_id IN ({','.join('?' * len(checks))})"
    args = (*args, *checks)
    with connect() as conn:
        if on:
            where += " AND NOT " + CHECKED
            rows = conn.execute(f"SELECT rel, check_id FROM findings f WHERE {where}", args).fetchall()
            conn.executemany("INSERT OR IGNORE INTO checked (rel, check_id, at) VALUES (?, ?, ?)",
                             [(r["rel"], r["check_id"], int(time.time())) for r in rows])
        else:
            rows = conn.execute(f"SELECT rel FROM checked WHERE {where}", args).fetchall()
            conn.execute(f"DELETE FROM checked WHERE {where}", args)
    return len({r["rel"] for r in rows})


def detect_findings(rel: str, checks: list[str]) -> list[sqlite3.Row]:
    """Findings for the given checks inside the folder rel (anywhere below it), and whether each is marked
    as checked."""
    if not checks:
        return []
    if rel:
        where, args = "(rel > ? AND rel < ?)", (rel + "/", rel + "0")
    else:
        where, args = "1", ()
    marks = ",".join("?" * len(checks))
    with connect() as conn:
        return conn.execute(f"SELECT rel, check_id, detail, {CHECKED} AS checked FROM findings f WHERE {where} AND check_id IN ({marks})",
                            (*args, *checks)).fetchall()


def detect_count(checks: list[str]) -> int:
    if not checks:
        return 0
    with connect() as conn:
        return conn.execute(f"SELECT COUNT(DISTINCT rel) FROM findings f WHERE NOT {CHECKED} "
                            f"AND check_id IN ({','.join('?' * len(checks))})",
                            checks).fetchone()[0]


def custom_checks() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute("SELECT * FROM custom_checks ORDER BY id").fetchall()


def save_custom_check(check_id: int | None, name: str, kind: str, pattern: str, enabled: bool) -> int | None:
    """Add a check (check_id None) or change one; its id, or None when there's no such check."""
    with connect() as conn:
        if check_id is None:
            return conn.execute("INSERT INTO custom_checks (name, kind, pattern, enabled, created_at) VALUES (?, ?, ?, ?, ?)",
                                (name, kind, pattern, int(enabled), int(time.time()))).lastrowid
        changed = conn.execute("UPDATE custom_checks SET name = ?, kind = ?, pattern = ?, enabled = ? WHERE id = ?",
                               (name, kind, pattern, int(enabled), check_id)).rowcount
        return check_id if changed else None


def set_custom_check(check_id: int, enabled: bool) -> bool:
    with connect() as conn:
        return conn.execute("UPDATE custom_checks SET enabled = ? WHERE id = ?", (int(enabled), check_id)).rowcount > 0


def delete_custom_check(check_id: int) -> bool:
    with connect() as conn:
        conn.execute("DELETE FROM findings WHERE check_id = ?", (f"custom-{check_id}",))
        conn.execute("DELETE FROM checked WHERE check_id = ?", (f"custom-{check_id}",))  # a new check may get its id
        return conn.execute("DELETE FROM custom_checks WHERE id = ?", (check_id,)).rowcount > 0
