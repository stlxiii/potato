"""What copying or moving an item onto one with the same name would replace. Reads only; changes nothing.

Folders merge: what only one of them has stays, and a file they both have is replaced."""
from pathlib import Path
from typing import Callable

import volumes


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def mismatch(name: str) -> ValueError:
    return ValueError(f"“{name}” is a file on one side and a folder on the other")


def replaced(src: Path, there: Path, trashed: Callable[[Path], bool]) -> list[Path]:
    """The files at or inside there that src would replace, leaving out what's in the trash (trashed).
    ValueError if a file and a folder have the same name: neither can take the other's place."""
    if is_folder(src) != is_folder(there):
        raise mismatch(src.name)
    if not is_folder(src):
        return [there]
    found = []
    for item in sorted(src.iterdir()):
        other = there / item.name
        if item.name != volumes.TRASH and (other.exists() or other.is_symlink()) and not trashed(item) and not trashed(other):
            found += replaced(item, other, trashed)
    return found
