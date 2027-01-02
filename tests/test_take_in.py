"""What someone or something else puts in the trash folder joins the trash list."""
import json
import os
import time

import pytest

import db
import worker

TRASH = worker.volumes.TRASH


@pytest.fixture
def drop(potato, monkeypatch):
    """put(name, ...) makes files in the trash folder; look() is two looks at it, which is enough to settle."""
    monkeypatch.setattr(worker, "SETTLE", 0)
    monkeypatch.setattr(worker, "WATCHED", {})
    folder = potato.root / TRASH

    def put(rel: str, text: str = "x"):
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def slot(name: str, item: str | None, **info):
        put(name + ".json", json.dumps(info))
        (folder / name).mkdir()
        return put(f"{name}/{item}") if item else None

    def look() -> dict[str, str]:
        worker.take_in()
        worker.take_in()
        return listed()

    def listed() -> dict[str, str]:
        return {row["origin"]: row["rel"] for row in db.active_marks().values()}

    potato.folder, potato.put, potato.slot, potato.look, potato.listed = folder, put, slot, look, listed
    return potato


def restore(potato, origin: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs (kind, src, dest_dir, is_dir, status, created_at) VALUES ('restore', ?, '', 0, 'pending', 0)",
                     (potato.listed()[origin],))
    worker.run_restore(worker.claim_rename())


def make_due() -> None:
    with db.connect() as conn:
        conn.execute("UPDATE marks SET next_try = 0")
    worker.state["delay"] = None


def test_another_programs_slot(drop):
    drop.slot("2020-01-01 19.16.00", "Video.mkv", **{"from": "Folder/Video.mkv", "by": "subgen"})
    assert drop.look() == {"Folder/Video.mkv": f"{TRASH}/2020-01-01 19.16.00/Video.mkv"}
    [row] = db.active_marks().values()
    assert abs(row["next_try"] - time.time() - 8 * 3600) < 60  # from now, not from the time in its name
    restore(drop, "Folder/Video.mkv")
    assert (drop.root / "Folder/Video.mkv").read_text() == "x"
    assert not drop.folder.exists() and drop.listed() == {}


def test_it_is_deleted_after_the_delay(drop, monkeypatch):
    drop.slot("a", "Video.mkv", **{"from": "Video.mkv"})
    drop.look()
    worker.run_once()
    assert (drop.folder / "a/Video.mkv").exists()
    monkeypatch.setenv("POTATO_DELETE_DELAY_HOURS", "0")
    worker.run_once()
    assert not drop.folder.exists() and drop.listed() == {}


def test_loose_files_and_folders_get_a_slot(drop):
    drop.put("Film.mkv")
    drop.put("Show/S01E01.mkv")
    drop.put("data.json", '{"some": "file"}')
    found = drop.look()
    assert set(found) == {"Film.mkv", "Show", "data.json"}
    assert all(rel.count("/") == 2 and (drop.root / rel).exists() for rel in found.values())
    assert drop.look() == found
    for origin in found:
        restore(drop, origin)
    assert (drop.root / "Film.mkv").exists() and (drop.root / "Show/S01E01.mkv").exists() and (drop.root / "data.json").exists()
    assert not drop.folder.exists()


def test_it_waits_until_nothing_changes(drop, monkeypatch):
    monkeypatch.setenv("POTATO_DELETE_DELAY_HOURS", "0")
    clock = [1000.0]
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(worker, "SETTLE", 60)
    part = drop.put("Show/a.mkv")
    for n in range(4):
        worker.take_in()
        clock[0] += 50
        part.write_text("x" * (n + 2))
    worker.take_in()
    clock[0] += 59
    worker.take_in()
    worker.run_once()
    assert drop.listed() == {} and part.exists()
    clock[0] += 1
    worker.take_in()
    assert set(drop.listed()) == {"Show"}


def test_an_empty_slot_waits_for_its_item(drop):
    drop.slot("a", None, **{"from": "Video.mkv", "by": "x"})
    assert drop.look() == {} and (drop.folder / "a").is_dir() and (drop.folder / "a.json").exists()
    worker.recover_trash()
    assert (drop.folder / "a").is_dir()
    drop.put("a/Video.mkv")
    assert set(drop.look()) == {"Video.mkv"}


def test_other_potatoes_hidden_files_and_our_own_are_left_alone(drop):
    drop.slot("other", "a.mkv", **{"from": "a.mkv", "potato": "someone else"})
    drop.slot("odd", "b.mkv", potato=None)
    drop.slot("own", "c.mkv", **{"from": "c.mkv", "potato": db.potato_id()})  # a shrink may be about to list it
    drop.put("damaged.json", '{"from": "x')
    drop.put("damaged/d.mkv")
    drop.put(".Film.mkv.Xy12")
    drop.slot("half", ".Film.mkv.part", **{"from": "Film.mkv"})
    assert drop.look() == {}


def test_read_only_mode_takes_nothing_in(drop, monkeypatch):
    drop.put("Film.mkv")
    monkeypatch.setenv("POTATO_READ_ONLY", "1")
    assert drop.look() == {} and (drop.folder / "Film.mkv").exists()


@pytest.mark.parametrize("was", ["../../etc/x", "/etc/x", ".", TRASH + "/x", 5, None])
def test_a_slot_that_does_not_say_where_goes_to_the_top(drop, was):
    drop.slot("a", "Video.mkv", **{"from": was})
    assert set(drop.look()) == {"Video.mkv"}


def test_a_restart_halfway_still_lists_it(drop, monkeypatch):
    drop.put("Film.mkv")
    monkeypatch.setattr(worker.db, "mark", lambda *a, **k: (_ for _ in ()).throw(OSError("stopped")))
    assert drop.look() == {}
    monkeypatch.undo()
    monkeypatch.setattr(worker, "ROOT", drop.root)
    monkeypatch.setattr(db, "DB_PATH", drop.root.parent / "config" / "potato.db")
    monkeypatch.setattr(worker.volumes, "mounts", lambda: set())
    monkeypatch.setattr(worker, "SETTLE", 0)
    worker.recover_trash()
    assert not (drop.root / "Film.mkv").exists()
    assert set(drop.look()) == {"Film.mkv"}


def test_links_are_taken_in_as_links(drop):
    (drop.outside / "keep.mkv").write_text("keep")
    drop.folder.mkdir()
    (drop.folder / "link.mkv").symlink_to(drop.outside / "keep.mkv")
    assert set(drop.look()) == {"link.mkv"}
    make_due()
    with db.connect() as conn:
        worker.process(conn, conn.execute("SELECT * FROM marks").fetchone())
    assert (drop.outside / "keep.mkv").read_text() == "keep" and not drop.folder.exists()


def test_a_trash_folder_that_is_a_link_is_ignored(drop):
    (drop.outside / "x.mkv").write_text("x")
    drop.folder.symlink_to(drop.outside)
    assert drop.look() == {} and (drop.outside / "x.mkv").exists()


def test_each_volume_has_its_own(drop, monkeypatch):
    vol = drop.root / "subs"
    (vol / TRASH).mkdir(parents=True)
    (vol / TRASH / "Film.mkv").write_text("x")
    monkeypatch.setattr(worker.volumes, "mounts", lambda: {str(vol)})
    assert list(drop.look()) == ["subs/Film.mkv"]
    restore(drop, "subs/Film.mkv")
    assert (vol / "Film.mkv").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_what_cannot_be_moved_is_left_alone_and_said_once(drop, capsys):
    drop.put("Film.mkv")
    drop.folder.chmod(0o555)
    try:
        for _ in range(3):
            assert drop.look() == {}
    finally:
        drop.folder.chmod(0o755)
    assert capsys.readouterr().out.count("left alone") == 1
