"""Which folders are mounted volumes, and where their trash is. Reads only; changes nothing."""
import re
from pathlib import Path

# The folder at the top of a volume where worker.py keeps deleted items until they're removed. On the
# same volume, putting something in is a rename: instant, whatever its size. Never shown in potato.
TRASH = ".potato-trash"


def mounts() -> set[str]:
    """Every mount point in the container. Read once per page: asking about each folder is slow."""
    with open("/proc/self/mountinfo", encoding="utf-8") as f:
        # Spaces and such are written as octal, as in /data/My\040Movies.
        return {re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), line.split()[4]) for line in f}


def has_volume(path: Path, mounted: set[str] | None = None) -> bool:
    """Whether a folder is a mounted volume or has one somewhere inside. Deleting or moving it would
    reach into that volume, so potato refuses."""
    own = str(path)
    return any(m == own or m.startswith(own + "/") for m in (mounts() if mounted is None else mounted))


def top(folder: Path, root: Path) -> Path:
    """The volume a folder inside root is on: the nearest mount point, or root itself."""
    best = root
    for m in map(Path, mounts()):
        if (m == folder or m in folder.parents) and root in m.parents and len(m.parts) > len(best.parts):
            best = m
    return best


def is_trash(rel: str) -> bool:
    """Whether a path is a trash folder or something in one."""
    return TRASH in rel.split("/")
