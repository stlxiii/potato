"""Build-time check: only worker.py may contain code that deletes, moves or overwrites files.

Runs in the Docker build (see Dockerfile), so an image with delete code anywhere
else in the app fails to build. Every .py file in this folder and the folders below it is
read, except tests and virtual environments, which never go into the image.
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ALLOWED = {"worker.py", "check_delete_isolation.py"}   # in this folder only
SKIP_DIRS = {"tests", "__pycache__", "node_modules"}   # and hidden folders and virtual environments
MODE = r"['\"][rbtx]*[wa+][rwabtx+]*['\"]"             # a file mode that writes: w, a or +
FORBIDDEN = re.compile(
    r"\b(unlink|rmtree|rmdir|removedirs|os\.remove|os\.replace|os\.rename|truncate|move)\s*\("
    r"|\.rename\s*\(|\.replace\s*\(\s*[A-Za-z_]*(path|dest|target|ROOT)"
    rf"|open\([^)]*{MODE}"                             # open(p, "w"), open(p, mode="r+"), p.open("ab")
    r"|\.write_(text|bytes)\s*\("                      # Path.write_text, Path.write_bytes
    r"|\b(copyfile|copy2|copytree)\s*\(|\bshutil\.copy\s*\("   # copies onto a name, replacing what's there
    r"|\bO_(TRUNC|APPEND)\b|^(?!.*\bO_EXCL\b).*\bO_(WRONLY|RDWR)\b"   # os.open on an existing file
    r"|\.save\s*\("
)


def skipped(folder: Path) -> bool:
    return (folder.name in SKIP_DIRS or folder.name.startswith(".")
            or (folder / "pyvenv.cfg").exists())   # a virtual environment, whatever its name


def sources(top: Path):
    for path in sorted(top.iterdir()):
        if path.is_dir() and not path.is_symlink():
            if not skipped(path):
                yield from sources(path)
        elif path.suffix == ".py":
            yield path


problems = []
for source in sources(HERE):
    rel = source.relative_to(HERE).as_posix()
    if rel in ALLOWED:
        continue
    for number, line in enumerate(source.read_text().splitlines(), 1):
        if FORBIDDEN.search(line):
            problems.append(f"{rel}:{number}: {line.strip()}")

if problems:
    print("Delete, move or overwrite code found outside worker.py:", *problems, sep="\n  ")
    sys.exit(1)
print("ok: only worker.py can delete files or folders")
