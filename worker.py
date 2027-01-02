"""Background worker: the only code in potato that deletes, copies, moves or replaces files and folders.

It removes items the file manager marked for deletion once their delay has passed
(the Delete after option, default 8 hours), after checking each one is still the
item that was marked. It also carries out the copy, move and rename jobs the file manager
queues (see "Copy and move" and "Rename" below), and shrinks videos for potato (see "Potato" below).
"""
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import db
import hardware
import media
import merging
import presets
import settings
import texts
import volumes

ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
POLL_SECONDS = int(os.environ.get("POTATO_WORKER_POLL_SECONDS", "5"))
state = {"delay": None, "read_only": None}
# Held while deleting an item, moving one to or from the trash folder and renaming one, so none of
# them works from a path another just changed.
FILES_LOCK = threading.Lock()


def hours(seconds: int) -> str:
    return f"{seconds / 3600:g} h"


def check_options() -> bool:
    """Follow changes to the options. Returns whether the worker may change files (read-only mode off)."""
    delay = settings.delete_delay()
    moved = db.reschedule(delay)  # every time, so an item marked just as the delay changed follows it too
    if delay != state["delay"]:
        if state["delay"] is not None:
            log(f"delete delay is now {hours(delay)}")
        state["delay"] = delay
    if moved:
        log(f"rescheduled {moved} item{'' if moved == 1 else 's'} in the trash for the {hours(delay)} delay")
    read_only = bool(settings.get("read_only"))
    if read_only != state["read_only"]:
        if read_only:
            log("read-only mode is on: not deleting, copying, moving or renaming anything until it's turned off")
        elif state["read_only"] is not None:
            log("read-only mode is off: back to work")
        state["read_only"] = read_only
    return not read_only


def log(message: str) -> None:
    print(f"[worker {datetime.now():%Y-%m-%d %H:%M:%S}] {db.one_line(message)}", flush=True)


def target_for(rel: str) -> Path:
    """The marked item itself (a link is not followed), refusing anything outside ROOT."""
    lexical = ROOT / rel
    parent = lexical.parent.resolve()
    if parent != ROOT and ROOT not in parent.parents:
        raise ValueError("outside the data folder")
    if lexical.name in ("", ".", ".."):
        raise ValueError("not a file or folder name")
    return parent / lexical.name


def still_same(path: Path, row) -> str | None:
    """None if the item on disk is the one that was marked, else why not."""
    if path.is_symlink():
        return None
    if path.is_dir() != bool(row["is_dir"]):
        return "it changed between file and folder"
    if not row["is_dir"]:
        st = path.stat()
        if st.st_size != row["size"] or int(st.st_mtime) != row["mtime"]:
            return "the file changed after it was marked"
    elif volumes.has_volume(path):
        return "it has a mounted volume inside"
    return None


# ---- The trash folder -----------------------------------------------------------
# A deleted item waits in .potato-trash at the top of its volume, in a folder of its own named after
# the time ("slot"), with a small .json next to that saying where the item came from. An item that
# can't be moved there (its volume's top is read-only, say) waits where it is, marked in the database.
# Nothing in the trash folder is deleted unless it's in the database: after a restart, anything else
# this potato put there goes back where it was. What you or another program put there joins the list,
# see take_in().

def info_of(slot: Path) -> Path:
    return slot.parent / (slot.name + ".json")


def new_slot(path: Path, loose: bool = False) -> Path:
    """A new, empty folder in the trash of the volume path is on, for path alone. Raises OSError if
    it can't be made. Call with FILES_LOCK held. With loose, path is in the trash folder already, without
    a slot: it gets one like another program's, so a restart halfway doesn't count it as this potato's."""
    top = volumes.top(path.parent, ROOT)
    info = {"from": path.name} if loose else {"from": path.relative_to(top).as_posix(), "potato": db.potato_id()}
    data = json.dumps(info, ensure_ascii=False).encode()
    folder = top / volumes.TRASH
    folder.mkdir(exist_ok=True)
    if folder.is_symlink():
        raise OSError(errno.ENOTDIR, "the trash folder is a link")
    stamp, n = f"{datetime.now():%Y-%m-%d %H.%M.%S}", 1
    while True:
        slot = folder / (stamp if n == 1 else f"{stamp} ({n})")
        try:
            with open(info_of(slot), "xb") as out:  # "x": the name is this item's alone
                out.write(data)
        except FileExistsError:
            n += 1
            continue
        try:
            slot.mkdir()
        except OSError:
            info_of(slot).unlink(missing_ok=True)
            raise
        return slot


def drop_slot(slot: Path) -> None:
    """Remove a slot that's empty now, and the trash folder with the last one. One with something in it stays."""
    try:
        slot.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        return
    try:
        info_of(slot).unlink(missing_ok=True)
        slot.parent.rmdir()
    except OSError:
        pass  # other items are in the trash


def put_back(path: Path, origin: str) -> str:
    """Move an item from the trash folder back to origin, or to a numbered name if that's taken, making
    its folder again if it's gone. Returns where it is now. Call with FILES_LOCK held."""
    target = target_for(origin)
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = free_name(target.parent, target.name, is_real_dir(path))
    os.rename(path, dest)
    drop_slot(path.parent)
    return rel_of(dest)


def move_to_trash(row) -> None:
    """Move an item the web app marked to the trash folder, or leave it where it is if that can't be done."""
    if db.in_use(row["rel"]):
        return  # being copied, moved or shrunk: once that's done
    with FILES_LOCK:
        with db.connect() as conn:
            if not conn.execute("UPDATE marks SET status = 'moving' WHERE id = ? AND status = 'pending' AND origin IS NULL",
                                (row["id"],)).rowcount:
                return  # restored meanwhile
            row = conn.execute("SELECT * FROM marks WHERE id = ?", (row["id"],)).fetchone()  # a rename may have moved it
        rel = row["rel"]
        new, slot = None, None
        try:
            path = target_for(rel)
            if not volumes.is_trash(rel) and (path.exists() or path.is_symlink()) and still_same(path, row) is None:
                slot = new_slot(path)
                os.rename(path, slot / path.name)
                new = rel_of(slot / path.name)
        except (OSError, ValueError) as exc:
            if slot is not None:
                drop_slot(slot)
            log(f"could not move {rel} to the trash folder, so it waits where it is: {getattr(exc, 'strerror', None) or exc}")
        with db.connect() as conn:
            if new:
                db.rename_marks(rel, new, conn)
                db.detect_drop(rel, conn)
            conn.execute("UPDATE marks SET status = 'pending', rel = ?, origin = ? WHERE id = ?",
                         (new or rel, rel if new else "", row["id"]))
    if new:
        log(f"moved to the trash: {rel}")


def restore_problem(origin: str) -> str | None:
    """Why an item can't go back to origin now, or None."""
    folder = os.path.dirname(origin)
    if in_trash(folder):
        return "its folder is in the trash too. Restore that first"
    if folder and not (ROOT / folder).exists():
        for row in db.active_marks().values():
            if row["origin"] and db.under(folder, row["origin"]):
                return f"its folder “{os.path.basename(row['origin'])}” is in the trash too. Restore that first"
    return None


def run_restore(job) -> None:
    job_id, rel = job["id"], job["src"]
    try:
        with FILES_LOCK:
            with db.connect() as conn:
                row = conn.execute("SELECT * FROM marks WHERE rel = ? AND status = 'pending' AND origin != ''", (rel,)).fetchone()
            path = target_for(rel)
            if row is None or not (path.exists() or path.is_symlink()):
                raise ValueError("it's no longer in the trash")
            problem = restore_problem(row["origin"])
            if problem:
                raise ValueError(problem)
            dest = put_back(path, row["origin"])
            with db.connect() as conn:
                conn.execute("DELETE FROM marks WHERE id = ?", (row["id"],))
                db.rename_marks(rel, dest, conn)
                conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (dest, job_id))
                finish_job(conn, job_id, "done", "Restored.")
        log(f"restored {row['origin']}" + (f" as {dest}: its name was taken" if dest != row["origin"] else ""))
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_job(conn, job_id, "failed", f"Couldn’t restore it: {reason}.")
        log(f"could not restore {rel}: {reason}")


def trash_folders() -> list[tuple[Path, Path]]:
    """Every volume with a trash folder, and that folder."""
    tops = {ROOT} | {Path(m) for m in volumes.mounts() if ROOT in Path(m).parents}
    return [(top, top / volumes.TRASH) for top in sorted(tops) if is_real_dir(top / volumes.TRASH)]


def origin_in(data: dict) -> str:
    """Where a slot's item was, from the top of its volume, going by its .json."""
    inner = os.path.normpath(data["from"])
    if inner.startswith(("/", "..")) or inner == "." or volumes.is_trash(inner):
        raise ValueError("it doesn't say where the item was")
    return inner


def read_info(info: Path) -> dict | None:
    """What a .json in the trash folder says about the slot with its name, or None when it's just a file
    someone put there. One that can't be read counts as another potato's, so its slot is left alone."""
    unknown = {"potato": None}
    try:
        if not info.is_file() or info.stat().st_size > 64 * 1024:
            return None
        data = json.loads(info.read_bytes())
    except OSError:
        return unknown
    except ValueError:
        return unknown if is_real_dir(info.parent / info.name.removesuffix(".json")) else None
    return data if isinstance(data, dict) and ("from" in data or "potato" in data) else None


# What something else put in a trash folder: a program that makes slots like potato's (with "from" in the
# .json, and no "potato"), or someone who just dropped files there. It joins the trash list once it has
# stopped changing, and the delete delay starts then. Another potato's slots are left alone, and so are
# empty ones, whose item may be about to arrive, and hidden files, which may be half of a copy.
LOOK_IN_TRASH_EVERY = 30
SETTLE = 60                                       # seconds without a change before an item is taken in
WATCHED: dict[str, tuple[tuple, float]] = {}      # items not taken in yet: what they look like, and since when


def put_in_trash(folder: Path) -> list[tuple[Path, str, str]]:
    """What others put in a trash folder: each item, where it goes when restored (from the top of the
    volume), and the program that put it there, if it said so."""
    entries = sorted(folder.iterdir())
    infos = {p.name.removesuffix(".json"): data for p in entries
             if p.name.endswith(".json") and (data := read_info(p)) is not None}
    found = []
    for p in entries:
        if p.name.startswith(".") or (p.name.endswith(".json") and p.name.removesuffix(".json") in infos):
            continue
        data = infos.get(p.name)
        if data is None:
            found.append((p, p.name, ""))  # without a slot: nobody knows where it was
        elif "potato" not in data and is_real_dir(p):
            try:
                was = origin_in(data)
            except (ValueError, TypeError):
                was = ""
            by = data["by"][:40] if isinstance(data.get("by"), str) else ""
            found += [(item, os.path.join(os.path.dirname(was), item.name), by) for item in sorted(p.iterdir())
                      if not item.name.startswith(".") or item.name == os.path.basename(was)]
    return found


def looks(path: Path) -> tuple:
    """Changes when a file, or anything in a folder, does. Blocks too: some programs set the size first."""
    def one(p) -> tuple:
        st = os.lstat(p)
        return st.st_size, st.st_blocks, st.st_mtime_ns, st.st_ctime_ns

    def fail(exc: OSError) -> None:
        raise exc
    found = [one(path)]
    if is_real_dir(path):
        for folder, dirs, files in os.walk(path, onerror=fail):
            found += [one(os.path.join(folder, name)) for name in sorted(dirs + files)]
    return len(found), hash(tuple(found))


def take_in() -> None:
    """Put what others left in the trash folders on the trash list, once it has settled."""
    if settings.get("read_only"):
        return
    marks, there = db.active_marks(), set()
    for top, folder in trash_folders():
        try:
            items = put_in_trash(folder)
        except OSError:
            continue  # it went away, or can't be read
        for item, inner, by in items:
            rel = rel_of(item)
            if rel in marks:
                continue
            there.add(rel)
            try:
                now, was = looks(item), WATCHED.get(rel)
                if was is None or was[0] != now:
                    WATCHED[rel] = (now, time.monotonic())
                elif time.monotonic() - was[1] >= SETTLE:
                    take_in_item(item, rel_of(top / inner), by, now)
            except FileNotFoundError:
                WATCHED.pop(rel, None)
            except (OSError, ValueError) as exc:
                if rel in WATCHED:
                    WATCHED[rel] = (WATCHED[rel][0], float("inf"))  # not again until it changes
                    log(f"can't take {rel} into the trash list, so it was left alone: {getattr(exc, 'strerror', None) or exc}")
    for rel in set(WATCHED) - there:
        del WATCHED[rel]


def take_in_item(item: Path, origin: str, by: str, seen: tuple) -> None:
    with FILES_LOCK:
        if looks(item) != seen:
            return
        if not os.access(item.parent, os.W_OK):
            raise PermissionError(errno.EACCES, "its folder is read-only")
        if item.parent.name == volumes.TRASH:
            slot = new_slot(item, loose=True)
            try:
                os.rename(item, slot / item.name)
            except OSError:
                drop_slot(slot)
                raise
            item = slot / item.name
        st = item.stat() if item.exists() else item.lstat()
        seconds = settings.delete_delay()
        db.mark(rel_of(item), is_real_dir(item), st.st_size, int(st.st_mtime), seconds, origin=origin)
    log(f"found in the trash folder{f', put there by {by}' if by else ''}: {origin}. It will be deleted in {hours(seconds)}")


def recover_trash() -> None:
    """After a restart: record items that had just been moved to the trash folder, tidy up empty slots, and
    put back anything else this potato left there (say, because the folder was mapped to another path)."""
    mine, others = db.potato_id(), 0
    for top, folder in trash_folders():
        for info in sorted(folder.glob("*.json")):
            slot = folder / info.name.removesuffix(".json")
            try:
                data = read_info(info)
                if data is None or "potato" not in data:
                    continue  # someone else put it there: take_in() sees to it
                if data["potato"] != mine:
                    others += 1
                    continue
                inner = origin_in(data)
                items = list(slot.iterdir()) if is_real_dir(slot) else []
                if not items:
                    drop_slot(slot)
                for item in items:
                    recover_item(item, rel_of(top / inner))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log(f"could not look after {info}, so it was left alone: {exc}")
    if others:
        log(f"left alone {others} item{'' if others == 1 else 's'} in the trash folder from another potato, or from before "
            "its database was replaced")
    with db.connect() as conn:  # stopped before they were moved: they're moved now
        conn.execute("UPDATE marks SET status = 'pending' WHERE status = 'moving'")


def recover_item(item: Path, origin: str) -> None:
    rel = rel_of(item)
    if rel in db.active_marks():
        return
    with FILES_LOCK:
        with db.connect() as conn:
            if conn.execute("UPDATE marks SET status = 'pending', rel = ?, origin = rel WHERE rel = ? AND status = 'moving'",
                            (rel, origin)).rowcount:
                db.rename_marks(origin, rel, conn)
                return
        if settings.get("read_only"):
            return  # at the next start
        dest = put_back(item, origin)
        with db.connect() as conn:
            db.rename_marks(rel, dest, conn)
        log(f"put back {dest}: it was in the trash folder but not on the trash list")


def finish(conn, row_id: int, status: str, error: str | None = None) -> None:
    conn.execute("UPDATE marks SET status = ?, last_error = ?, finished_at = ? WHERE id = ?",
                 (status, error, int(time.time()), row_id))


def process(conn, row) -> None:
    # Claim the row so a restore from the web app can't race with the delete.
    if conn.execute("UPDATE marks SET status = 'deleting' WHERE id = ? AND status = 'pending'",
                    (row["id"],)).rowcount == 0:
        return
    row = conn.execute("SELECT * FROM marks WHERE id = ?", (row["id"],)).fetchone()  # a rename may have moved it
    rel = row["rel"]
    try:
        path = target_for(rel)
        if not path.exists() and not path.is_symlink():
            if row["origin"]:
                drop_slot(path.parent)
            db.forget_item(rel, conn)
            finish(conn, row["id"], "done", "already gone")
            log(f"already gone: {rel}")
            return
        reason = still_same(path, row)
        if reason:
            finish(conn, row["id"], "skipped", f"Not deleted: {reason}.")
            log(f"skipped {row['origin'] or rel}: {reason}")
            if row["origin"]:
                dest = put_back(path, row["origin"])
                db.rename_marks(rel, dest, conn)
                log(f"put back {dest}")
            return
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
        if row["origin"]:
            drop_slot(path.parent)
        db.forget_item(rel, conn)
        finish(conn, row["id"], "done")
        log(f"deleted {'folder' if row['is_dir'] else 'file'}: {row['origin'] or rel}")
    except (OSError, ValueError) as exc:
        attempts = row["attempts"] + 1
        wait = min(3600, 60 * 2 ** min(attempts, 6))
        conn.execute("UPDATE marks SET status = 'pending', attempts = ?, next_try = ?, last_error = ? WHERE id = ?",
                     (attempts, int(time.time()) + wait, getattr(exc, "strerror", None) or str(exc), row["id"]))
        log(f"could not delete {row['origin'] or rel} (attempt {attempts}, retrying in {wait // 60} min): {exc}")


def run_once() -> None:
    now = int(time.time())
    if check_options():
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM marks WHERE status = 'pending' AND next_try <= ? ORDER BY length(rel) DESC", (now,)
            ).fetchall()
        for row in rows:
            if settings.get("read_only"):
                break  # turned on part way through
            with FILES_LOCK, db.connect() as conn:
                process(conn, row)
    keep = now - settings.get("history_days") * 86400
    with db.connect() as conn:
        conn.execute("DELETE FROM marks WHERE status IN ('done', 'skipped') AND finished_at < ?", (keep,))
        conn.execute("DELETE FROM jobs WHERE status IN ('done', 'failed', 'cancelled') AND finished_at < ?", (keep,))
        conn.execute("DELETE FROM shrinks WHERE status IN ('done', 'failed', 'skipped', 'cancelled') AND finished_at < ?", (keep,))


# ---- Copy and move --------------------------------------------------------------
# The web app queues jobs in the database; this thread carries them out one at a time,
# beside the deleting above. Nothing is ever overwritten: a taken name gets a number, or, when the
# user confirmed it, a file with that name goes to the trash once the new one is ready to take its
# place, and a folder merges with the one that's there.
# A move within one mount is a rename. Between mounts it is a copy, checked file by
# file, after which the original goes to the trash like any deleted item.

CHUNK = 8 * 1024 * 1024
PROGRESS_EVERY = 1.0


class Cancelled(Exception):
    pass


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def dest_folder(rel: str) -> Path:
    path = (ROOT / rel).resolve()
    if (path != ROOT and ROOT not in path.parents) or not path.is_dir():
        raise ValueError("the destination folder is no longer there")
    return path


def free_name(folder: Path, name: str, is_dir: bool) -> Path:
    """folder/name, or "name (1).ext", "name (2).ext"..., whichever is free."""
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    n = 0
    while True:
        candidate = folder / (name if n == 0 else f"{stem} ({n}){ext}")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        n += 1


def plan(src: Path, src_rel: str, skip: set[str]) -> tuple[list[tuple[str, str]], int]:
    """What to copy, folders before their contents, leaving out the trash.

    Entries are (path inside src, "dir" | "file" | "link"); links are copied as links.
    """
    if src.is_symlink():
        return [("", "link")], 0
    if not src.is_dir():
        return [("", "file")], src.stat().st_size
    entries, total = [("", "dir")], 0
    for dirpath, dirnames, filenames in os.walk(src):  # doesn't follow links
        base = Path(dirpath)
        inner = base.relative_to(src)
        keep = []
        for name in sorted(dirnames):
            rel = (inner / name).as_posix()
            if name == volumes.TRASH or f"{src_rel}/{rel}" in skip:
                continue
            if (base / name).is_symlink():
                entries.append((rel, "link"))
            else:
                entries.append((rel, "dir"))
                keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            rel = (inner / name).as_posix()
            if f"{src_rel}/{rel}" in skip:
                continue
            if (base / name).is_symlink():
                entries.append((rel, "link"))
            else:
                entries.append((rel, "file"))
                total += (base / name).stat().st_size
    return entries, total


class Progress:
    """Saves how far a job got about once a second, and notices a request to cancel."""

    def __init__(self, job_id: int):
        self.job_id, self.done, self.last = job_id, 0, 0.0

    def add(self, n: int, force: bool = False) -> None:
        self.done += n
        if not force and time.monotonic() - self.last < PROGRESS_EVERY:
            return
        self.last = time.monotonic()
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET done_bytes = ? WHERE id = ?", (self.done, self.job_id))
            status = conn.execute("SELECT status FROM jobs WHERE id = ?", (self.job_id,)).fetchone()[0]
        if status == "cancelling":
            raise Cancelled()


def copy_entries(src: Path, dest: Path, entries, progress: Progress, state: dict) -> None:
    for rel, kind in entries:
        s, d = src / rel, dest / rel
        if kind == "dir":
            d.mkdir()
        elif kind == "link":
            os.symlink(os.readlink(s), d)
        else:
            with open(s, "rb") as fin, open(d, "xb") as fout:  # "x": never overwrite
                state["created"] = True
                while chunk := fin.read(CHUNK):
                    fout.write(chunk)
                    progress.add(len(chunk))
            keep_times(s, d)
        # Once the top item exists, it's this job's to clean up if the job stops.
        state["created"] = True
    for rel, kind in reversed(entries):  # folder times last: filling a folder changes them
        if kind == "dir":
            keep_times(src / rel, dest / rel)


def keep_times(src: Path, dest: Path) -> None:
    try:
        shutil.copystat(src, dest)
    except OSError:
        pass  # some file systems refuse; the data is what matters


def verify(src: Path, dest: Path, entries) -> None:
    for rel, kind in entries:
        s, d = src / rel, dest / rel
        if kind == "file" and d.stat().st_size != s.stat().st_size:
            raise ValueError(f"the copy of “{rel or src.name}” isn't the same size as the original")
        if kind == "dir" and not is_real_dir(d):
            raise ValueError(f"the folder “{rel}” is missing from the copy")
        if kind == "link" and not d.is_symlink():
            raise ValueError(f"the link “{rel}” is missing from the copy")


def remove_partial(dest: Path) -> None:
    """Remove a copy this worker started but didn't finish."""
    try:
        if is_real_dir(dest):
            shutil.rmtree(dest)
        elif dest.exists() or dest.is_symlink():
            dest.unlink()
    except OSError as exc:
        log(f"could not remove the unfinished copy {dest}: {exc}")


def finish_job(conn, job_id: int, status: str, note: str) -> None:
    conn.execute("UPDATE jobs SET status = ?, note = ?, finished_at = ? WHERE id = ?",
                 (status, note, int(time.time()), job_id))


def to_replace(job, src: Path, folder: Path) -> Path | None:
    """The file this job replaces in folder, or the folder it merges with, or None. ValueError if it can't now."""
    target = folder / src.name
    if not job["replace"] or not (target.exists() or target.is_symlink()) or in_trash(rel_of(target)):
        return None
    if target == src or target in src.parents:  # itself, or the folder it's in: it gets a number instead
        return None
    if is_real_dir(target) and volumes.has_volume(target):
        raise ValueError(f"the “{src.name}” that's already there has a mounted volume inside")
    # Before anything is copied; merge_in checks each file again.
    marks, shrinking = db.active_marks(), db.shrinking()
    for path in merging.replaced(src, target, lambda p: rel_of(p) in marks):
        if rel_of(path) in shrinking:
            raise ValueError(f"the “{path.name}” that's already there is being shrunk. Try again once that's done")
    busy = db.in_use(rel_of(target), but=job["id"], shrinks=False)
    if busy:
        raise ValueError(f"the “{src.name}” that's already there can't be changed now: {busy}")
    return target


def merge_in(new: Path, target: Path, job_id: int) -> int:
    """Move new to target. Files that are there go to the trash, and folders merge, down to their files.
    Returns how many files were replaced. If something can't move, what did stays where it is now and
    the rest where it was, so doing it again carries on."""
    marks = db.active_marks()
    if rel_of(new) in marks:
        return 0  # in the trash, waiting where it is
    there = (target.exists() or target.is_symlink()) and rel_of(target) not in marks
    if there and is_real_dir(new) != is_real_dir(target):
        raise merging.mismatch(target.name)
    if there and is_real_dir(new):
        count = sum(merge_in(item, target / item.name, job_id) for item in sorted(new.iterdir()) if item.name != volumes.TRASH)
        try:
            new.rmdir()
        except OSError:
            pass  # something in the trash still waits in it
        return count
    busy = db.in_use(rel_of(target), but=job_id) if there else None
    if busy:
        raise ValueError(f"the “{target.name}” that's already there can't be replaced now: {busy}")
    with FILES_LOCK:
        swap_in(new, target)
        with db.connect() as conn:
            db.rename_marks(rel_of(new), rel_of(target), conn)
    return int(there)


def merge_note(count: int, merged: bool) -> str:
    """What to add to a job's note about what was there."""
    kept = f"in the trash for {hours(settings.delete_delay())}."
    return (" Merged with the folder that was there." if merged else "") + (
        "" if not count else f" The file it replaced is {kept}" if count == 1 else f" The {count} files it replaced are {kept}")


def swap_in(new: Path, target: Path) -> None:
    """Move what's at target to the trash and new to its place, or leave both as they were (OSError).
    Call with FILES_LOCK held."""
    if not target.exists() and not target.is_symlink():
        os.rename(new, target)
        return
    st = target.stat() if target.exists() else target.lstat()
    rel, is_dir, slot = rel_of(target), is_real_dir(target), None
    try:
        slot = new_slot(target)
        there = slot / target.name
        os.rename(target, there)
    except OSError as exc:
        if slot is not None:
            drop_slot(slot)
        log(f"could not move {rel} to the trash folder, so it waits next to its place: {exc}")
        slot, there = None, old_name(target)
        os.rename(target, there)
    try:
        os.rename(new, target)
    except OSError:
        os.rename(there, target)
        if slot is not None:
            drop_slot(slot)
        raise
    with db.connect() as conn:
        db.rename_marks(rel, rel_of(there), conn)
        conn.execute("DELETE FROM marks WHERE rel = ?", (rel,))  # if it was in the trash, waiting there
        db.mark(rel_of(there), is_dir, st.st_size, int(st.st_mtime), settings.delete_delay(), conn,
                origin=rel if slot else "")
        db.detect_drop(rel, conn)
    log(f"moved to the trash: {rel}, to be replaced")


def run_job(job) -> None:
    job_id, kind, src_rel = job["id"], job["kind"], job["src"]
    verb = "copy" if kind == "copy" else "move"
    dest, state, replaced = None, {"created": False}, ""
    try:
        src = target_for(src_rel)
        if not src.exists() and not src.is_symlink():
            raise ValueError("it's no longer there")
        folder = dest_folder(job["dest_dir"])
        src_is_dir = is_real_dir(src)
        if src_is_dir and (folder == src.resolve() or src.resolve() in folder.parents):
            raise ValueError("a folder can't go inside itself")
        if kind == "move":
            if src.parent == folder:
                raise ValueError("it's already in that folder")
            if not os.access(src.parent, os.W_OK):
                raise ValueError("its folder is read-only, so the original can't be removed")
            if src_is_dir and volumes.has_volume(src):
                raise ValueError("it has a mounted volume inside")
        target = to_replace(job, src, folder)
        merged = target is not None and src_is_dir
        final = target or free_name(folder, src.name, src_is_dir)
        dest_rel = rel_of(final)
        # Written to the database before anything is there, so a restart can clean up a partial copy. A copy
        # that will replace something gets a hidden name of its own until it's complete: what a restart
        # removes must never be what was there before.
        dest = final if target is None else free_name(folder, f".potato-copy-{job_id}", True)
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (rel_of(dest), job_id))

        if kind == "move":
            try:
                if volumes.top(src.parent, ROOT) != volumes.top(folder, ROOT):
                    raise OSError(errno.EXDEV, "on another volume")
                if dest.exists() or dest.is_symlink():
                    raise FileExistsError(errno.EEXIST, "name taken")
                if target is not None:
                    replaced = merge_note(merge_in(src, target, job_id), merged)
                with FILES_LOCK:
                    if target is None:
                        os.rename(src, dest)  # same mount: instant
                    with db.connect() as conn:
                        conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (dest_rel, job_id))
                        if target is None:
                            db.rename_marks(src_rel, dest_rel, conn)
                        db.rename_origins(src_rel, dest_rel, conn)
                        finish_job(conn, job_id, "done", "Moved." + replaced)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
            else:
                log(f"moved {src_rel} → {dest_rel}")
                return

        entries, total = plan(src, src_rel, set(db.active_marks()))
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET total_bytes = ? WHERE id = ?", (total, job_id))
        log(f"{'copying' if kind == 'copy' else 'moving'} {src_rel} → {dest_rel} ({human(total)})")
        progress = Progress(job_id)
        copy_entries(src, dest, entries, progress, state)
        progress.add(0, force=True)
        verify(src, dest, entries)
        if target is not None:
            replaced = merge_note(merge_in(dest, target, job_id), merged)
            state["created"] = False  # it has its place now: no longer this job's to clean up
        if kind == "copy":
            with db.connect() as conn:  # dest and done together: until it's done, a restart removes what dest names
                conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (dest_rel, job_id))
                finish_job(conn, job_id, "done", "Copied." + replaced)
            log(f"copied {src_rel} → {dest_rel} ({human(total)})")
        else:
            st = src.lstat()
            seconds = settings.delete_delay()
            delay = hours(seconds)
            with db.connect() as conn:  # one transaction: the copy is done and the original is in the trash
                conn.execute("UPDATE jobs SET dest = ? WHERE id = ?", (dest_rel, job_id))
                db.mark(src_rel, src_is_dir, st.st_size, int(st.st_mtime), seconds, conn)
                db.copy_checked(src_rel, dest_rel, conn)
                finish_job(conn, job_id, "done", f"Moved. The original is in the trash for {delay}." + replaced)
            log(f"moved {src_rel} → {dest_rel} ({human(total)}); the original is in the trash for {delay}")
    except Cancelled:
        if dest is not None and state["created"]:
            remove_partial(dest)
        with db.connect() as conn:
            finish_job(conn, job_id, "cancelled", "Cancelled.")
        log(f"cancelled {verb} of {src_rel}")
    except (OSError, ValueError) as exc:
        if dest is not None and state["created"]:
            remove_partial(dest)
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_job(conn, job_id, "failed", f"Couldn’t {verb}: {reason}.")
        log(f"could not {verb} {src_rel}: {reason}")


def recover_jobs() -> None:
    """Jobs cut short by a restart: finish the bookkeeping or clean up, and report them."""
    with db.connect() as conn:
        jobs = conn.execute("SELECT * FROM jobs WHERE status IN ('running', 'cancelling')").fetchall()
    for job in jobs:
        src = ROOT / job["src"]
        dest = ROOT / job["dest"] if job["dest"] else None
        src_there = src.exists() or src.is_symlink()
        if job["kind"] == "restore":  # back in its place or not: recover_trash sees to a slot left empty
            with db.connect() as conn:
                if not src_there:
                    conn.execute("DELETE FROM marks WHERE rel = ? AND origin != ''", (job["src"],))
                finish_job(conn, job["id"], "failed" if src_there else "done",
                           "Interrupted by a restart. Try again." if src_there else "Restored.")
            continue
        if job["kind"] == "edit":
            recover_edit(job)
            continue
        if job["kind"] == "rename":  # one rename: done or not, nothing to clean up
            done = not src_there and dest is not None and (dest.exists() or dest.is_symlink())
            with db.connect() as conn:
                if done:
                    db.rename_marks(job["src"], job["dest"], conn)
                    db.rename_origins(job["src"], job["dest"], conn)
                    db.rename_shrinks(job["src"], job["dest"], conn)
                finish_job(conn, job["id"], "done" if done else "failed", "Renamed." if done else "Interrupted by a restart. Try again.")
            continue
        moved = dest
        if job["replace"]:  # dest is a copy's hidden name; a move goes straight to its place
            moved = ROOT / job["dest_dir"] / src.name
        if job["kind"] == "move" and moved is not None and not src_there and (moved.exists() or moved.is_symlink()):
            with db.connect() as conn:
                db.rename_marks(job["src"], rel_of(moved), conn)
                db.rename_origins(job["src"], rel_of(moved), conn)
                finish_job(conn, job["id"], "done", "Moved.")
            continue
        if dest is not None and src_there:
            remove_partial(dest)
        with db.connect() as conn:
            finish_job(conn, job["id"], "failed", "Interrupted by a restart. Try again.")
        log(f"{job['kind']} of {job['src']} was interrupted by a restart")


def claim_job():
    with db.connect() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE status = 'pending' AND kind IN ('copy', 'move') ORDER BY id LIMIT 1").fetchone()
        if job and conn.execute("UPDATE jobs SET status = 'running' WHERE id = ? AND status = 'pending'",
                                (job["id"],)).rowcount:
            return job
    return None


def transfer_loop() -> None:
    while True:
        try:
            job = None if settings.get("read_only") else claim_job()
            if job is None:
                time.sleep(1)
                continue
            run_job(job)
        except Exception as exc:  # keep going with the next job
            log(f"error in copy or move: {exc!r}")
            time.sleep(5)


# ---- Rename, edit, delete and restore -------------------------------------------------
# The web app queues a rename, an edit or a restore and waits for it, so this thread picks them up within a
# fraction of a second, apart from the copies and moves (which can take hours), and moves deleted
# items to the trash folder. An item is renamed only within its own folder and never over another one.

def rename_problem(src: Path, src_rel: str, dest: Path, dest_rel: str) -> str | None:
    """Why src can't be renamed to dest now, or None. The web app checked the same before queueing."""
    if not src.exists() and not src.is_symlink():
        return "it's no longer there"
    if dest.parent != src.parent or dest.name in ("", ".", ".."):
        return "that isn't a name in the same folder"
    if in_trash(src_rel):
        return "it's in the trash"
    if not os.access(src.parent, os.W_OK):
        return "its folder is read-only"
    if is_real_dir(src) and volumes.has_volume(src):
        return "it has a mounted volume inside"
    if dest.exists() or dest.is_symlink():
        # A change of capitals only, on a disk that ignores them, finds the item itself: fine.
        if not os.path.samestat(src.lstat(), dest.lstat()):
            return f"there's already something called “{dest.name}” in that folder"
    return db.in_use(src_rel)


def run_rename(job) -> None:
    job_id, src_rel, dest_rel = job["id"], job["src"], job["dest"]
    try:
        src, dest = target_for(src_rel), target_for(dest_rel)
        with FILES_LOCK:
            problem = rename_problem(src, src_rel, dest, dest_rel)
            if problem:
                raise ValueError(problem)
            os.rename(src, dest)
            with db.connect() as conn:  # the trash and the potato queue follow the new name
                db.rename_marks(src_rel, dest_rel, conn)
                db.rename_origins(src_rel, dest_rel, conn)
                db.rename_shrinks(src_rel, dest_rel, conn)
                finish_job(conn, job_id, "done", "Renamed.")
        log(f"renamed {src_rel} → {dest.name}")
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_job(conn, job_id, "failed", f"Couldn’t rename it: {reason}.")
        log(f"could not rename {src_rel} to {os.path.basename(dest_rel)}: {reason}")


def edit_names(job) -> tuple[Path, Path, Path]:
    """The file an edit changes, and the hidden names the new and the old version have for a moment."""
    src = target_for(job["src"])
    return src, src.with_name(f".potato-edit-{job['id']}.new"), src.with_name(f".potato-edit-{job['id']}.old")


def run_edit(job) -> None:
    """Change lines of a text file. The new version is complete before it takes the old one's place."""
    job_id, rel = job["id"], job["src"]
    new = None
    try:
        asked = json.loads(job["data"])
        src, new_path, old = edit_names(job)
        with FILES_LOCK:
            if src.is_symlink() or not src.is_file():
                raise ValueError("It's no longer there.")
            if in_trash(rel):
                raise ValueError("It's in the trash. Restore it first.")
            busy = db.in_use(rel)
            if busy:
                raise ValueError(busy)
            data = src.read_bytes()
            if texts.version(data) != asked["version"]:
                raise ValueError(texts.CHANGED)
            out = texts.edit(data, src.suffix, asked["changes"])
            new = new_path
            with open(new, "xb") as f:
                f.write(out)
                f.flush()
                os.fsync(f.fileno())
            try:
                shutil.copymode(src, new)
            except OSError:
                pass  # some file systems refuse
            os.rename(src, old)
            try:
                os.rename(new, src)
            except OSError:
                os.rename(old, src)
                raise
            new = None
            old.unlink()
            with db.connect() as conn:
                conn.execute("UPDATE jobs SET data = ? WHERE id = ?", (texts.version(out), job_id))
                finish_job(conn, job_id, "done", "Saved.")
        count = len(asked["changes"])
        log(f"edited {rel}: " + (f"line {asked['changes'][0][0] + 1}" if count == 1 else f"{count} lines"))
    except (OSError, ValueError) as exc:
        if new is not None:
            remove_partial(new)
        reason = str(exc) if isinstance(exc, ValueError) else f"Couldn’t save it: {exc.strerror or exc}."
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET data = NULL WHERE id = ?", (job_id,))
            finish_job(conn, job_id, "failed", reason)
        log(f"could not edit {rel}: {reason}")


def recover_edit(job) -> None:
    """An edit cut short by a restart: the file is either as it was or changed, never half of it."""
    done = False
    try:
        src, new, old = edit_names(job)
        if old.is_file():
            done = True
            if not (src.exists() or src.is_symlink()):  # stopped between the two renames
                done = new.is_file()
                os.rename(new if done else old, src)
            if old.is_file():
                old.unlink()
        if new.is_file():
            new.unlink()
    except (OSError, ValueError) as exc:
        log(f"could not tidy up after an edit of {job['src']}: {exc}")
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET data = NULL WHERE id = ?", (job["id"],))
        finish_job(conn, job["id"], "done" if done else "failed", "Saved." if done else "Interrupted by a restart. Try again.")


def claim_rename(read_only: bool = False):
    """The next rename, restore or edit. Read-only mode only lets restores through."""
    kinds = "('restore')" if read_only else "('rename', 'restore', 'edit')"
    with db.connect() as conn:
        job = conn.execute(f"SELECT * FROM jobs WHERE status = 'pending' AND kind IN {kinds} ORDER BY id LIMIT 1").fetchone()
        if job and conn.execute("UPDATE jobs SET status = 'running' WHERE id = ? AND status = 'pending'",
                                (job["id"],)).rowcount:
            return job
    return None


def rename_loop() -> None:
    while True:
        try:
            read_only = bool(settings.get("read_only"))
            for row in [] if read_only else db.to_move():
                move_to_trash(row)
            job = claim_rename(read_only)
            if job is None:
                time.sleep(0.25)
                continue
            {"restore": run_restore, "rename": run_rename, "edit": run_edit}[job["kind"]](job)
        except Exception as exc:  # keep going with the next one
            log(f"error in rename: {exc!r}")
            time.sleep(5)


# ---- Potato: shrinking videos ---------------------------------------------------
# One video at a time, on its own thread so copies and moves don't wait behind hours-long
# encodes. The video is copied into the work folder (on the cache drive) and encoded there at
# the lowest CPU priority, so the array disk can rest and other apps come first. The original
# stays in place and playable throughout. When the new file checks out, it's copied next to the
# original under a hidden temporary name; then the original goes to the trash folder (the usual
# delay applies), and the new file takes its name. Where there can't be a trash folder, the
# original waits next to it as "name.old".

PAUSE_POLL = 2   # seconds between looks at the switch while paused


class ShrinkProgress:
    """Saves a shrink's stage and progress every few seconds, and notices a request to cancel."""

    def __init__(self, shrink_id: int):
        self.id, self.last = shrink_id, 0.0

    def update(self, stage: str, fraction: float, speed: str | None = None, force: bool = False) -> bool:
        """Save where it is, unless that was done moments ago (then False)."""
        if not force and time.monotonic() - self.last < 2:
            return False
        self.last = time.monotonic()
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET stage = ?, progress = ?, speed = ? WHERE id = ?",
                         (stage, round(min(max(fraction, 0.0), 1.0), 4), speed, self.id))
        self.check_cancelled()
        return True

    def check_cancelled(self) -> None:
        with db.connect() as conn:
            status = conn.execute("SELECT status FROM shrinks WHERE id = ?", (self.id,)).fetchone()[0]
        if status == "cancelling":
            raise Cancelled()

    def update_or_pause(self, stage: str, fraction: float, speed: str | None = None,
                        proc: subprocess.Popen | None = None) -> None:
        """update(), and while potato is switched off, wait here with ffmpeg (proc) frozen where it is."""
        if not self.update(stage, fraction, speed) or settings.get("shrink_on"):
            return
        if proc:
            proc.send_signal(signal.SIGSTOP)
        try:
            self.update("paused", fraction, force=True)
            while not settings.get("shrink_on"):
                time.sleep(PAUSE_POLL)
                self.check_cancelled()
        finally:
            if proc:
                proc.send_signal(signal.SIGCONT)   # also when cancelled: a frozen ffmpeg can't stop
        self.update(stage, fraction, speed, force=True)


def copy_file(src: Path, dest: Path, report) -> None:
    """Copy one file to a new name (never over an existing one), reporting the fraction done."""
    total, done = src.stat().st_size, 0
    with open(src, "rb") as fin, open(dest, "xb") as fout:
        while chunk := fin.read(CHUNK):
            fout.write(chunk)
            done += len(chunk)
            report(done / total if total else 1.0)
        fout.flush()
        os.fsync(fout.fileno())


def encode(cmd: list[str], seconds: float, progress: ShrinkProgress) -> None:
    """Run ffmpeg on the CPUs and at the priority set in Options, following its progress.
    Cancelling stops it."""
    cpus, nice = settings.shrink_cpus(), settings.shrink_nice()

    def limit():
        if cpus:
            os.sched_setaffinity(0, cpus)
        if nice:
            os.nice(nice)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=limit)
    errors: list[str] = []
    reader = threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)
    reader.start()
    position, speed = 0.0, None
    try:
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                position = int(value) / 1e6
            elif key == "speed" and value not in ("N/A", ""):
                speed = value
            elif key == "progress":
                progress.update_or_pause("encoding", position / seconds if seconds else 0, speed, proc)
        proc.wait()
    except BaseException:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise
    reader.join(timeout=5)
    if proc.returncode != 0:
        last = [e.strip() for e in errors if e.strip()]
        raise ValueError("ffmpeg stopped: " + (last[-1] if last else f"exit code {proc.returncode}"))


def rel_of(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def in_trash(rel: str) -> bool:
    marks = db.active_marks()
    while rel:
        if rel in marks:
            return True
        rel = os.path.dirname(rel)
    return False


def old_name(src: Path) -> Path:
    """name.old, or name.1.old, name.2.old... whichever is free."""
    n = 0
    while True:
        candidate = src.parent / (f"{src.name}.old" if n == 0 else f"{src.name}.{n}.old")
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        n += 1


def finish_shrink(conn, shrink_id: int, status: str, note: str, **fields) -> None:
    sets = "".join(f", {key} = ?" for key in fields)
    conn.execute(f"UPDATE shrinks SET status = ?, note = ?, finished_at = ?, stage = NULL, speed = NULL{sets} WHERE id = ?",
                 (status, note, int(time.time()), *fields.values(), shrink_id))
    if status == "done":
        db.count_shrink(conn, shrink_id)


def keep_checked(src: str, old: str, final: str, conn) -> None:
    """What was marked as checked about a shrunk video goes for the new file, and for its original in the trash."""
    db.copy_checked(src, old, conn)
    if final != src:
        db.copy_checked(src, final, conn)
        db.forget_item(src, conn)


def percent_saved(before: int, after: int) -> str:
    return f"{100 * (before - after) / before:.0f}%" if before else "0%"


def run_shrink(job) -> None:
    shrink_id, src_rel = job["id"], job["src"]
    progress = ShrinkProgress(shrink_id)
    jobdir = temp = old = src = slot = None
    swapped = False
    try:
        opts, min_saving = presets.from_job(job["options"])
        src = target_for(src_rel)
        if src.is_symlink() or not src.is_file():
            raise ValueError("it's no longer there")
        if in_trash(src_rel):
            raise ValueError("it's in the trash")
        if not os.access(src.parent, os.W_OK):
            raise ValueError("its folder is read-only")
        problem = media.work_ready()
        if problem:
            raise ValueError(problem)
        # Checked on the original first, so a video that would be left alone isn't copied for nothing.
        lean = float(settings.get("shrink_lean_mbps"))
        reason = media.skip_reason(media.probe(src), opts, lean)
        if reason:
            with db.connect() as conn:
                finish_shrink(conn, shrink_id, "skipped", reason)
            log(f"skipped shrinking {src_rel}: {reason}")
            return
        before = src.stat()
        need = before.st_size * 2 + 2**30
        with RUNNING_LOCK:   # room the other videos being shrunk at the same time will still use
            others = sum(size for sid, size in RUNNING.items() if sid != shrink_id)
            free = shutil.disk_usage(media.WORK).free - others
            if free < need:
                raise ValueError(f"not enough room in the work folder ({human(max(free, 0))} free"
                                 + (" after the other videos being shrunk" if others else "")
                                 + f", it needs about {human(before.st_size * 2)})")
            RUNNING[shrink_id] = need
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET src_size = ?, started_at = ? WHERE id = ?",
                         (before.st_size, int(time.time()), shrink_id))
        cpus = settings.shrink_cpus()
        hw = None
        if settings.get("shrink_hardware") == "auto":
            hw = (hardware.load() or {}).get(opts["codec"])
        log(f"shrinking {src_rel} ({human(before.st_size)}) with {opts['name']}: {presets.describe(opts)}; "
            f"at least {min_saving:g}% smaller; on {hw['name'] + ' (' + hw['encoder'] + ')' if hw else 'the CPU'}; "
            f"CPUs {settings.cpu_text(cpus) if cpus else 'all'}, "
            f"priority {settings.PRIORITIES[settings.get('shrink_priority')][0].lower()}")

        jobdir = Path(tempfile.mkdtemp(prefix=f"potato-{shrink_id}-", dir=media.WORK))  # always a new folder
        work_src = jobdir / ("source" + src.suffix.lower())
        progress.update("copying", 0, force=True)
        copy_file(src, work_src, lambda f: progress.update_or_pause("copying", f))
        info = media.probe(work_src)
        reason = media.skip_reason(info, opts, lean)
        if reason:
            with db.connect() as conn:
                finish_shrink(conn, shrink_id, "skipped", reason)
            log(f"skipped shrinking {src_rel}: {reason}")
            return

        out_name = media.output_name(src.name)
        work_out = jobdir / ("new" + os.path.splitext(out_name)[1])
        progress.update("encoding", 0, force=True)
        try:
            encode(media.command(info, work_src, work_out, opts, hw), media.duration(info), progress)
        except ValueError as exc:
            if not hw:
                raise
            # The graphics chip couldn't do this one (an unusual format, say): do it on the CPU.
            log(f"{hw['name']} couldn't shrink {src_rel} ({exc}); doing it on the CPU instead")
            hw = None
            work_out.unlink(missing_ok=True)
            progress.update("encoding", 0, force=True)
            encode(media.command(info, work_src, work_out, opts), media.duration(info), progress)
        progress.update("checking", 0, force=True)
        media.check_output(info, media.probe(work_out))
        new_size = work_out.stat().st_size
        if new_size > before.st_size * (1 - min_saving / 100):
            note = (f"Not worth it: the new file would be {human(new_size)}, "
                    + (f"only {percent_saved(before.st_size, new_size)} smaller." if new_size < before.st_size else "no smaller.")
                    + " The original was kept.")
            with db.connect() as conn:
                finish_shrink(conn, shrink_id, "skipped", note, new_size=new_size)
            log(f"skipped shrinking {src_rel}: {note}")
            return

        while settings.get("read_only"):  # don't swap files while read-only mode is on
            progress.update("waiting", 0, force=True)
            time.sleep(5)
        src = target_for(src_rel)
        now_st = src.stat() if src.is_file() and not src.is_symlink() else None
        if now_st is None or (now_st.st_size, now_st.st_mtime) != (before.st_size, before.st_mtime) or in_trash(src_rel):
            raise ValueError("it changed or moved while being shrunk, so it was left as it is")
        folder = src.parent
        final = folder / out_name
        if out_name != src.name and (final.exists() or final.is_symlink()):
            final = free_name(folder, out_name, False)
        try:
            with FILES_LOCK:
                slot = new_slot(src)
            old = slot / src.name
        except OSError as exc:
            log(f"no trash folder for {src_rel}, so its original waits next to it: {exc}")
            old = old_name(src)
        temp = folder / f".potato-{shrink_id}-{out_name}.part"
        with db.connect() as conn:
            conn.execute("UPDATE shrinks SET temp = ?, old = ?, dest = ? WHERE id = ?",
                         (rel_of(temp), rel_of(old), rel_of(final), shrink_id))
        progress.update("replacing", 0, force=True)
        copy_file(work_out, temp, lambda f: progress.update("replacing", f))
        if temp.stat().st_size != new_size:
            raise ValueError("the new file didn't copy over completely")
        keep_times(src, temp)
        # The swap: two renames on the same volume, not cancellable.
        try:
            os.rename(src, old)
        except OSError as exc:
            if slot is None or exc.errno != errno.EXDEV:
                raise
            slot, empty, old = None, slot, old_name(src)
            with db.connect() as conn:
                conn.execute("UPDATE shrinks SET old = ? WHERE id = ?", (rel_of(old), shrink_id))
            with FILES_LOCK:
                drop_slot(empty)
            os.rename(src, old)
        swapped = True
        os.rename(temp, final)
        temp = None
        saved = percent_saved(before.st_size, new_size)
        note = (f"Saved {saved}: {human(before.st_size)} → {human(new_size)}"
                + (f", on {hw['name']}" if hw else "") + f". The original is in the trash{'' if slot else f' as “{old.name}”'}.")
        with db.connect() as conn:
            db.mark(rel_of(old), False, before.st_size, int(before.st_mtime), settings.delete_delay(), conn,
                    origin=rel_of(src) if slot else "")
            keep_checked(src_rel, rel_of(old), rel_of(final), conn)
            finish_shrink(conn, shrink_id, "done", note, new_size=new_size)
        renamed = f" → {final.name}" if final.name != src.name else ""
        log(f"shrank {src_rel}{renamed}: {human(before.st_size)} → {human(new_size)} (saved {saved}); "
            f"the original is in the trash" + ("" if slot else f" as {old.name}"))
    except Cancelled:
        with db.connect() as conn:
            finish_shrink(conn, shrink_id, "cancelled", "Cancelled. The original was left as it is.")
        log(f"cancelled shrinking {src_rel}")
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        if swapped and temp is not None and old is not None and src is not None:
            try:  # the new file couldn't take the name: put the original back
                os.rename(old, src)
            except OSError as undo:
                log(f"could not put {old} back as {src}: {undo}")
        reason = getattr(exc, "strerror", None) or str(exc)
        with db.connect() as conn:
            finish_shrink(conn, shrink_id, "failed", f"Couldn’t shrink it: {reason}. The original was left as it is.")
        log(f"could not shrink {src_rel}: {reason}")
    finally:
        if temp is not None and (temp.exists() or temp.is_symlink()):
            remove_partial(temp)
        if slot is not None:
            with FILES_LOCK:
                drop_slot(slot)  # only if the original isn't in it
        if jobdir is not None:
            shutil.rmtree(jobdir, ignore_errors=True)
        with RUNNING_LOCK:
            RUNNING.pop(shrink_id, None)


def is_jobdir(path: Path) -> bool:
    """Whether a folder in the work folder is one run_shrink() made: by its name and what's in it."""
    return (re.fullmatch(r"potato-\d+(-\w+)?", path.name) is not None and is_real_dir(path)
            and all(p.stem in ("source", "new") and not is_real_dir(p) for p in path.iterdir()))


def recover_shrinks() -> None:
    """Shrinks cut short by a restart: finish a swap that was under way, or start over."""
    if media.work_ready() is None:
        for leftover in media.WORK.glob("potato-*"):
            if is_jobdir(leftover):  # nothing else in the work folder is potato's
                shutil.rmtree(leftover, ignore_errors=True)
    with db.connect() as conn:
        jobs = conn.execute("SELECT * FROM shrinks WHERE status IN ('running', 'cancelling')").fetchall()
    for job in jobs:
        src = ROOT / job["src"]
        temp = ROOT / job["temp"] if job["temp"] else None
        old = ROOT / job["old"] if job["old"] else None
        final = ROOT / job["dest"] if job["dest"] else None
        # job["old"] is a name that was free when chosen, so if it exists the original was renamed to it.
        if old is not None and old.is_file() and final is not None:
            if temp is not None and temp.is_file() and not final.exists():
                os.rename(temp, final)  # crashed between the two renames
            if final.is_file() and not (temp is not None and temp.exists()):
                st = old.stat()
                moved = volumes.is_trash(job["old"])
                with db.connect() as conn:
                    db.mark(job["old"], False, st.st_size, int(st.st_mtime), settings.delete_delay(), conn,
                            origin=job["src"] if moved else "")
                    keep_checked(job["src"], job["old"], job["dest"], conn)
                    finish_shrink(conn, job["id"], "done", "Finished after a restart. The original is in the trash"
                                  + ("." if moved else f" as “{old.name}”."),
                                  new_size=final.stat().st_size)
                log(f"finished shrinking {job['src']} after a restart")
                continue
        if temp is not None and temp.exists() and src.exists():
            remove_partial(temp)
        with db.connect() as conn:
            if job["status"] == "cancelling":
                finish_shrink(conn, job["id"], "cancelled", "Cancelled. The original was left as it is.")
            else:
                conn.execute("UPDATE shrinks SET status = 'pending', stage = NULL, progress = 0, speed = NULL, "
                             "temp = NULL, old = NULL, dest = NULL, note = 'Interrupted by a restart; starting over.' WHERE id = ?",
                             (job["id"],))
        log(f"shrinking {job['src']} was interrupted by a restart" + ("" if job["status"] == "cancelling" else "; it will start over"))


def claim_shrink():
    with db.connect() as conn:
        job = conn.execute("SELECT * FROM shrinks WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
        if job and conn.execute("UPDATE shrinks SET status = 'running', note = NULL WHERE id = ? AND status = 'pending'",
                                (job["id"],)).rowcount:
            return conn.execute("SELECT * FROM shrinks WHERE id = ?", (job["id"],)).fetchone()  # a rename may have changed src
    return None


# Videos being shrunk now: shrink id → bytes they may still need in the work folder.
RUNNING: dict[int, int] = {}
RUNNING_LOCK = threading.Lock()
STARTED: set[int] = set()   # every video with a thread, including ones that haven't reserved room yet


def shrink_one(job) -> None:
    try:
        run_shrink(job)
    except Exception as exc:  # keep going with the next video
        log(f"error in potato: {exc!r}")
    finally:
        with RUNNING_LOCK:
            RUNNING.pop(job["id"], None)
        STARTED.discard(job["id"])



def shrink_loop() -> None:
    """Start videos one after another, up to "Videos at a time" at once."""
    found = hardware.detect_and_save()
    log("graphics chip: " + hardware.describe(found))
    was_on = was_open = True
    while True:
        try:
            is_on = settings.get("shrink_on")
            if is_on != was_on:
                log("potato: switched on: shrinking videos again" if is_on
                    else "potato: switched off: the video being shrunk pauses and new ones wait")
                was_on = is_on
            if not is_on:
                time.sleep(2)
                continue
            if settings.get("read_only") or len(STARTED) >= int(settings.get("shrink_jobs")):
                time.sleep(2)
                continue
            is_open = settings.shrink_window_open()
            if is_open != was_open:
                window = f"{settings.get('shrink_from')} to {settings.get('shrink_until')}"
                log(f"potato: the set times began ({window}): starting videos again" if is_open
                    else f"potato: outside the set times ({window}): new videos wait")
                was_open = is_open
            if not is_open:
                time.sleep(10)
                continue
            job = claim_shrink()
            if job is None:
                time.sleep(2)
                continue
            STARTED.add(job["id"])
            threading.Thread(target=shrink_one, args=(job,), daemon=True).start()
            time.sleep(1)
        except Exception as exc:
            log(f"error in potato: {exc!r}")
            time.sleep(5)


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with db.connect() as conn:
        # A delete cut short by a restart is picked up again.
        conn.execute("UPDATE marks SET status = 'pending' WHERE status = 'deleting'")
    log(f"started: data {ROOT}, database {db.DB_PATH}, delay {hours(settings.delete_delay())}, poll {POLL_SECONDS} s")
    for problem in settings.problems():
        log(f"could not use {problem}")
    recover_jobs()
    recover_shrinks()
    recover_trash()
    threading.Thread(target=transfer_loop, daemon=True).start()
    threading.Thread(target=rename_loop, daemon=True).start()
    threading.Thread(target=shrink_loop, daemon=True).start()
    next_look = 0.0
    while True:
        try:
            run_once()
            if time.monotonic() >= next_look:
                next_look = time.monotonic() + LOOK_IN_TRASH_EVERY
                take_in()
        except Exception as exc:  # keep running; the next poll tries again
            log(f"error: {exc!r}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
