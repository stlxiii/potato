"""Renaming in worker.run_rename: within its own folder, never over another item, and the trash and
the potato queue follow the new name."""
import os
import time

import pytest

import db
import worker


def make(potato, rel: str, data: bytes = b"data") -> "os.PathLike":
    path = potato.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def rename(src: str, dest: str, is_dir: bool = False):
    """Queue a rename the way the web app does, run it the way the worker does, and return its row."""
    job_id = db.add_rename(src, dest, is_dir)
    job = worker.claim_rename()
    assert job is not None and job["id"] == job_id
    worker.run_rename(job)
    return db.job(job_id)


def mark(potato, rel: str, delay: int = 3600) -> None:
    path = potato.root / rel
    st = path.lstat()
    db.mark(rel, path.is_dir() and not path.is_symlink(), st.st_size, int(st.st_mtime), delay)


# ---- Success ----------------------------------------------------------------------------

def test_file_is_renamed_and_keeps_its_contents(potato):
    make(potato, "Movies/a.srt", b"subtitle")
    row = rename("Movies/a.srt", "Movies/Film (2020).en.srt")
    assert row["status"] == "done", row["note"]
    assert not (potato.root / "Movies/a.srt").exists()
    assert (potato.root / "Movies/Film (2020).en.srt").read_bytes() == b"subtitle"


def test_change_of_capitals_only(potato):
    make(potato, "a.txt")
    row = rename("a.txt", "A.txt")
    assert row["status"] == "done", row["note"]
    assert sorted(p.name for p in potato.root.iterdir()) == ["A.txt"]


def test_folder_is_renamed_with_everything_in_it(potato):
    make(potato, "TV/Show/Season 1/e1.mkv", b"one")
    row = rename("TV/Show", "TV/Show (2010)", is_dir=True)
    assert row["status"] == "done", row["note"]
    assert (potato.root / "TV/Show (2010)/Season 1/e1.mkv").read_bytes() == b"one"
    assert not (potato.root / "TV/Show").exists()


def test_link_is_renamed_not_what_it_points_to(potato):
    target = potato.outside / "precious.txt"
    target.write_bytes(b"keep me")
    (potato.root / "link.txt").symlink_to(target)
    row = rename("link.txt", "renamed.txt")
    assert row["status"] == "done", row["note"]
    assert (potato.root / "renamed.txt").is_symlink()
    assert target.read_bytes() == b"keep me"
    assert sorted(p.name for p in potato.outside.iterdir()) == ["precious.txt"]


# ---- Refused: nothing changes -----------------------------------------------------------

def test_name_taken_is_refused_and_both_are_kept(potato):
    make(potato, "a.txt", b"a")
    make(potato, "b.txt", b"b")
    row = rename("a.txt", "b.txt")
    assert row["status"] == "failed"
    assert "already something called" in row["note"]
    assert (potato.root / "a.txt").read_bytes() == b"a"
    assert (potato.root / "b.txt").read_bytes() == b"b"


def test_taken_by_a_link_or_folder_is_refused(potato):
    make(potato, "a.txt", b"a")
    (potato.root / "folder").mkdir()
    (potato.root / "dangling").symlink_to(potato.outside / "nothing-here")
    for taken in ("folder", "dangling"):
        assert rename("a.txt", taken)["status"] == "failed"
    assert (potato.root / "a.txt").read_bytes() == b"a"


def test_item_in_the_trash_is_refused(potato):
    make(potato, "Show/e1.mkv")
    mark(potato, "Show")
    for src, dest in (("Show", "Show 2"), ("Show/e1.mkv", "Show/e2.mkv")):
        row = rename(src, dest, is_dir=src == "Show")
        assert row["status"] == "failed" and "trash" in row["note"]
    assert (potato.root / "Show/e1.mkv").is_file()


def test_other_folder_is_refused(potato):
    make(potato, "A/x.txt")
    (potato.root / "B").mkdir()
    row = rename("A/x.txt", "B/x.txt")
    assert row["status"] == "failed"
    assert (potato.root / "A/x.txt").is_file() and not (potato.root / "B/x.txt").exists()


@pytest.mark.parametrize("src, dest", [("../outside/precious.txt", "../outside/gone.txt"),
                                       ("a.txt", "../outside/a.txt"), ("a.txt", "."), ("a.txt", "..")])
def test_outside_the_data_folder_is_refused(potato, src, dest):
    make(potato, "a.txt")
    (potato.outside / "precious.txt").write_bytes(b"keep me")
    assert rename(src, dest)["status"] == "failed"
    assert (potato.root / "a.txt").is_file()
    assert sorted(p.name for p in potato.outside.iterdir()) == ["precious.txt"]


def test_read_only_folder_is_refused(potato):
    make(potato, "Locked/a.txt")
    os.chmod(potato.root / "Locked", 0o555)
    try:
        if os.access(potato.root / "Locked", os.W_OK):
            pytest.skip("running as root: folders are always writable")
        row = rename("Locked/a.txt", "Locked/b.txt")
        assert row["status"] == "failed" and "read-only" in row["note"]
    finally:
        os.chmod(potato.root / "Locked", 0o755)


def test_folder_with_a_mounted_volume_inside_is_refused(potato, monkeypatch):
    (potato.root / "Media/Mounted").mkdir(parents=True)
    monkeypatch.setattr(worker.volumes, "mounts", lambda: {str(potato.root / "Media/Mounted")})
    row = rename("Media", "Media 2", is_dir=True)
    assert row["status"] == "failed" and "mounted" in row["note"]
    assert (potato.root / "Media/Mounted").is_dir()


def test_item_being_copied_or_moved_is_refused(potato):
    make(potato, "Show/e1.mkv")
    (potato.root / "Dest").mkdir()
    db.add_jobs("copy", [("Show/e1.mkv", False)], "Dest")
    for src, dest, is_dir in (("Show", "Show 2", True), ("Show/e1.mkv", "Show/e2.mkv", False), ("Dest", "Dest 2", True)):
        row = rename(src, dest, is_dir)
        assert row["status"] == "failed" and "copied or moved" in row["note"], src


def test_video_being_shrunk_is_refused(potato):
    make(potato, "Show/e1.mkv")
    shrink_id = potato.queue("Show/e1.mkv")
    with db.connect() as conn:
        conn.execute("UPDATE shrinks SET status = 'running' WHERE id = ?", (shrink_id,))
    assert "being shrunk" in rename("Show/e1.mkv", "Show/e2.mkv")["note"]
    assert "being shrunk" in rename("Show", "Show 2", is_dir=True)["note"]
    assert (potato.root / "Show/e1.mkv").is_file()


# ---- The trash and the potato queue follow --------------------------------------------

def test_trash_inside_a_renamed_folder_follows_it(potato):
    make(potato, "Show/keep.mkv", b"keep")
    make(potato, "Show/trashed.mkv", b"trashed")
    mark(potato, "Show/trashed.mkv")
    assert rename("Show", "Show (2010)", is_dir=True)["status"] == "done"
    assert list(db.active_marks()) == ["Show (2010)/trashed.mkv"]
    db.expedite()
    worker.run_once()
    assert not (potato.root / "Show (2010)/trashed.mkv").exists()
    assert (potato.root / "Show (2010)/keep.mkv").read_bytes() == b"keep"


def test_delete_already_listed_before_a_rename_uses_the_new_name(potato):
    """The trash loop reads its list, then a rename moves the folder: the delete must still find it."""
    make(potato, "Show/trashed.mkv")
    mark(potato, "Show/trashed.mkv", delay=0)
    with db.connect() as conn:
        listed = conn.execute("SELECT * FROM marks").fetchall()
    assert rename("Show", "Show 2", is_dir=True)["status"] == "done"
    with db.connect() as conn:
        worker.process(conn, listed[0])
    assert not (potato.root / "Show 2/trashed.mkv").exists()
    assert db.active_marks() == {}


def test_videos_waiting_to_be_shrunk_follow(potato):
    make(potato, "Show/Season 1/e1.mkv")
    make(potato, "Other/e1.mkv")
    first = potato.queue("Show/Season 1/e1.mkv")
    other = potato.queue("Other/e1.mkv")
    assert rename("Show", "Show (2010)", is_dir=True)["status"] == "done"
    assert potato.row(first)["src"] == "Show (2010)/Season 1/e1.mkv"
    assert potato.row(other)["src"] == "Other/e1.mkv"
    job = worker.claim_shrink()
    assert job["id"] == first and job["src"] == "Show (2010)/Season 1/e1.mkv"


# ---- After a restart --------------------------------------------------------------------

def running_rename(src: str, dest: str) -> int:
    job_id = db.add_rename(src, dest, False)
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job_id,))
    return job_id


def test_restart_after_the_rename_records_it(potato):
    make(potato, "Show/trashed.mkv")
    mark(potato, "Show/trashed.mkv")
    job_id = running_rename("Show", "Show 2")
    os.rename(potato.root / "Show", potato.root / "Show 2")  # done, then the container stopped
    worker.recover_jobs()
    assert db.job(job_id)["status"] == "done"
    assert list(db.active_marks()) == ["Show 2/trashed.mkv"]


def test_restart_before_the_rename_leaves_everything(potato):
    make(potato, "a.txt", b"a")
    make(potato, "b.txt", b"b")  # the name is taken by something else: it must never be removed
    job_id = running_rename("a.txt", "b.txt")
    worker.recover_jobs()
    assert db.job(job_id)["status"] == "failed"
    assert (potato.root / "a.txt").read_bytes() == b"a"
    assert (potato.root / "b.txt").read_bytes() == b"b"


def test_renames_never_appear_in_the_copy_and_move_list(potato):
    make(potato, "a.txt")
    rename("a.txt", "b.txt")
    assert db.jobs_view() == []
    assert worker.claim_job() is None
