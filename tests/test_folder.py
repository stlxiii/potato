"""The trash folder: deleted items move to .potato-trash at the top of their volume, come back from
there, and are never lost or deleted by mistake when something goes wrong on the way."""
import errno
import json
import os
import sqlite3
import threading
import time

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import volumes  # noqa: E402
import worker  # noqa: E402

XHR = {"X-Requested-With": "XMLHttpRequest"}


def make(potato, rel: str, text: str = "data"):
    path = potato.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def mark(potato, rel: str, delay: int = 3600) -> None:
    path = potato.root / rel
    st = path.lstat()
    db.mark(rel, path.is_dir() and not path.is_symlink(), st.st_size, int(st.st_mtime), delay)


def tick() -> None:
    """One turn of the worker's rename loop."""
    for row in db.to_move():
        worker.move_to_trash(row)
    while job := worker.claim_rename():
        (worker.run_restore if job["kind"] == "restore" else worker.run_rename)(job)


def trash(potato, rel: str, delay: int = 3600):
    mark(potato, rel, delay)
    tick()
    return potato.trashed(rel)


def restore(rel: str):
    job_id = db.add_restore(db.trashed(rel))
    tick()
    return db.job(job_id)


def files(potato) -> dict[str, str]:
    """Every file outside the trash folder, with its contents."""
    return {rel: p.read_text() for p in potato.root.rglob("*") if p.is_file()
            and not volumes.is_trash(rel := p.relative_to(potato.root).as_posix())}


# ---- Into the trash -----------------------------------------------------------------------

def test_a_deleted_file_moves_and_its_name_is_free(potato):
    make(potato, "Movies/Film/Film.mkv", "old")
    make(potato, "Movies/Film/Film.srt", "subtitle")
    there = trash(potato, "Movies/Film/Film.mkv")
    assert there.read_text() == "old" and there.name == "Film.mkv"
    assert there.parent.parent == potato.root / volumes.TRASH
    assert files(potato) == {"Movies/Film/Film.srt": "subtitle"}
    make(potato, "Movies/Film/Film.mkv", "new")     # a new download with the same name
    second = trash(potato, "Movies/Film/Film.srt")
    assert second.parent != there.parent
    db.expedite()
    worker.run_once()
    assert files(potato) == {"Movies/Film/Film.mkv": "new"}
    assert not (potato.root / volumes.TRASH).exists()   # tidied up with the last item


def test_the_same_name_twice(potato):
    make(potato, "a.txt", "first")
    trash(potato, "a.txt")
    make(potato, "a.txt", "second")
    mark(potato, "a.txt")
    tick()
    assert sorted((potato.root / rel).read_text() for rel in db.active_marks()) == ["first", "second"]
    assert files(potato) == {}


def test_the_trash_is_on_the_items_own_volume(potato, monkeypatch):
    make(potato, "media/Movies/a.mkv")
    make(potato, "media/Movies/Inner/b.mkv")
    mounted = {str(potato.root / "media"), str(potato.root / "media/Movies/Inner"), "/", "/config"}
    monkeypatch.setattr(volumes, "mounts", lambda: mounted)
    assert trash(potato, "media/Movies/a.mkv").parent.parent == potato.root / "media" / volumes.TRASH
    assert trash(potato, "media/Movies/Inner/b.mkv").parent.parent == potato.root / "media/Movies/Inner" / volumes.TRASH


@pytest.mark.parametrize("error", [errno.EXDEV, errno.EACCES, errno.EIO])
def test_one_that_cant_move_waits_where_it_is(potato, monkeypatch, error):
    path = make(potato, "a.txt")

    def refuse(a, b):
        raise OSError(error, "no")

    with monkeypatch.context() as m:
        m.setattr(worker.os, "rename", refuse)
        mark(potato, "a.txt")
        tick()
    assert path.exists() and not (potato.root / volumes.TRASH).exists()
    assert list(db.active_marks()) == ["a.txt"]
    tick()
    assert path.exists()        # not tried over and over
    db.expedite()
    worker.run_once()
    assert not path.exists()    # but still deleted when it's time


def test_a_linked_trash_folder_is_not_followed(potato):
    make(potato, "a.txt")
    (potato.root / volumes.TRASH).symlink_to(potato.outside)
    mark(potato, "a.txt")
    tick()
    assert (potato.root / "a.txt").exists() and list(potato.outside.iterdir()) == []


def test_a_video_being_shrunk_waits_its_turn(potato):
    path = make(potato, "a.mkv")
    job = potato.queue("a.mkv")
    worker.claim_shrink()
    mark(potato, "a.mkv")
    tick()
    assert path.exists()
    with db.connect() as conn:
        conn.execute("UPDATE shrinks SET status = 'done' WHERE id = ?", (job,))
    tick()
    assert not path.exists() and potato.trashed("a.mkv").exists()


def test_a_file_changed_in_the_trash_is_put_back(potato):
    make(potato, "Film/a.mkv.part", "half")
    there = trash(potato, "Film/a.mkv.part")
    there.write_text("still downloading")
    db.expedite()
    worker.run_once()
    assert files(potato) == {"Film/a.mkv.part": "still downloading"}
    assert db.active_marks() == {} and not (potato.root / volumes.TRASH).exists()


# ---- Back out of it -----------------------------------------------------------------------

def test_restore(potato):
    make(potato, "Show/Season 1/e1.mkv", "one")
    make(potato, "Show/Season 1/e2.mkv", "two")
    before = files(potato)
    trash(potato, "Show/Season 1")
    assert files(potato) == {}
    assert restore("Show/Season 1")["status"] == "done"
    assert files(potato) == before
    assert db.active_marks() == {} and not (potato.root / volumes.TRASH).exists()


def test_restore_never_overwrites(potato):
    make(potato, "a.mkv", "old")
    trash(potato, "a.mkv")
    make(potato, "a.mkv", "new")
    assert restore("a.mkv")["dest"] == "a (1).mkv"
    assert files(potato) == {"a.mkv": "new", "a (1).mkv": "old"}


def test_restore_after_its_folder_was_renamed_or_removed(potato):
    make(potato, "Show/e1.mkv", "one")
    make(potato, "Show/e2.mkv", "two")
    trash(potato, "Show/e1.mkv")
    db.add_rename("Show", "Show (2010)", True)
    tick()
    assert restore("Show (2010)/e1.mkv")["dest"] == "Show (2010)/e1.mkv"
    trash(potato, "Show (2010)/e1.mkv")
    trash(potato, "Show (2010)")
    job = restore("Show (2010)/e1.mkv")
    assert job["status"] == "failed" and "“Show (2010)” is in the trash too" in job["note"]
    assert restore("Show (2010)")["status"] == restore("Show (2010)/e1.mkv")["status"] == "done"
    assert files(potato) == {"Show (2010)/e1.mkv": "one", "Show (2010)/e2.mkv": "two"}
    # Its folder is gone for good: made again.
    trash(potato, "Show (2010)/e1.mkv")
    trash(potato, "Show (2010)")
    db.expedite(db.trashed("Show (2010)")["rel"])
    worker.run_once()
    assert restore("Show (2010)/e1.mkv")["status"] == "done"
    assert files(potato) == {"Show (2010)/e1.mkv": "one"}


# ---- After a restart ----------------------------------------------------------------------

def test_stopped_right_after_the_move(potato, monkeypatch):
    """In the trash folder, but the database doesn't know yet: it's recorded, also when a new file has the name."""
    make(potato, "a.txt", "old")
    mark(potato, "a.txt")
    [row] = db.to_move()
    real = worker.db.rename_marks

    def crash(*args):
        raise SystemExit

    monkeypatch.setattr(worker.db, "rename_marks", crash)
    with pytest.raises(SystemExit):
        worker.move_to_trash(row)
    monkeypatch.setattr(worker.db, "rename_marks", real)
    make(potato, "a.txt", "brand new")
    worker.recover_trash()
    assert potato.trashed("a.txt").read_text() == "old"
    db.expedite()
    worker.run_once()
    assert files(potato) == {"a.txt": "brand new"}


def test_stopped_before_the_move(potato):
    path = make(potato, "a.txt")
    mark(potato, "a.txt")
    worker.new_slot(path)
    with db.connect() as conn:
        conn.execute("UPDATE marks SET status = 'moving'")
    worker.recover_trash()
    assert path.exists() and not (potato.root / volumes.TRASH).exists()
    tick()
    assert potato.trashed("a.txt").exists()


def test_restore_cut_short(potato):
    make(potato, "a.txt")
    there = trash(potato, "a.txt")
    job_id = db.add_restore(db.trashed("a.txt"))
    assert worker.claim_rename()["id"] == job_id
    there.rename(potato.root / "a.txt")
    worker.recover_jobs()
    worker.recover_trash()
    assert db.job(job_id)["status"] == "done"
    assert files(potato) == {"a.txt": "data"} and db.active_marks() == {}
    assert not (potato.root / volumes.TRASH).exists()


def test_folder_mapped_to_another_path_puts_everything_back(potato):
    """The list no longer matches what's in the trash folder: nothing may be deleted."""
    make(potato, "Media/Movies/a.mkv")
    make(potato, "Media/Movies/B/b.mkv")
    old, new = potato.root / "Media", potato.root / "media"
    mounts = {str(old)}
    volumes_mounts, volumes.mounts = volumes.mounts, lambda: mounts
    try:
        trash(potato, "Media/Movies/a.mkv", delay=1)
        trash(potato, "Media/Movies/B", delay=1)
        old.rename(new)
        mounts = {str(new)}
        db.expedite()
        worker.recover_trash()
        worker.run_once()
    finally:
        volumes.mounts = volumes_mounts
    assert files(potato) == {"media/Movies/a.mkv": "data", "media/Movies/B/b.mkv": "data"}
    assert db.active_marks() == {}


def test_another_potatos_trash_is_left_alone(potato):
    path = make(potato, "a.txt")
    slot = worker.new_slot(path)
    path.rename(slot / "a.txt")
    worker.info_of(slot).write_text(json.dumps({"from": "a.txt", "potato": "someone else"}))
    stray = potato.root / volumes.TRASH / "notes.json"
    stray.write_text("not json")
    worker.recover_trash()
    worker.run_once()
    assert (slot / "a.txt").exists() and stray.exists() and files(potato) == {}


@pytest.mark.parametrize("source", ["../outside/a.txt", "/etc/a.txt", ".", "x/../.."])
def test_a_note_pointing_elsewhere_moves_nothing(potato, source):
    path = make(potato, "a.txt")
    slot = worker.new_slot(path)
    path.rename(slot / "a.txt")
    worker.info_of(slot).write_text(json.dumps({"from": source, "potato": db.potato_id()}))
    worker.recover_trash()
    assert (slot / "a.txt").exists() and list(potato.outside.iterdir()) == []


def test_items_from_before_the_trash_folder_stay_put(potato, monkeypatch):
    path = make(potato, "a.txt")
    db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("""CREATE TABLE marks (id INTEGER PRIMARY KEY, rel TEXT NOT NULL UNIQUE, is_dir INTEGER NOT NULL,
            size INTEGER NOT NULL, mtime INTEGER NOT NULL, marked_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0, last_error TEXT, finished_at INTEGER)""")
        st = path.stat()
        conn.execute("INSERT INTO marks (rel, is_dir, size, mtime, marked_at, next_try) VALUES ('a.txt', 0, ?, ?, ?, ?)",
                     (st.st_size, int(st.st_mtime), int(time.time()), int(time.time()) + 3600))
    tick()
    assert path.exists() and list(db.active_marks()) == ["a.txt"]
    assert db.unmark("a.txt")


# ---- The web app --------------------------------------------------------------------------

@pytest.fixture
def web(potato, monkeypatch):
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setattr(app, "can_write", lambda d: not app.read_only() and os.access(d, os.W_OK))
    db.connect().close()
    potato.client = app.app.test_client()
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            tick()
            time.sleep(0.05)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    yield potato
    stop.set()
    thread.join(5)


def test_delete_and_restore_from_the_page(web):
    make(web, "Movies/Film.mkv", "film")
    web.client.post("/delete", data={"path": "Movies/Film.mkv"}, headers=XHR)
    assert files(web) == {}
    [item] = web.client.get("/trash", headers=XHR).get_json()["items"]
    assert (item["name"], item["folder"]) == ("Film.mkv", "Movies")
    make(web, "Movies/Film.mkv", "new")
    answer = web.client.post("/restore", data={"path": item["rel"]}, headers=XHR)
    assert answer.status_code == 200 and "as “Film (1).mkv”" in answer.get_json()["message"]
    assert files(web) == {"Movies/Film.mkv": "new", "Movies/Film (1).mkv": "film"}


def test_restore_works_in_read_only_mode(potato, monkeypatch):
    make(potato, "a.txt")
    trash(potato, "a.txt")
    monkeypatch.setenv("POTATO_READ_ONLY", "1")
    db.add_rename("b", "c", False)
    db.add_restore(db.trashed("a.txt"))
    assert worker.claim_rename(read_only=True)["kind"] == "restore"
    assert worker.claim_rename(read_only=True) is None


def test_the_trash_folder_is_never_shown_or_reached(web):
    make(web, "Movies/Film.mkv")
    make(web, "keep.txt", "keep")
    web.client.post("/delete", data={"path": "Movies/Film.mkv"}, headers=XHR)
    [rel] = db.active_marks()
    slot = os.path.dirname(rel)
    assert volumes.TRASH not in web.client.get("/").get_data(as_text=True)
    assert volumes.TRASH not in web.client.get("/folders", headers=XHR).get_data(as_text=True)
    assert web.client.get("/", query_string={"path": volumes.TRASH}).status_code == 302
    for path in (volumes.TRASH, slot, rel):
        web.client.post("/delete", data={"path": path}, headers=XHR)
        assert web.client.post("/rename", data={"path": path, "name": "x"}, headers=XHR).status_code == 400
        assert web.client.post("/transfer", data={"kind": "copy", "path": path, "dest": "Movies"}, headers=XHR).status_code == 400
    assert web.client.post("/rename", data={"path": "keep.txt", "name": volumes.TRASH}, headers=XHR).status_code == 400
    web.client.post("/mkdir", data={"path": "Movies", "name": volumes.TRASH})
    assert not (web.root / "Movies" / volumes.TRASH).exists()
    assert list(db.active_marks()) == [rel] and (web.root / rel).exists()


def test_copies_and_sizes_leave_the_trash_out(potato):
    make(potato, "Media/keep.txt", "12345")
    make(potato, f"Media/{volumes.TRASH}/x/gone.txt", "123")
    entries, total = worker.plan(potato.root / "Media", "Media", set())
    assert [rel for rel, _ in entries] == ["", "keep.txt"] and total == 5
