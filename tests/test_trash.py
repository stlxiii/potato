"""The trash: worker.run_once deletes marked items once they're due, and nothing else."""
import os
import time

import pytest

import db
import worker


def make(potato, rel: str, text: str = "data") -> "os.PathLike":
    path = potato.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def mark(path, rel: str | None = None, delay: int = 0, root=None) -> str:
    """Mark an item the way the web app does: with its size and time now."""
    st = path.lstat()
    rel = rel if rel is not None else path.relative_to(root).as_posix()
    db.mark(rel, path.is_dir() and not path.is_symlink(), st.st_size, int(st.st_mtime), delay)
    return rel


def status(rel: str) -> str:
    with db.connect() as conn:
        return conn.execute("SELECT status FROM marks WHERE rel = ?", (rel,)).fetchone()["status"]


def test_due_file_is_deleted_and_its_neighbours_kept(potato):
    gone = make(potato, "Movies/a.mkv")
    keep = make(potato, "Movies/b.mkv")
    mark(gone, root=potato.root)

    worker.run_once()

    assert not gone.exists()
    assert keep.read_text() == "data"
    assert status("Movies/a.mkv") == "done"


def test_item_not_yet_due_is_kept(potato):
    path = make(potato, "a.mkv")
    mark(path, delay=3600, root=potato.root)

    worker.run_once()

    assert path.exists()
    assert status("a.mkv") == "pending"


def test_restored_item_is_kept(potato):
    path = make(potato, "a.mkv")
    mark(path, root=potato.root)
    assert db.unmark("a.mkv")

    worker.run_once()

    assert path.exists()


def test_file_changed_after_marking_is_kept(potato):
    path = make(potato, "a.mkv")
    mark(path, delay=3600, root=potato.root)
    path.write_text("new and longer contents")
    db.expedite()

    worker.run_once()

    assert path.read_text() == "new and longer contents"
    assert status("a.mkv") == "skipped"


def test_file_replaced_by_folder_is_kept(potato):
    path = make(potato, "a")
    mark(path, delay=3600, root=potato.root)
    path.unlink()
    path.mkdir()
    (path / "inside.txt").write_text("keep")
    db.expedite()

    worker.run_once()

    assert (path / "inside.txt").read_text() == "keep"
    assert status("a") == "skipped"


def test_read_only_mode_deletes_nothing(potato, monkeypatch):
    path = make(potato, "a.mkv")
    mark(path, root=potato.root)
    monkeypatch.setenv("POTATO_READ_ONLY", "1")

    worker.run_once()

    assert path.exists()
    assert status("a.mkv") == "pending"


def test_folder_is_deleted_with_its_contents(potato):
    make(potato, "Show/Season 1/e1.mkv")
    make(potato, "Show/Season 1/e2.mkv")
    keep = make(potato, "Other/e1.mkv")
    mark(potato.root / "Show", root=potato.root)

    worker.run_once()

    assert not (potato.root / "Show").exists()
    assert keep.exists()


def test_folder_with_a_mounted_volume_inside_is_kept(potato, monkeypatch):
    inner = make(potato, "Media/Mounted/film.mkv")
    monkeypatch.setattr(worker.volumes, "mounts", lambda: {str(potato.root / "Media/Mounted")})
    mark(potato.root / "Media", root=potato.root)

    worker.run_once()

    assert inner.exists()
    assert status("Media") == "skipped"


def test_marked_link_deletes_the_link_not_what_it_points_to(potato):
    target = potato.outside / "precious.mkv"
    target.write_text("keep")
    folder = potato.outside / "precious-folder"
    folder.mkdir()
    (folder / "inside.mkv").write_text("keep")
    (potato.root / "to-file").symlink_to(target)
    (potato.root / "to-folder").symlink_to(folder)
    mark(potato.root / "to-file", root=potato.root)
    mark(potato.root / "to-folder", root=potato.root)

    worker.run_once()

    assert not (potato.root / "to-file").is_symlink()
    assert not (potato.root / "to-folder").is_symlink()
    assert target.read_text() == "keep"
    assert (folder / "inside.mkv").read_text() == "keep"


def test_folder_with_links_inside_keeps_what_they_point_to(potato):
    target = potato.outside / "precious.mkv"
    target.write_text("keep")
    folder = potato.outside / "precious-folder"
    folder.mkdir()
    (folder / "inside.mkv").write_text("keep")
    show = potato.root / "Show"
    show.mkdir()
    (show / "to-file").symlink_to(target)
    (show / "to-folder").symlink_to(folder)
    mark(show, root=potato.root)

    worker.run_once()

    assert not show.exists()
    assert target.read_text() == "keep"
    assert (folder / "inside.mkv").read_text() == "keep"


@pytest.mark.parametrize("rel", ["../outside/precious.mkv", "a/../../outside/precious.mkv", "Link/precious.mkv",
                                 "Link/../outside/precious.mkv", "", ".", ".."])
def test_marks_reaching_outside_the_data_folder_delete_nothing(potato, rel):
    target = potato.outside / "precious.mkv"
    target.write_text("keep")
    (potato.root / "a").mkdir()
    (potato.root / "Link").symlink_to(potato.outside)
    sibling = make(potato, "sibling.mkv")
    db.mark(rel, False, target.stat().st_size, int(target.stat().st_mtime), 0)

    worker.run_once()

    assert target.read_text() == "keep"
    assert potato.root.is_dir()
    assert sibling.exists()
    assert (potato.root / "Link").is_symlink()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM marks WHERE rel = ?", (rel,)).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 1   # refused, and retried later
    assert row["next_try"] > time.time()


def test_absolute_path_outside_is_refused(potato):
    target = potato.outside / "precious.mkv"
    target.write_text("keep")
    db.mark(str(target), False, target.stat().st_size, int(target.stat().st_mtime), 0)

    worker.run_once()

    assert target.read_text() == "keep"


def test_emptying_the_trash_deletes_only_the_trash(potato):
    """Delete now for everything (what the trash's "Delete all now" does)."""
    trashed = [make(potato, "Movies/a.mkv"), make(potato, "TV/Show/e1.mkv"), make(potato, "loose.txt")]
    kept = [make(potato, "Movies/b.mkv"), make(potato, "TV/Other/e1.mkv"), make(potato, "TV/Show2/e1.mkv")]
    mark(trashed[0], delay=3600, root=potato.root)
    mark(potato.root / "TV/Show", delay=3600, root=potato.root)
    mark(trashed[2], delay=3600, root=potato.root)
    before = {p: p.read_text() for p in kept}

    assert db.expedite() == 3
    worker.run_once()

    assert not any(p.exists() for p in trashed)
    assert not (potato.root / "TV/Show").exists()
    assert {p: p.read_text() for p in kept} == before
    assert db.active_marks() == {}


def test_delete_now_for_one_item_leaves_the_rest_of_the_trash_waiting(potato):
    a, b = make(potato, "a.mkv"), make(potato, "b.mkv")
    mark(a, delay=3600, root=potato.root)
    mark(b, delay=3600, root=potato.root)

    assert db.expedite("a.mkv") == 1
    worker.run_once()

    assert not a.exists()
    assert b.exists()
    assert status("b.mkv") == "pending"


def test_skipped_and_done_marks_are_not_deleted_again(potato):
    path = make(potato, "a.mkv")
    mark(path, delay=3600, root=potato.root)
    with db.connect() as conn:
        conn.execute("UPDATE marks SET status = 'skipped'")
    db.expedite()

    worker.run_once()

    assert path.exists()
