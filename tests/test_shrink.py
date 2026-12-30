"""The shrink → check → swap → trash flow in worker.run_shrink, on tiny real videos.

Whatever goes wrong, the original must stay where it was, byte for byte, and nothing may be left
in the work folder or next to the original."""
import errno
import os

import pytest

import db
import media
import worker
from conftest import FAST, digest


def assert_left_alone(potato, src, before: str) -> None:
    """The original is in place and unchanged, nothing is in the trash and nothing was left behind."""
    assert src.is_file() and not src.is_symlink()
    assert digest(src) == before
    assert not list(src.parent.glob("*.old"))
    assert db.active_marks() == {}
    assert potato.leftovers() == []


# ---- Success ----------------------------------------------------------------------------

def test_shrink_replaces_original_and_puts_it_in_trash(potato, clips):
    src = potato.add(clips.big, "Movies/Clip/Clip.mkv")
    before, size, mtime = digest(src), src.stat().st_size, int(src.stat().st_mtime)

    row = potato.shrink("Movies/Clip/Clip.mkv")

    assert row["status"] == "done", row["note"]
    assert src.is_file()
    assert src.stat().st_size == row["new_size"] < size
    new = media.probe(src)
    assert media.main_video(new)["codec_name"] == "hevc"
    assert abs(media.duration(new) - 4) < 0.5
    # The original waits in the trash folder under its own name, unchanged, with the size and time it had.
    old = potato.trashed("Movies/Clip/Clip.mkv")
    assert digest(old) == before and old.name == "Clip.mkv"
    assert [p.name for p in src.parent.iterdir()] == ["Clip.mkv"]
    [mark] = db.active_marks().values()
    assert (mark["size"], mark["mtime"]) == (size, mtime)
    assert potato.leftovers() == []
    assert db.stats()["saved_bytes"] == size - row["new_size"]
    assert db.stats()["shrunk_count"] == 1


def test_old_format_becomes_mkv_next_to_it(potato, clips):
    src = potato.add(clips.avi, "Old (1999)/Old (1999).avi")
    before = digest(src)

    row = potato.shrink("Old (1999)/Old (1999).avi")

    assert row["status"] == "done", row["note"]
    assert not src.exists()
    assert (src.parent / "Old (1999).mkv").is_file()
    assert row["dest"] == "Old (1999)/Old (1999).mkv"
    assert digest(potato.trashed("Old (1999)/Old (1999).avi")) == before


def test_new_name_taken_gets_a_number_and_the_other_file_is_left_alone(potato, clips):
    src = potato.add(clips.avi, "Old.avi")
    other = potato.root / "Old.mkv"
    other.write_bytes(b"someone else's file")

    row = potato.shrink("Old.avi")

    assert row["status"] == "done", row["note"]
    assert other.read_bytes() == b"someone else's file"
    assert (potato.root / "Old (1).mkv").is_file()
    assert not src.exists()


def test_without_a_trash_folder_the_original_waits_next_to_it(potato, clips):
    """As name.old, or the next free name: an older one isn't overwritten."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    (potato.root / worker.volumes.TRASH).write_text("something in the way")
    (potato.root / "Clip.mkv.old").write_bytes(b"an older original")

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "done", row["note"]
    assert (potato.root / "Clip.mkv.old").read_bytes() == b"an older original"
    assert digest(potato.root / "Clip.mkv.1.old") == before
    [mark] = db.active_marks().values()
    assert (mark["rel"], mark["origin"]) == ("Clip.mkv.1.old", "")   # and it stays there until it's deleted
    assert "“Clip.mkv.1.old”" in row["note"]


def test_trash_folder_on_another_disk_after_all(potato, clips, monkeypatch):
    """The rename into the trash folder is refused as going to another disk: name.old it is."""
    src = potato.add(clips.big, "Clip.mkv")
    before, real = digest(src), os.rename

    def rename(a, b):
        if worker.volumes.TRASH in str(b):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(a, b)

    monkeypatch.setattr(worker.os, "rename", rename)
    row = potato.shrink("Clip.mkv")
    assert row["status"] == "done", row["note"]
    assert digest(potato.root / "Clip.mkv.old") == before
    assert list(db.active_marks()) == ["Clip.mkv.old"] and potato.leftovers() == []


# ---- Encodes that don't make it: the original is kept ------------------------------------

def test_not_smaller_keeps_original(potato, clips):
    src = potato.add(clips.lean, "Lean.mkv")
    before = digest(src)

    row = potato.shrink("Lean.mkv", {**FAST, "crf": 0})

    assert row["status"] == "skipped"
    assert "Not worth it" in row["note"]
    assert_left_alone(potato, src, before)


def test_minimum_saving_not_reached_keeps_original(potato, clips):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)

    row = potato.shrink("Clip.mkv", {**FAST, "crf": 0}, min_saving=90)

    assert row["status"] == "skipped"
    assert_left_alone(potato, src, before)


def test_not_a_video_keeps_original(potato, clips):
    src = potato.add(clips.garbage, "Fake.mkv")
    before = digest(src)

    row = potato.shrink("Fake.mkv")

    assert row["status"] == "failed"
    assert "ffprobe" in row["note"]
    assert_left_alone(potato, src, before)


def test_ffmpeg_error_keeps_original_and_cleans_up(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = media.command

    def broken(info, s, out, opts, hw=None):
        cmd = real(info, s, out, opts, hw)
        return cmd[:-1] + ["-c:v", "no_such_encoder", cmd[-1]]

    monkeypatch.setattr(media, "command", broken)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "ffmpeg stopped" in row["note"]
    assert_left_alone(potato, src, before)


def test_ffmpeg_killed_part_way_keeps_original(potato, clips, monkeypatch):
    """ffmpeg leaves a half-written file and fails: it must not be used."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = worker.encode

    def dies(cmd, seconds, progress):
        real(cmd, seconds, progress)
        out = cmd[-1]
        data = open(out, "rb").read()
        with open(out, "wb") as f:
            f.write(data[: len(data) // 3])
        raise ValueError("ffmpeg stopped: killed")

    monkeypatch.setattr(worker, "encode", dies)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert_left_alone(potato, src, before)


def test_shorter_output_fails_the_check(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = media.command

    def cut_short(info, s, out, opts, hw=None):
        cmd = real(info, s, out, opts, hw)
        return cmd[:-1] + ["-t", "1", cmd[-1]]

    monkeypatch.setattr(media, "command", cut_short)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "s long instead of" in row["note"]
    assert_left_alone(potato, src, before)


def test_output_without_video_fails_the_check(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = media.check_output
    monkeypatch.setattr(media, "check_output", lambda a, b: real(
        a, {**b, "streams": [s for s in b["streams"] if s["codec_type"] != "video"]}))

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "no video track" in row["note"]
    assert_left_alone(potato, src, before)


def test_original_changed_while_encoding_is_left_as_is(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    real = worker.encode

    def and_change(cmd, seconds, progress):
        real(cmd, seconds, progress)
        with open(src, "ab") as f:
            f.write(b"more")

    monkeypatch.setattr(worker, "encode", and_change)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "changed or moved" in row["note"]
    assert_left_alone(potato, src, digest(src))
    assert open(src, "rb").read().endswith(b"more")


def test_original_trashed_while_encoding_is_not_replaced(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = worker.encode

    def and_trash(cmd, seconds, progress):
        real(cmd, seconds, progress)
        st = src.stat()
        db.mark("Clip.mkv", False, st.st_size, int(st.st_mtime), 3600)

    monkeypatch.setattr(worker, "encode", and_trash)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert digest(src) == before
    assert list(db.active_marks()) == ["Clip.mkv"]   # only the user's own delete
    assert potato.leftovers() == []


def test_cancel_keeps_original(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)

    def cancelled(cmd, seconds, progress):
        open(cmd[-1], "wb").write(b"partial")
        raise worker.Cancelled()

    monkeypatch.setattr(worker, "encode", cancelled)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "cancelled"
    assert_left_alone(potato, src, before)


# ---- Failures during the swap -------------------------------------------------------------

def test_copy_back_fails_part_way(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = worker.copy_file

    def disk_full(s, dest, report):
        if dest.name.startswith(".potato-"):
            dest.write_bytes(b"half a file")
            raise OSError(errno.ENOSPC, "No space left on device")
        real(s, dest, report)

    monkeypatch.setattr(worker, "copy_file", disk_full)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "No space left" in row["note"]
    assert_left_alone(potato, src, before)


def test_copy_back_incomplete(potato, clips, monkeypatch):
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real = worker.copy_file

    def short(s, dest, report):
        real(s, dest, report)
        if dest.name.startswith(".potato-"):
            with open(dest, "r+b") as f:
                f.truncate(dest.stat().st_size - 10)

    monkeypatch.setattr(worker, "copy_file", short)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert "didn't copy over completely" in row["note"]
    assert_left_alone(potato, src, before)


def failing_rename(monkeypatch, fail_on: set[int]):
    """Make the given calls to os.rename (1st, 2nd, ...) fail; the others work."""
    real, calls = os.rename, []

    def rename(a, b, *args, **kwargs):
        calls.append((str(a), str(b)))
        if len(calls) in fail_on:
            raise OSError(errno.EIO, "Input/output error")
        return real(a, b, *args, **kwargs)

    monkeypatch.setattr(worker.os, "rename", rename)
    return calls


def test_first_rename_fails(potato, clips, monkeypatch):
    """The original can't be moved aside: nothing changes."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    calls = failing_rename(monkeypatch, {1})

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert calls[0][0] == str(src) and f"/{worker.volumes.TRASH}/" in calls[0][1]
    assert_left_alone(potato, src, before)


def test_second_rename_fails_puts_original_back(potato, clips, monkeypatch):
    """The original was moved aside, but the new file can't take its name: the original goes back."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    calls = failing_rename(monkeypatch, {2})

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert len(calls) == 3   # aside, new file (fails), back
    assert calls[2] == (calls[0][1], str(src))
    assert_left_alone(potato, src, before)


def test_original_never_trashed_when_it_cant_be_put_back(potato, clips, monkeypatch):
    """Both the new file and the way back fail. The original must survive in the trash folder without
    being on the trash list, so it's never deleted, and the next start must put it back."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    calls = failing_rename(monkeypatch, {2, 3})

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "failed"
    assert digest(calls[0][1]) == before
    assert db.active_marks() == {}
    worker.recover_shrinks()
    worker.recover_trash()
    assert digest(src) == before
    assert potato.leftovers() == []


def test_swap_never_leaves_a_half_written_file_at_the_name(potato, clips, monkeypatch):
    """Whenever something sits at the original's name, it is a complete file: the original until the
    swap, then the finished new file (moved in whole by a rename, never written in place)."""
    src = potato.add(clips.big, "Clip.mkv")
    before = digest(src)
    real_copy, real_rename, seen = worker.copy_file, os.rename, []

    def copy(s, dest, report):
        assert dest != src
        real_copy(s, dest, report)

    def rename(a, b, *args, **kwargs):
        if str(b) == str(src):
            seen.append(digest(a))   # what is about to take the name is already complete
        return real_rename(a, b, *args, **kwargs)

    monkeypatch.setattr(worker, "copy_file", copy)
    monkeypatch.setattr(worker.os, "rename", rename)

    row = potato.shrink("Clip.mkv")

    assert row["status"] == "done", row["note"]
    assert seen == [digest(src)]
    assert digest(src) != before


# ---- Paths that aren't allowed ----------------------------------------------------------

@pytest.mark.parametrize("rel", ["../outside/Clip.mkv", "Movies/../../outside/Clip.mkv", "Link/Clip.mkv"])
def test_paths_outside_the_data_folder_are_refused(potato, clips, rel):
    target = potato.add(clips.big, "x.mkv").replace(potato.outside / "Clip.mkv")
    before = digest(target)
    (potato.root / "Link").symlink_to(potato.outside)

    row = potato.shrink(rel)

    assert row["status"] == "failed"
    assert digest(target) == before
    assert not list(potato.outside.glob("*.old"))
    assert not list(potato.outside.glob(".potato-*"))
    assert db.active_marks() == {}


def test_link_to_a_video_is_refused(potato, clips):
    target = potato.add(clips.big, "Real.mkv")
    before = digest(target)
    (potato.root / "Link.mkv").symlink_to(target)

    row = potato.shrink("Link.mkv")

    assert row["status"] == "failed"
    assert (potato.root / "Link.mkv").is_symlink()
    assert digest(target) == before


def test_read_only_folder_is_refused(potato, clips):
    src = potato.add(clips.big, "Locked/Clip.mkv")
    before = digest(src)
    src.parent.chmod(0o555)
    try:
        if os.access(src.parent, os.W_OK):
            pytest.skip("running as root: the folder stays writable")
        row = potato.shrink("Locked/Clip.mkv")
    finally:
        src.parent.chmod(0o755)

    assert row["status"] == "failed"
    assert "read-only" in row["note"]
    assert_left_alone(potato, src, before)


def test_video_in_a_trashed_folder_is_refused(potato, clips):
    src = potato.add(clips.big, "Show/Clip.mkv")
    before = digest(src)
    db.mark("Show", True, 0, 0, 3600)

    row = potato.shrink("Show/Clip.mkv")

    assert row["status"] == "failed"
    assert "in the trash" in row["note"]
    assert digest(src) == before
    assert list(db.active_marks()) == ["Show"]
