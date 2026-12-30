"""Shared fixtures: a throwaway data folder, work folder and database for each test, and tiny
videos made with ffmpeg once per session. Nothing here ever touches real media."""
import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

# settings.py asks which CPUs it may use when imported; macOS has no sched_getaffinity.
if not hasattr(os, "sched_getaffinity"):
    os.sched_getaffinity = lambda pid: set(range(os.cpu_count() or 1))

# The modules read these when imported. Point them at a scratch folder first, so an import can
# never reach /data or /config; each test then gets its own folders (see the potato fixture).
_SCRATCH = Path(tempfile.mkdtemp(prefix="potato-tests-"))
os.environ["DATA_ROOT"] = str(_SCRATCH / "data")
os.environ["POTATO_DB"] = str(_SCRATCH / "potato.db")
os.environ["POTATO_WORK"] = str(_SCRATCH / "work")

import db  # noqa: E402
import media  # noqa: E402
import presets  # noqa: E402
import settings  # noqa: E402
import worker  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

# A fast preset for tests: x265 at the fastest speed and a low quality.
FAST = {"name": "Test", "codec": "x265", "crf": 40, "speed": "ultrafast", "height": 0, "audio": "keep",
        "skip_same": True}


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_SCRATCH, ignore_errors=True)


def digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def ff(*args: str) -> None:
    subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="session")
def clips(tmp_path_factory) -> SimpleNamespace:
    """Tiny real videos, made once. Copy them into a test's data folder before use."""
    if not FFMPEG or not FFPROBE:
        pytest.skip("ffmpeg and ffprobe are needed for these tests")
    d = tmp_path_factory.mktemp("clips")
    big, lean, avi = d / "big.mkv", d / "lean.mkv", d / "old.avi"
    # Lossless H.264 with sound: plenty for x265 to save.
    ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=4",
       "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
       "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "64k", "-shortest", str(big))
    # Already squeezed hard: x265 at top quality comes out bigger.
    ff("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=4",
       "-c:v", "libx264", "-preset", "ultrafast", "-crf", "51", "-pix_fmt", "yuv420p", str(lean))
    # An old format that becomes .mkv.
    ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=4", "-c:v", "mpeg4", "-q:v", "1", str(avi))
    garbage = d / "garbage.mkv"
    garbage.write_bytes(b"not a video at all\n" * 500)
    return SimpleNamespace(big=big, lean=lean, avi=avi, garbage=garbage)


@pytest.fixture
def potato(tmp_path, monkeypatch) -> SimpleNamespace:
    """A fresh data folder, work folder and database, with worker, media and db pointed at them."""
    root, work, outside = tmp_path / "data", tmp_path / "work", tmp_path / "outside"
    for folder in (root, work, outside):
        folder.mkdir()
    root = root.resolve()
    monkeypatch.setattr(worker, "ROOT", root)
    monkeypatch.setattr(media, "WORK", work)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "config" / "potato.db")
    monkeypatch.setattr(db, "_started", False)
    # The work folder is a plain folder here, not a mount.
    monkeypatch.setattr(media, "work_ready", lambda: None)
    # No mounted volumes inside the test folders.
    monkeypatch.setattr(worker.volumes, "mounts", lambda: set())
    # Only these options, whatever the machine running the tests has set.
    for option in settings.OPTIONS:
        monkeypatch.delenv(option.env, raising=False)
    monkeypatch.setenv("POTATO_SHRINK_HARDWARE", "off")
    monkeypatch.setenv("POTATO_SHRINK_PRIORITY", "normal")
    # The tiny test clips all count as lean: tests that want the lean skip turn it on themselves.
    monkeypatch.setenv("POTATO_SHRINK_LEAN_MBPS", "0")
    worker.RUNNING.clear()

    def add(clip: Path, rel: str) -> Path:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(clip, dest)
        return dest

    def queue(rel: str, preset: dict | None = None, min_saving: float = 5) -> int:
        options = presets.job_options(preset or FAST, min_saving)
        with db.connect() as conn:
            return conn.execute("INSERT INTO shrinks (src, options, created_at) VALUES (?, ?, ?)",
                                (rel, options, int(time.time()))).lastrowid

    def shrink(rel: str, preset: dict | None = None, min_saving: float = 5):
        """Queue rel, run it the way the worker does, and return its row afterwards."""
        queue(rel, preset, min_saving)
        job = worker.claim_shrink()
        assert job is not None
        worker.run_shrink(job)
        return row(job["id"])

    def row(shrink_id: int):
        with db.connect() as conn:
            return conn.execute("SELECT * FROM shrinks WHERE id = ?", (shrink_id,)).fetchone()

    def leftovers() -> list[str]:
        """Anything a shrink left behind: work folder contents and hidden temporary files."""
        found = [p.name for p in work.iterdir()]
        in_use = any(row["origin"] for row in db.active_marks().values())   # the trash folder goes with its last item
        found += [p.relative_to(root).as_posix() for p in root.rglob(".potato-*")
                  if not (in_use and p.name == worker.volumes.TRASH)]
        return found

    def trashed(origin: str) -> Path:
        """Where the item deleted from origin is in the trash folder."""
        [row] = [row for row in db.active_marks().values() if row["origin"] == origin]
        return root / row["rel"]

    return SimpleNamespace(root=root, work=work, outside=outside, add=add, queue=queue, shrink=shrink,
                           row=row, leftovers=leftovers, trashed=trashed)
