"""Options, set in the Options dialog or fixed by an environment variable.

An environment variable always wins, and the dialog shows that option greyed out. Otherwise the
value saved from the dialog (in the database) applies, or else the default. Values are read
from the database each time, so the web app and the worker see a change at once.
"""
import os
import re
from dataclasses import dataclass
from datetime import datetime

import db
import media
import presets

# The CPUs this container may use (all of the server's, unless Docker limits them).
AVAILABLE_CPUS = sorted(os.sched_getaffinity(0))
PRIORITIES = {"lowest": ("Lowest", 19), "low": ("Low", 10), "normal": ("Normal", 0)}


def cpu_text(cpus) -> str:
    """CPU numbers as Unraid writes them: 0-3,6."""
    cpus, parts, i = sorted(set(cpus)), [], 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        parts.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(parts)


def parse_cpus(raw: str) -> str:
    """A CPU list like 0-3,6 in its tidy form ("" for all), or ValueError."""
    text = str(raw).replace(" ", "")
    if not text:
        return ""
    cpus = set()
    for part in text.split(","):
        first, dash, last = part.partition("-")
        if not first.isdigit() or (dash and not last.isdigit()):
            raise ValueError("Processors: use CPU numbers like 0-3 or 2,3,6,7, or leave it empty for all")
        low, high = int(first), int(last) if dash else int(first)
        if low > high:
            raise ValueError(f"Processors: {part} goes backwards")
        cpus.update(range(low, high + 1))
    missing = cpus - set(AVAILABLE_CPUS)
    if missing:
        raise ValueError(f"Processors: this container can only use {cpu_text(AVAILABLE_CPUS)}, "
                         f"not {cpu_text(missing)}")
    return cpu_text(cpus)


MAX_EXTENSIONS = 40


def parse_extensions(raw: str) -> str:
    """A list of file extensions like srt, .ass or *.VTT in its tidy form (srt, ass, vtt), or ValueError."""
    found = []
    for part in re.split(r"[\s,;]+", str(raw).strip().lower()):
        ext = part.removeprefix("*").removeprefix(".")
        if not ext:
            continue
        if not re.fullmatch(r"[a-z0-9_-]{1,12}", ext):
            raise ValueError(f"Subtitle extensions: “{part[:20]}” isn't a file extension like srt")
        if "." + ext in media.VIDEO_EXTS:
            raise ValueError(f"Subtitle extensions: {ext} is a video")
        if ext not in found:
            found.append(ext)
    if not found:
        raise ValueError("Subtitle extensions: add at least one, or reset the list")
    if len(found) > MAX_EXTENSIONS:
        raise ValueError(f"Subtitle extensions: use up to {MAX_EXTENSIONS}")
    return ", ".join(found)


@dataclass(frozen=True)
class Option:
    key: str
    env: str
    kind: str          # "number", "switch", "choice", "cpus", "preset", "time" or "extensions"
    default: float | bool | str
    label: str
    help: str
    unit: str = ""
    minimum: float = 0
    maximum: float = 0
    step: float = 1
    choices: tuple = ()          # (value, label) pairs, for "choice"
    section: str = "general"     # "general", "subtitles", "detect" or "potato": the dialog's tab
    group: str = ""              # a heading inside the tab, shown above the first option that has it


OPTIONS = [
    Option("delete_delay_hours", "POTATO_DELETE_DELAY_HOURS", "number", 8, "Delete after",
           "How long deleted items wait in the trash before the worker removes them. "
           "Items already in the trash follow the new time.", "hours", 0, 720, 0.5, group="Files"),
    Option("delete_unasked", "POTATO_DELETE_UNASKED", "switch", False, "Delete without asking",
           "Delete sends items to the trash right away, without a question first. You can restore them from there, "
           "unless Delete after is 0: then they're gone for good within seconds."),
    Option("read_only", "POTATO_READ_ONLY", "switch", False, "Read-only mode",
           "No uploads, new folders, copies, moves or deletes. The worker pauses too; "
           "nothing in the trash is removed until you turn this off."),
    Option("show_sizes", "POTATO_SHOW_SIZES", "switch", False, "Show sizes",
           "Sizes in the file list, and sorting by Largest. potato reads every folder to add them up, "
           "which takes a while on a big library and can wake sleeping disks. The weight button at "
           "the top does the same.", group="Sizes"),
    Option("sizes_sort", "POTATO_SIZES_SORT", "switch", True, "Sort by size with sizes",
           "Turning sizes on sorts the list by Largest, and turning them off sorts it by name. "
           "Only on the device that turns them on or off."),
    Option("session_days", "POTATO_SESSION_DAYS", "number", 30, "Stay signed in for",
           "How long a sign-in lasts on each device.", "days", 1, 365, 1, group="Sign-in and history"),
    Option("history_days", "POTATO_HISTORY_DAYS", "number", 30, "Keep history for",
           "How long the Log page and the lists of finished jobs keep their entries.", "days", 1, 365, 1),
    Option("tap_to_type", "POTATO_TAP_TO_TYPE", "switch", True, "Keyboard only when you tap",
           "Text boxes wait for a tap instead of taking the cursor when a dialog opens, so an iPad's or "
           "phone's keyboard doesn't pop up by itself. Turn it off to type right away on a computer. "
           "For every device.", group="Typing"),
    Option("subtitle_exts", "POTATO_SUBTITLE_EXTS", "extensions", ", ".join(e[1:] for e in media.SUBTITLE_EXTS),
           "Subtitle files", "Files ending in these count as subtitles: their ⋯ menu has Rename like…, they open "
           "as text when you tap them, and detect mode looks for a video that goes with them.", section="subtitles"),
    Option("detect", "POTATO_DETECT", "switch", False, "Detect mode",
           "Looks through the folders slowly, at the lowest priority, for the problems turned on below, "
           "and highlights them in yellow. The folder on screen goes first. It reads every folder, which "
           "can wake sleeping disks. The magnifier button at the top does the same.", section="detect"),
    Option("detect_subtitles", "POTATO_DETECT_SUBTITLES", "switch", False, "Subtitles without a video",
           "A subtitle file whose name doesn't match any video in its folder, so Plex won't pair them. "
           "Movie.en.srt matches Movie.mkv.", section="detect", group="Checks"),
    Option("detect_partial", "POTATO_DETECT_PARTIAL", "switch", False, "Partial downloads",
           "Files whose name ends in .part, left by a download that didn't finish.", section="detect"),
    Option("detect_season", "POTATO_DETECT_SEASON", "switch", False, "Episodes in the wrong season",
           "Videos and subtitles named for another season than their folder's, like S03E05 in Season 2. "
           "Names without a number like S03E05 are left alone.", section="detect"),
    Option("detect_nosubs", "POTATO_DETECT_NOSUBS", "switch", False, "Videos without subtitles",
           "Videos with no subtitles inside and no subtitle file named like them. Any language counts, but "
           "forced ones don't. potato has to open each video once, a few hours on a big library, which keeps the "
           "disks awake. After that it only opens new and changed ones.", section="detect"),
    Option("shrink_on", "POTATO_SHRINK_ON", "switch", True, "Shrink videos",
           "Off pauses the video being shrunk where it is, and the others wait. Back on, it carries on "
           "from there. The switch in the potato queue does the same.", section="potato", group="Queue"),
    Option("shrink_preset", "POTATO_SHRINK_PRESET", "preset", presets.DEFAULT_ID, "Default preset",
           "Picked first in the potato dialog. The variable takes a preset's name.", section="potato", group="Encoding"),
    Option("shrink_min_saving", "POTATO_SHRINK_MIN_SAVING", "number", 5, "Minimum saving",
           "Keep the original unless the new file is at least this much smaller. "
           "The potato dialog can change it for one job.", "%", 0, 90, 1, section="potato"),
    Option("shrink_lean_mbps", "POTATO_SHRINK_LEAN_MBPS", "number", 1.5, "Skip lean videos",
           "Leave a video alone, without copying or encoding it, when its video bitrate is under this "
           "for 1080p: it would hardly get smaller. Scaled for other sizes: four times as much for 4K, "
           "under half for 720p. 0 tries every video.", "Mb/s", 0, 50, 0.1, section="potato"),
    Option("shrink_hardware", "POTATO_SHRINK_HARDWARE", "choice", "auto", "Hardware encoding",
           "Automatic uses a graphics chip when potato finds one: many times faster, with files a "
           "little bigger at the same quality. Off always uses the CPU.",
           choices=(("auto", "Automatic"), ("off", "Off")), section="potato"),
    Option("shrink_jobs", "POTATO_SHRINK_JOBS", "number", 1, "Videos at a time",
           "How many videos potato shrinks at once. More can finish sooner on a server with many "
           "cores or a graphics chip; each one needs its own room in the work folder.", "", 1, 8, 1,
           section="potato", group="Speed"),
    Option("shrink_cpus", "POTATO_SHRINK_CPUS", "cpus", "", "Processors",
           "Which CPUs the encoder may use, numbered as in Unraid's CPU pinning: 0-3 or 2,3,6,7. "
           f"Empty: all of them ({cpu_text(AVAILABLE_CPUS)}).", section="potato"),
    Option("shrink_priority", "POTATO_SHRINK_PRIORITY", "choice", "lowest", "Priority",
           "Lowest lets everything else on the server go first. Normal finishes sooner on a busy "
           "server. Applies from the next video.",
           choices=tuple((key, label) for key, (label, _) in PRIORITIES.items()), section="potato"),
    Option("shrink_schedule", "POTATO_SHRINK_SCHEDULE", "switch", False, "Only at set times",
           "Potato starts videos only between the two times below, for example at night, in the "
           "server's time zone. A video that is being shrunk when the time is up finishes first.",
           section="potato", group="Schedule"),
    Option("shrink_from", "POTATO_SHRINK_FROM", "time", "23:00", "From",
           "When potato may start videos.", section="potato"),
    Option("shrink_until", "POTATO_SHRINK_UNTIL", "time", "07:00", "Until",
           "When it stops starting them: the next day when it's earlier than From.", section="potato"),
]
BY_KEY = {o.key: o for o in OPTIONS}
TRUE, FALSE = {"1", "true", "yes", "on"}, {"0", "false", "no", "off", ""}


def parse(option: Option, raw) -> float | bool:
    """A valid value for the option, or ValueError."""
    if option.kind == "switch":
        text = str(raw).strip().lower()
        if text in TRUE:
            return True
        if text in FALSE:
            return False
        raise ValueError(f"{option.label}: use on or off")
    if option.kind == "choice":
        text = str(raw).strip().lower()
        if text in dict(option.choices):
            return text
        values = [v for v, _ in option.choices]
        raise ValueError(f"{option.label}: use " + ", ".join(values[:-1]) + " or " + values[-1])
    if option.kind == "cpus":
        return parse_cpus(raw)
    if option.kind == "extensions":
        return parse_extensions(raw)
    if option.kind == "time":
        hour, colon, minute = str(raw).strip().partition(":")
        if colon and hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60 and len(minute) == 2:
            return f"{int(hour):02d}:{minute}"
        raise ValueError(f"{option.label}: use a time like 23:00")
    if option.kind == "preset":
        found = presets.find(raw)
        if found is None:
            raise ValueError(f"{option.label}: there's no preset called {str(raw).strip()!r}")
        return found["id"]
    try:
        value = float(str(raw).strip())
    except ValueError:
        raise ValueError(f"{option.label}: not a number") from None
    if not option.minimum <= value <= option.maximum:
        raise ValueError(f"{option.label}: use {option.minimum:g} to {option.maximum:g} {option.unit}")
    return value


def from_env(option: Option):
    """The option's value from its environment variable, or None when unset or not valid."""
    raw = os.environ.get(option.env)
    if raw is None or raw.strip() == "":
        return None
    try:
        return parse(option, raw)
    except ValueError:
        return None  # reported by problems()


def current() -> list[dict]:
    """Every option with its value and where that value comes from: env, saved or default."""
    saved = db.read_settings()
    result = []
    for option in OPTIONS:
        value, source = from_env(option), "env"
        if value is None:
            value, source = option.default, "default"
            if option.key in saved:
                try:
                    value, source = parse(option, saved[option.key]), "saved"
                except ValueError:
                    pass
        result.append({"option": option, "value": value, "source": source})
    return result


def get(key: str):
    option = BY_KEY[key]
    value = from_env(option)
    if value is not None:
        return value
    saved = db.read_settings().get(key)
    if saved is not None:
        try:
            return parse(option, saved)
        except ValueError:
            pass
    return option.default


def delete_delay() -> int:
    """Seconds a deleted item waits before the worker removes it."""
    return int(get("delete_delay_hours") * 3600)


def to_text(option: Option, value) -> str:
    """How a value is saved in the database."""
    if value is True or value is False:
        return "1" if value else "0"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def shown(option: Option, value) -> str:
    """A value as the log shows it."""
    if option.kind == "switch":
        return "on" if value else "off"
    if option.kind == "choice":
        return dict(option.choices).get(value, value)
    if option.kind == "cpus":
        return value or "all"
    if option.kind in ("time", "extensions"):
        return value
    if option.kind == "preset":
        found = presets.find(value)
        return found["name"] if found else value
    return f"{value:g} {option.unit}".strip()


def subtitle_exts() -> frozenset[str]:
    """The extensions that make a file a subtitle, with their dot, in lower case."""
    return frozenset("." + ext for ext in get("subtitle_exts").split(", "))


def shrink_cpus() -> set[int] | None:
    """The CPUs the encoder may use, or None for all."""
    text = get("shrink_cpus")
    if not text:
        return None
    cpus = set()
    for part in text.split(","):
        first, _, last = part.partition("-")
        cpus.update(range(int(first), int(last or first) + 1))
    return cpus


def minutes(text: str) -> int:
    hour, _, minute = text.partition(":")
    return int(hour) * 60 + int(minute)


def shrink_window_open(now: datetime | None = None) -> bool:
    """Whether potato may start a video now: always, unless "Only at set times" is on. From and
    Until the same time means the whole day."""
    if not get("shrink_schedule"):
        return True
    now = now or datetime.now()
    start, end, t = minutes(get("shrink_from")), minutes(get("shrink_until")), now.hour * 60 + now.minute
    if start == end:
        return True
    return start <= t < end if start < end else t >= start or t < end


def shrink_nice() -> int:
    return PRIORITIES[get("shrink_priority")][1]


def problems() -> list[str]:
    """Environment variables that are set but not valid (they are ignored)."""
    found = []
    for option in OPTIONS:
        raw = os.environ.get(option.env)
        if raw is not None and raw.strip() and from_env(option) is None:
            found.append(f"{option.env}={raw!r} is not valid ({parse_error(option, raw)}); ignoring it")
    return found


def parse_error(option: Option, raw: str) -> str:
    try:
        parse(option, raw)
        return ""
    except ValueError as exc:
        return str(exc)
