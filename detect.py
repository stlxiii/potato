"""Detect mode: a slow look through the library, at the lowest priority, for things that need fixing.

It runs as its own process (started by run.py) and only reads: it lists folders and saves what it
finds in the database, where the web app picks it up to highlight items in yellow. Each check is a
switch in Options, and all of them start off.

The folder open on screen goes first: opening a page in potato looks at that folder and the ones
inside it straight away. A background pass then goes through everything, now and then. A folder
whose change time is the same as last time isn't listed again (its subfolders are remembered), so
later passes cost little. Unraid's shares don't always update a folder's time when a file lands on
another disk, so the first pass after a start, and one a day after that, lists every folder anyway.

Names are enough for every check but one: videos without subtitles. Those with no subtitle file next
to them are opened one at a time, whenever there's nothing else to look at, and what was seen is kept
until the video changes.

Items in potato's trash count as already gone: they're never flagged, and a video in the trash
doesn't go with a subtitle. Trashing or restoring something has its folder looked at again.
"""
import fnmatch
import json
import os
import re
import stat
import subprocess
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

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
OPEN_PAUSE = 0.5           # pause after opening a video to look for subtitles inside
OPEN_TIMEOUT = 60          # seconds to open one, with a sleeping disk in mind
FOCUS_VIDEOS = 50          # videos opened for an opened page before the background pass carries on
RETRY_UNREADABLE = 24 * 3600   # how long before a video that couldn't be read is tried again
LOOK_EVERY = 0.5           # how often a pass checks for a newly opened page or changed options

PARTIAL = re.compile(r"\.part$", re.I)
SEASON = re.compile(r"season (\d{1,2})(?!\d)", re.I)  # at the start of a folder's name
EPISODE = re.compile(r"(?<![a-z0-9])s(\d{1,4})e\d", re.I)    # S02E05 in a file's name, for its season


# A check looks at one folder at a time: find(files, subfolders, the folder's own name) gives the
# names in it that need fixing, with "" standing for the folder itself.

def subtitles_without_video(files: list[str], dirs: list[str], name: str = "",
                            exts=media.SUBTITLE_EXTS) -> dict[str, str]:
    """Subtitles (files ending in exts) no video in the folder is named like, as Plex pairs them:
    Movie.en.forced.srt goes with Movie.mkv."""
    videos = [os.path.splitext(f)[0].lower() for f in files if os.path.splitext(f)[1].lower() in media.VIDEO_EXTS]
    found = {}
    for name in files:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in exts:
            continue
        stem = stem.lower()
        if not any(stem == v or stem.startswith(v + ".") for v in videos):
            found[name] = ""
    return found


def partial_files(files: list[str], dirs: list[str], name: str = "") -> dict[str, str]:
    """Files whose name ends in .part (movie.mkv.part), left by an unfinished download. Not
    episodes called "Part 1" (Show.S01E01.Part.1.mkv) or archive volumes (movie.part01.rar)."""
    return {name: "" for name in files if PARTIAL.search(name)}


def wrong_season(files: list[str], dirs: list[str], name: str = "",
                 exts=media.SUBTITLE_EXTS) -> dict[str, str]:
    """In a folder called Season 2 (or Season 02, or Season 2 (2010)), videos and subtitles named for
    another season, like S03E05. Names without an S00E00 number (2x05, 05 Title) are left alone."""
    folder = SEASON.match(name)
    if not folder:
        return {}
    kinds, season, found = media.VIDEO_EXTS.union(exts), int(folder[1]), {}
    for f in files:
        if os.path.splitext(f)[1].lower() in kinds:
            named = {int(n) for n in EPISODE.findall(f)}
            if named and season not in named:
                found[f] = ""
    return found


def without_subtitle_file(files: list[str], dirs: list[str], name: str = "",
                          exts=media.SUBTITLE_EXTS) -> dict[str, str]:
    """Videos no subtitle file in the folder is named like. A subtitle goes with the video that has the
    longest name it matches, and one named .forced doesn't count."""
    videos = {f: os.path.splitext(f)[0].lower() for f in files
              if os.path.splitext(f)[1].lower() in media.VIDEO_EXTS and not f.startswith(".")}
    stems, covered = set(videos.values()), set()
    for f in files:
        stem, ext = os.path.splitext(f.lower())
        if ext not in exts:
            continue
        own = max((v for v in stems if stem == v or stem.startswith(v + ".")), key=len, default=None)
        if own is not None and "forced" not in stem[len(own):].split("."):
            covered.add(own)
    return {f: "" for f, stem in videos.items() if stem not in covered}


@dataclass(frozen=True)
class Check:
    option: str                                                    # its switch in Options ("" for your own)
    find: Callable[[list[str], list[str], str], dict[str, str]]    # see above
    message: str                                                   # shown in the item's sheet
    key: str = ""                                                  # what it looks for, for your own checks
    name: str = ""                                                 # your name for it
    unreadable: str = ""   # for the check that opens what find() gives: shown when that didn't work

    def says(self, detail: str) -> str:
        return self.unreadable if detail == "error" and self.unreadable else self.message


CHECKS = {
    "subtitles": Check("detect_subtitles", subtitles_without_video,
                       "Subtitle without a video: no video in this folder has a name it matches, "
                       "so Plex won’t pair them."),
    "partial": Check("detect_partial", partial_files,
                     "Partial download: the name ends in “.part”, so it may not have finished."),
    "season": Check("detect_season", wrong_season,
                    "Another season’s episode: the season in its name (like the 03 in S03E05) isn’t this "
                    "folder’s."),
    db.NO_SUBTITLES: Check("detect_nosubs", without_subtitle_file,
                           "No subtitles: none inside the video, and no subtitle file named like it. "
                           "Forced ones don’t count.",
                           unreadable="Couldn’t check for subtitles: potato can’t read this video. It may be "
                                      "damaged or incomplete."),
}


# Your own checks (Options → Detect): names matched against patterns, where * stands for anything
# and ? for one character, without regard to case. Several patterns are separated by commas.
CUSTOM_KINDS = {
    "files": "Files named like",
    "folders": "Folders named like",
    "missing": "Folders with a video, without a file named like",
    "misnamed": "Folders with a video, not named like",
}


def patterns(text: str) -> list[str]:
    return [p.strip().casefold() for p in text.split(",") if p.strip()]


def matches(name: str, pats: list[str]) -> bool:
    name = name.casefold()
    return any(fnmatch.fnmatchcase(name, p) for p in pats)


def custom_check(row) -> Check:
    """One of your checks (a row of the custom_checks table) as a check the scanner can run."""
    kind, pats, label = row["kind"], patterns(row["pattern"]), row["pattern"].strip()

    def has_video(files: list[str]) -> bool:
        return any(os.path.splitext(f)[1].lower() in media.VIDEO_EXTS for f in files)

    def find(files: list[str], dirs: list[str], name: str) -> dict[str, str]:
        if kind == "files":
            return {f: "" for f in files if matches(f, pats)}
        if kind == "folders":
            return {d: "" for d in dirs if matches(d, pats)}
        if kind == "missing":
            return {"": ""} if has_video(files) and not any(matches(f, pats) for f in files) else {}
        return {"": ""} if has_video(files) and name and not matches(name, pats) else {}

    message = {
        "files": f"Named like “{label}”",
        "folders": f"Named like “{label}”",
        "missing": f"No file named like “{label}” next to the video",
        "misnamed": f"The name isn’t like “{label}”",
    }[kind] + f" (your check “{row['name']}”)."
    return Check("", find, message, f"{kind}:{label}", row["name"])


def with_your_subtitles(check: Check) -> Check:
    """A check that looks at subtitles, with the extensions from Options → Subtitles. A list of your own
    is part of what the check looks for, so changing it lists every folder again."""
    exts = settings.subtitle_exts()
    if exts == frozenset(media.SUBTITLE_EXTS):
        return check
    return replace(check, find=lambda files, dirs, name: check.find(files, dirs, name, exts), key=" ".join(sorted(exts)))


def active() -> dict[str, Check]:
    """The checks to run, by id, in a fixed order; none while detect mode is off."""
    if not settings.get("detect"):
        return {}
    found = {cid: check for cid, check in sorted(CHECKS.items()) if settings.get(check.option)}
    for cid in ("subtitles", "season", db.NO_SUBTITLES):
        if cid in found:
            found[cid] = with_your_subtitles(found[cid])
    for row in db.custom_checks():
        if row["enabled"]:
            found[f"custom-{row['id']}"] = custom_check(row)
    return found


def enabled() -> list[str]:
    return list(active())


def signature(checks: dict[str, Check]) -> str:
    """What the checks look for: when it changes, every folder is listed again."""
    return ",".join(f"{cid}={check.key}" if check.key else cid for cid, check in checks.items())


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


def trash() -> dict[str, set[str]]:
    """The names in the trash, by the folder they're in."""
    found: dict[str, set[str]] = {}
    for rel in db.active_marks():
        folder, _, name = rel.rpartition("/")
        found.setdefault(folder, set()).add(name)
    return found


def in_trash(rel: str, trashed: dict[str, set[str]]) -> bool:
    """Whether rel, or a folder above it, is in the trash."""
    while rel:
        folder, _, name = rel.rpartition("/")
        if name in trashed.get(folder, ()):
            return True
        rel = folder
    return False


def visit(rel: str, checks: dict[str, Check], relist: bool, trashed: dict[str, set[str]]) -> tuple[list[str], bool]:
    """Look at one folder: run the checks on it unless it's unchanged since last time. Returns its
    subfolders and whether it was listed. What's in the trash is left out."""
    if in_trash(rel, trashed):
        db.detect_forget(rel)
        return [], False
    path = ROOT / rel if rel else ROOT
    sig, away = signature(checks), trashed.get(rel, set())
    if away:  # so trashing or restoring something here looks at the folder again
        sig += " trash=" + json.dumps(sorted(away), ensure_ascii=False)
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
    files, dirs = ([name for name in names if name not in away] for names in listing)
    own_name = path.name if rel else ""
    videos = None
    if db.NO_SUBTITLES in checks:  # these are opened later, one by one: see look_inside
        videos = video_stats(path, rel, checks[db.NO_SUBTITLES].find(files, dirs, own_name))
    found = [(child(rel, name) if name else rel, cid, detail)
             for cid, check in checks.items() if cid != db.NO_SUBTITLES for name, detail in check.find(files, dirs, own_name).items()
             if name or rel]  # Home itself is never flagged
    gone = set(json.loads(known["dirs"])) - set(dirs) if known else set()
    db.detect_save(rel, st.st_mtime_ns, sig, dirs, found, [child(rel, g) for g in gone], videos)
    return [child(rel, d) for d in dirs], True


def video_stats(path: Path, rel: str, names: Iterable[str]) -> dict[str, tuple[int, int]]:
    """The size and change time of videos in a folder. Links are left out."""
    found = {}
    for name in names:
        try:
            st = os.stat(path / name, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            found[child(rel, name)] = (st.st_size, st.st_mtime_ns)
    return found


def look_inside(only: str | None = None) -> str | None:
    """Open the next video that has no subtitle file, the folder last opened in potato first (or just in
    the folder only), and save whether there are subtitles inside. Returns what it saw (yes, no, error, or
    gone), or None when there's nothing left to open."""
    focus = db.detect_focus()
    folder = only if only is not None else focus["rel"] if focus else ""
    row = db.next_video(folder, time.time() - RETRY_UNREADABLE, only is not None)
    if row is None:
        return None
    path, state = ROOT / row["rel"], None
    now = video_stats(path.parent, row["folder"], [path.name]).get(row["rel"])
    if now == (row["size"], row["mtime_ns"]) and not in_trash(row["rel"], trash()):
        try:
            state = "yes" if media.has_subtitles(media.probe(path, OPEN_TIMEOUT)) else "no"
        except (OSError, ValueError, subprocess.SubprocessError):
            state = "error"
    db.video_opened(row, state)
    return state or "gone"


class Interrupted(Exception):
    pass


def look_inside_opened(rel: str, interrupted: Callable[[], bool]) -> None:
    """Open the videos in a folder that was just opened in potato, up to FOCUS_VIDEOS: the rest wait for
    the background pass, so the other checks don't wait for them."""
    for _ in range(FOCUS_VIDEOS):
        if interrupted():
            raise Interrupted
        if not look_inside(rel):
            break
        time.sleep(OPEN_PAUSE)


def walk(queue: deque, checks: dict[str, Check], relist: bool, interrupted: Callable[[], bool],
         fast: int = 0, limit: int | None = None, start: str | None = None, counter: dict | None = None) -> int:
    """Go through the folders in queue and everything inside them, breadth first, taking folders
    off the queue as it goes (so a stopped pass can carry on later). The start folder is always
    listed. Raises Interrupted when a page is opened or the options change; returns how many
    folders were looked at, and adds them to counter["looked"] as it goes."""
    looked = listed = 0
    trashed = trash()
    next_look = time.monotonic() + LOOK_EVERY
    while queue and (limit is None or looked < limit):
        if time.monotonic() >= next_look:
            if interrupted():
                raise Interrupted
            trashed = trash()
            next_look = time.monotonic() + LOOK_EVERY
        rel = queue.popleft()
        subfolders, did_list = visit(rel, checks, relist or rel == start, trashed)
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
    bg_relist, bg_started, bg_count = False, 0.0, {"looked": 0}
    last_pass = last_relist = None
    last_sig = ""
    opened: Counter = Counter()   # videos opened since the last time there were none left
    while True:
        try:
            checks = active()
            sig = signature(checks)
            if not checks:
                if last_sig:
                    log("stopped: detect mode or every check was turned off")
                last_sig, background = "", None
                opened.clear()
                time.sleep(2)
                continue
            if sig != last_sig:  # turned on, or the checks changed: start a pass over
                log("looking for: " + ", ".join(
                    f"“{c.name}”" if c.name else settings.BY_KEY[c.option].label.lower() for c in checks.values()))
                last_sig, last_pass, background = sig, None, None
                opened.clear()

            def interrupted() -> bool:
                focus = db.detect_focus()
                return (focus is not None and focus["at"] > handled) or signature(active()) != sig

            focus = db.detect_focus()
            if focus is not None and focus["at"] > handled:
                handled = focus["at"]
                if time.time() - focus["at"] < FOCUS_FRESH:
                    walk(deque([focus["rel"]]), checks, False, interrupted,
                         fast=FAST_FOLDERS, limit=FOCUS_FOLDERS, start=focus["rel"])
                    if db.NO_SUBTITLES in checks and focus["rel"]:
                        look_inside_opened(focus["rel"], interrupted)
                continue
            now = time.monotonic()
            if background is None and (last_pass is None or now - last_pass > PASS_EVERY):
                background, bg_started, bg_count = deque([""]), now, {"looked": 0}
                bg_relist = last_relist is None or now - last_relist > RELIST_EVERY
            if background is not None:
                walk(background, checks, bg_relist, interrupted, counter=bg_count)
                last_pass = time.monotonic()
                if bg_relist:
                    last_relist = last_pass
                background = None
                log(f"looked through {bg_count['looked']} folders in {last_pass - bg_started:.0f} s: "
                    f"{db.detect_count(list(checks))} items to fix")
                continue
            if db.NO_SUBTITLES in checks:
                if not opened:
                    left = db.videos_to_open(time.time() - RETRY_UNREADABLE)
                    if left > 20:
                        log(f"opening {left} videos to look for subtitles inside")
                saw = look_inside()
                if saw:
                    opened[saw] += 1
                    if opened.total() % 1000 == 0:
                        log(f"opened {opened.total()} videos, {db.videos_to_open(time.time() - RETRY_UNREADABLE)} to go")
                    time.sleep(OPEN_PAUSE)
                    continue
                if opened:
                    log(f"looked for subtitles inside {opened.total()} videos: {opened['no']} without"
                        + (f", {opened['error']} couldn't be read" if opened["error"] else ""))
                    opened.clear()
            time.sleep(1)
        except Interrupted:
            continue
        except Exception as exc:  # keep going: a bad folder or a busy database must not stop it
            log(f"could not finish a look: {exc!r}")
            time.sleep(30)


if __name__ == "__main__":
    main()
