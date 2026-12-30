"""worker.recover_shrinks: a restart in the middle of a shrink finishes the swap or starts over,
and never loses the original."""
import json
import time

import db
import worker
from conftest import FAST, digest


def running(potato, src: str, temp: str | None, old: str | None, dest: str | None, status="running") -> int:
    """A shrink row as the worker leaves it when the container stops part way."""
    options = json.dumps({"preset": FAST, "min_saving": 5})
    with db.connect() as conn:
        return conn.execute(
            "INSERT INTO shrinks (src, options, status, stage, temp, old, dest, src_size, created_at) "
            "VALUES (?, ?, ?, 'replacing', ?, ?, ?, 100, ?)",
            (src, options, status, temp, old, dest, int(time.time()))).lastrowid


def test_stopped_while_copying_back_starts_over(potato):
    src = potato.root / "Clip.mkv"
    src.write_bytes(b"original")
    temp = potato.root / ".potato-1-Clip.mkv.part"
    temp.write_bytes(b"half of the new")
    job = running(potato, "Clip.mkv", temp.name, "Clip.mkv.old", "Clip.mkv")

    worker.recover_shrinks()

    assert src.read_bytes() == b"original"
    assert not temp.exists()
    assert not (potato.root / "Clip.mkv.old").exists()
    assert db.active_marks() == {}
    row = potato.row(job)
    assert row["status"] == "pending"
    assert (row["temp"], row["old"], row["dest"]) == (None, None, None)


def test_stopped_between_the_renames_finishes_the_swap(potato):
    """The original was moved aside and the new file hadn't taken its name: the moment the name is
    missing. A restart must finish the swap and keep the original in the trash."""
    old = potato.root / "Clip.mkv.old"
    old.write_bytes(b"original")
    temp = potato.root / ".potato-1-Clip.mkv.part"
    temp.write_bytes(b"new")
    job = running(potato, "Clip.mkv", temp.name, old.name, "Clip.mkv")

    worker.recover_shrinks()

    assert (potato.root / "Clip.mkv").read_bytes() == b"new"
    assert old.read_bytes() == b"original"
    assert not temp.exists()
    assert list(db.active_marks()) == ["Clip.mkv.old"]
    row = potato.row(job)
    assert row["status"] == "done"
    assert row["new_size"] == 3


def test_stopped_after_the_renames_records_it(potato):
    (potato.root / "Clip.mkv").write_bytes(b"new")
    (potato.root / "Clip.mkv.old").write_bytes(b"original")
    job = running(potato, "Clip.mkv", ".potato-1-Clip.mkv.part", "Clip.mkv.old", "Clip.mkv")

    worker.recover_shrinks()

    assert (potato.root / "Clip.mkv").read_bytes() == b"new"
    assert list(db.active_marks()) == ["Clip.mkv.old"]
    assert potato.row(job)["status"] == "done"


def test_stopped_between_the_renames_with_the_original_in_the_trash_folder(potato):
    src = potato.root / "Clip.mkv"
    src.write_bytes(b"original")
    slot = worker.new_slot(src)
    src.rename(slot / "Clip.mkv")
    (potato.root / ".potato-1-Clip.mkv.part").write_bytes(b"new")
    old = worker.rel_of(slot / "Clip.mkv")
    job = running(potato, "Clip.mkv", ".potato-1-Clip.mkv.part", old, "Clip.mkv")

    worker.recover_shrinks()
    worker.recover_trash()

    assert src.read_bytes() == b"new"
    assert potato.trashed("Clip.mkv").read_bytes() == b"original"
    assert potato.row(job)["status"] == "done"


def test_stopped_before_the_swap_cancelling_is_cancelled(potato):
    src = potato.root / "Clip.mkv"
    src.write_bytes(b"original")
    job = running(potato, "Clip.mkv", None, None, None, status="cancelling")

    worker.recover_shrinks()

    assert src.read_bytes() == b"original"
    assert potato.row(job)["status"] == "cancelled"
    assert db.active_marks() == {}


def test_only_potatos_own_work_folders_are_cleaned(potato):
    mine = potato.work / "potato-7-abc123"
    mine.mkdir()
    (mine / "source.mkv").write_bytes(b"copy")
    (mine / "new.mkv").write_bytes(b"encode")
    # Look alike, but hold something else: someone else's.
    other = potato.work / "potato-8-xyz"
    other.mkdir()
    (other / "family-video.mkv").write_bytes(b"keep me")
    named = potato.work / "potato-notes"
    named.mkdir()
    (named / "source.mkv").write_bytes(b"keep me too")
    loose = potato.work / "potato-9-file"
    loose.write_bytes(b"a file, not a folder")

    worker.recover_shrinks()

    assert not mine.exists()
    assert (other / "family-video.mkv").read_bytes() == b"keep me"
    assert (named / "source.mkv").read_bytes() == b"keep me too"
    assert loose.read_bytes() == b"a file, not a folder"


def test_emptying_trash_after_a_shrink_keeps_the_new_file(potato, clips):
    """End to end: a real shrink, then emptying the trash removes name.old and keeps the new file."""
    potato.add(clips.big, "Clip.mkv")
    row = potato.shrink("Clip.mkv")
    assert row["status"] == "done", row["note"]
    new = digest(potato.root / "Clip.mkv")

    db.expedite()
    worker.run_once()

    assert not (potato.root / "Clip.mkv.old").exists()
    assert digest(potato.root / "Clip.mkv") == new
    assert db.active_marks() == {}
