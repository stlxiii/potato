"""Detect mode: a slow look through the library, at the lowest priority, for things that need fixing.

It runs as its own process (started by run.py) and only reads: it lists folders and saves what it
finds in the database, where the web app picks it up to highlight items in yellow. Each check is a
switch in Options, and all of them start off.

The folder open on screen goes first: opening a page in potato looks at that folder and the ones
inside it straight away. A background pass then goes through everything, now and then. A folder
whose change time is the same as last time isn't listed again (its subfolders are remembered), so
later passes cost little. Unraid's shares don't always update a folder's time when a file lands on
another disk, so the first pass after a start, and one a day after that, lists every folder anyway.
"""
import json
import os
import re
import stat
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import db
import media
import settings

ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
PACE = 0.05                # pause after listing a folder, so the disks get a rest
FAST_FOLDERS = 300         # folders listed without that pause after a page is opened
FOCUS_FOLDERS = 2000       # folders looked at for an opened page; the background pass does the rest
PASS_EVERY = 15 * 60       # seconds between background passes
RELIST_EVERY = 24 * 3600   # a background pass that lists every folder, changed or not
FOCUS_FRESH = 120          # an opened page older than this is left to the background pass
LOOK_EVERY = 0.5           # how often a pass checks for a newly opened page or changed options

PARTIAL = re.compile(r"\.part$", re.I)


def subtitles_without_video(files: list[str], dirs: list[str]) -> dict[str, str]:
    """Subtitles no video in the folder is named like, as Plex pairs them: Movie.en.forced.srt
    goes with Movie.mkv."""
    videos = [os.path.splitext(f)[0].lower() for f in files if os.path.splitext(f)[1].lower() in media.VIDEO_EXTS]
    found = {}
    for name in files:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in media.SUBTITLE_EXTS:
            continue
        stem = stem.lower()
        if not any(stem == v or stem.startswith(v + ".") for v in videos):
            found[name] = ""
    return found


def partial_files(files: list[str], dirs: list[str]) -> dict[str, str]:
    """Files whose name ends in .part (movie.mkv.part), left by an unfinished download. Not
    episodes called "Part 1" (Show.S01E01.Part.1.mkv) or archive volumes (movie.part01.rar)."""
    return {name: "" for name in files if PARTIAL.search(name)}


@dataclass(frozen=True)
class Check:
    option: str                                               # its switch in Options
    find: Callable[[list[str], list[str]], dict[str, str]]    # (files, folders) → {name: detail}
    message: str                                              # shown in the item's sheet


CHECKS = {
    "subtitles": Check("detect_subtitles", subtitles_without_video,
                       "Subtitle without a video: no video in this folder has a name it matches, "
                       "so Plex won’t pair them."),
    "partial": Check("detect_partial", partial_files,
                     "Partial download: the name ends in “.part”, so it may not have finished."),
}


def enabled() -> list[str]:
    """The checks to run, in a fixed order; none while detect mode is off."""
    if not settings.get("detect"):
        return []
    return sorted(cid for cid, check in CHECKS.items() if settings.get(check.option))


def log(message: str) -> None:
    print(f"[worker {datetime.now():%Y-%m-%d %H:%M:%S}] detect: {db.one_line(message)}", flush=True)


def child(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name


def list_folder(path: Path) -> tuple[list[str], list[str]] | None:
    """The files and the subfolders in a folder, or None when it's gone or can't be read.
    Hidden folders and links to folders aren't gone into."""
    files, dirs = [], []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if not entry.name.startswith("."):
                            dirs.append(entry.name)
                    elif entry.is_file():
                        files.append(entry.name)
                except OSError:
                    continue
    except OSError:
        return None
    return files, dirs


def visit(rel: str, checks: list[str], relist: bool) -> tuple[list[str], bool]:
    """Look at one folder: run the checks on it unless it's unchanged since last time. Returns its
    subfolders and whether it was listed."""
    path = ROOT / rel if rel else ROOT
    sig = ",".join(checks)
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        st = None
    if st is None or not stat.S_ISDIR(st.st_mode):
        db.detect_forget(rel)
        return [], False
    known = db.detect_folder(rel)
    if not relist and known and known["mtime_ns"] == st.st_mtime_ns and known["checks"] == sig:
        return [child(rel, d) for d in json.loads(known["dirs"])], False
    listing = list_folder(path)
    if listing is None:
        db.detect_forget(rel)
        return [], True
    files, dirs = listing
    found = [(child(rel, name), cid, detail)
             for cid in checks for name, detail in CHECKS[cid].find(files, dirs).items()]
    gone = set(json.loads(known["dirs"])) - set(dirs) if known else set()
    db.detect_save(rel, st.st_mtime_ns, sig, dirs, found, [child(rel, g) for g in gone])
    return [child(rel, d) for d in dirs], True


class Interrupted(Exception):
    pass


def walk(queue: deque, checks: list[str], relist: bool, interrupted: Callable[[], bool],
         fast: int = 0, limit: int | None = None, start: str | None = None, counter: dict | None = None) -> int:
    """Go through the folders in queue and everything inside them, breadth first, taking folders
    off the queue as it goes (so a stopped pass can carry on later). The start folder is always
    listed. Raises Interrupted when a page is opened or the options change; returns how many
    folders were looked at, and adds them to counter["looked"] as it goes."""
    looked = listed = 0
    next_look = time.monotonic() + LOOK_EVERY
    while queue and (limit is None or looked < limit):
        if time.monotonic() >= next_look:
            if interrupted():
                raise Interrupted
            next_look = time.monotonic() + LOOK_EVERY
        rel = queue.popleft()
        subfolders, did_list = visit(rel, checks, relist or rel == start)
        queue.extend(subfolders)
        looked += 1
        if counter is not None:
            counter["looked"] += 1
        if did_list:
            listed += 1
            if listed > fast:
                time.sleep(PACE)
    return looked


def lower_priority() -> None:
    """The lowest CPU priority, and disk time only when nothing else wants it."""
    os.nice(19)
    try:
        subprocess.run(["ionice", "-c", "3", "-p", str(os.getpid())], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def main() -> None:
    lower_priority()
    handled = 0.0             # when the last opened page we looked at was opened
    background = None         # folders left in the current background pass
    bg_checks, bg_relist, bg_started, bg_count = [], False, 0.0, {"looked": 0}
    last_pass = last_relist = None
    was_on = False
    while True:
        try:
            checks = enabled()
            if not checks:
                if was_on:
                    log("stopped: detect mode or every check was turned off")
                was_on, background = False, None
                time.sleep(2)
                continue
            if not was_on:
                log("looking for: " + ", ".join(settings.BY_KEY[CHECKS[c].option].label.lower() for c in checks))
                was_on, last_pass = True, None

            def interrupted() -> bool:
                focus = db.detect_focus()
                return (focus is not None and focus["at"] > handled) or enabled() != checks

            focus = db.detect_focus()
            if focus is not None and focus["at"] > handled:
                handled = focus["at"]
                if time.time() - focus["at"] < FOCUS_FRESH:
                    walk(deque([focus["rel"]]), checks, False, interrupted,
                         fast=FAST_FOLDERS, limit=FOCUS_FOLDERS, start=focus["rel"])
                continue
            now = time.monotonic()
            if background is not None and bg_checks != checks:
                background = None  # the checks changed: start over
            if background is None and (last_pass is None or now - last_pass > PASS_EVERY):
                background, bg_checks, bg_started, bg_count = deque([""]), checks, now, {"looked": 0}
                bg_relist = last_relist is None or now - last_relist > RELIST_EVERY
            if background is not None:
                walk(background, checks, bg_relist, interrupted, counter=bg_count)
                last_pass = time.monotonic()
                if bg_relist:
                    last_relist = last_pass
                background = None
                log(f"looked through {bg_count['looked']} folders in {last_pass - bg_started:.0f} s: "
                    f"{db.detect_count(checks)} items to fix")
                continue
            time.sleep(1)
        except Interrupted:
            continue
        except Exception as exc:  # keep going: a bad folder or a busy database must not stop it
            log(f"could not finish a look: {exc!r}")
            time.sleep(30)


if __name__ == "__main__":
    main()
