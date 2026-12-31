"""Copying or moving onto a name that's taken: the page asks first, folders merge, and files that are in
both go to the trash only once the new ones are ready to take their place."""
import errno
import os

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


def files(potato) -> dict[str, str]:
    """Every file outside the trash folder, with its contents."""
    return {rel: p.read_text() for p in potato.root.rglob("*") if p.is_file()
            and not volumes.is_trash(rel := p.relative_to(potato.root).as_posix())}


@pytest.fixture
def web(potato, monkeypatch):
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setattr(app, "can_write", lambda d: not app.read_only() and os.access(d, os.W_OK))
    potato.client = app.app.test_client()
    make(potato, "From/a.txt", "new a")
    make(potato, "From/b.txt", "new b")
    make(potato, "From/Show/e1.mkv", "new e1")
    make(potato, "To/a.txt", "old a")
    make(potato, "To/Show/e1.mkv", "old e1")
    make(potato, "To/Show/e2.mkv", "old e2")
    return potato


@pytest.fixture(params=["same volume", "other volume"])
def anywhere(web, request, monkeypatch):
    """The same with From and To on one volume, and each on its own (moves are then copies)."""
    if request.param == "other volume":
        mounted = {str(web.root / "From"), str(web.root / "To")}
        monkeypatch.setattr(volumes, "mounts", lambda: mounted)
    return web


def send(web, kind: str, paths: list[str], dest: str = "To", yes: bool = False):
    """Ask for a copy or move; with yes, also agree to what it says it would replace."""
    data = {"kind": kind, "path": paths, "dest": dest}
    answer = web.client.post("/transfer", data=data, headers=XHR)
    if yes and answer.status_code == 409:
        answer = web.client.post("/transfer", data={**data, "confirm": answer.get_json()["confirm"]}, headers=XHR)
    return answer


def work() -> list:
    """Run the queued jobs the way the worker does, and return their rows."""
    done = []
    while job := worker.claim_job():
        worker.run_job(job)
        done.append(db.job(job["id"]))
    for row in db.to_move():
        worker.move_to_trash(row)
    return done


# ---- Asking -------------------------------------------------------------------------------

def test_nothing_happens_until_confirmed(web):
    before = files(web)
    answer = send(web, "copy", ["From/a.txt", "From/b.txt", "From/Show"])
    asked = answer.get_json()
    assert answer.status_code == 409
    assert (asked["replaced"], asked["replaced_count"], asked["merged"]) == (["a.txt", "Show/e1.mkv"], 2, ["Show"])
    assert work() == [] and files(web) == before
    # Something else would be replaced by now: the user hasn't agreed to that.
    make(web, "To/b.txt", "just arrived")
    answer = web.client.post("/transfer", data={"kind": "copy", "path": ["From/a.txt", "From/b.txt", "From/Show"], "dest": "To",
                                                "confirm": asked["confirm"]}, headers=XHR)
    assert answer.status_code == 409 and answer.get_json()["replaced_count"] == 3
    assert work() == []


def test_folders_with_nothing_in_common_still_ask(web):
    make(web, "From/Other/x.txt", "x")
    make(web, "To/Other/y.txt", "y")
    asked = send(web, "move", ["From/Other"]).get_json()
    assert (asked["replaced_count"], asked["merged"]) == (0, ["Other"])
    assert send(web, "move", ["From/Other"], yes=True).status_code == 200
    [job] = work()
    assert job["note"] == "Moved. Merged with the folder that was there."
    assert {k: v for k, v in files(web).items() if "Other" in k} == {"To/Other/x.txt": "x", "To/Other/y.txt": "y"}
    assert not (web.root / "From/Other").exists() and db.active_marks() == {}


def test_no_question_without_a_conflict(web):
    assert send(web, "copy", ["From/b.txt"]).get_json()["ok"]
    [job] = work()
    assert job["note"] == "Copied." and files(web)["To/b.txt"] == "new b"


def test_a_copy_in_the_same_folder_gets_a_number(web):
    assert send(web, "copy", ["To/a.txt"]).get_json()["ok"]
    work()
    assert files(web)["To/a (1).txt"] == files(web)["To/a.txt"] == "old a"


def test_the_folder_it_is_in_is_never_replaced(web):
    """Moving From/Show/Show up to From: Show there holds the item itself."""
    make(web, "From/Show/Show/x.txt", "x")
    assert send(web, "move", ["From/Show/Show"], dest="From").get_json()["ok"]
    work()
    assert files(web)["From/Show (1)/x.txt"] == "x" and files(web)["From/Show/e1.mkv"] == "new e1"


def test_a_name_in_the_trash_is_not_a_conflict(web):
    path = web.root / "To/a.txt"
    db.mark("To/a.txt", False, path.stat().st_size, int(path.stat().st_mtime), 3600, origin="")   # couldn't move
    assert send(web, "copy", ["From/a.txt"]).get_json()["ok"]
    work()
    assert files(web)["To/a.txt"] == "old a" and files(web)["To/a (1).txt"] == "new a"


def test_one_that_cant_be_replaced_is_left_out(web, monkeypatch):
    monkeypatch.setattr(volumes, "mounts", lambda: {str(web.root / "To/Show/Inner")})
    answer = send(web, "move", ["From/Show"], yes=True)
    assert answer.status_code == 400 and "mounted volume" in answer.get_json()["problems"][0]


def test_a_video_being_shrunk_only_blocks_itself(web):
    """New episodes can join a show while one of the old ones is being shrunk."""
    job = web.queue("To/Show/e2.mkv")
    assert worker.claim_shrink()["id"] == job
    assert send(web, "move", ["From/Show"], yes=True).status_code == 200
    assert [j["status"] for j in work()] == ["done"]
    make(web, "From/Show/e2.mkv", "new e2")
    answer = send(web, "move", ["From/Show"], yes=True)
    assert answer.status_code == 400 and "“e2.mkv” there is being shrunk" in answer.get_json()["problems"][0]
    assert files(web)["To/Show/e2.mkv"] == "old e2"


@pytest.mark.parametrize("src, there", [("From/Mixed/x", "To/Mixed"), ("From/Mixed", "To/Mixed/x"),
                                        ("From/Mixed/x/y", "To/Mixed/x"), ("From/Mixed/x", "To/Mixed/x/y")])
def test_a_file_never_takes_a_folders_place(web, src, there):
    make(web, src, "one")
    make(web, there, "two")
    before = files(web)
    answer = send(web, "move", ["From/Mixed"], yes=True)
    assert answer.status_code == 400 and "a file on one side and a folder on the other" in answer.get_json()["problems"][0]
    assert work() == [] and files(web) == before


# ---- Replacing ----------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["copy", "move"])
def test_replaced_items_go_to_the_trash(anywhere, kind):
    web = anywhere
    make(web, "From/Show/Season 2/e3.mkv", "new e3")
    make(web, "From/Show/Extras/x.mkv", "new x")
    make(web, "To/Show/Extras/x.mkv", "old x")
    make(web, "To/Show/Extras/y.mkv", "old y")
    assert send(web, kind, ["From/a.txt", "From/b.txt", "From/Show"], yes=True).get_json()["count"] == 3
    jobs = work()
    assert [j["status"] for j in jobs] == ["done"] * 3, [j["note"] for j in jobs]
    assert [j["dest"] for j in jobs] == ["To/a.txt", "To/b.txt", "To/Show"]
    assert "The file it replaced is in the trash" in jobs[0]["note"] and "replaced" not in jobs[1]["note"]
    assert "Merged with the folder that was there. The 2 files it replaced are in the trash" in jobs[2]["note"]
    now = files(web)
    assert {k: v for k, v in now.items() if k.startswith("To/")} == {
        "To/a.txt": "new a", "To/b.txt": "new b", "To/Show/e1.mkv": "new e1", "To/Show/e2.mkv": "old e2",
        "To/Show/Season 2/e3.mkv": "new e3", "To/Show/Extras/x.mkv": "new x", "To/Show/Extras/y.mkv": "old y"}
    assert any(k.startswith("From/") for k in now) == (kind == "copy") == (web.root / "From/Show").exists()
    assert web.trashed("To/a.txt").read_text() == "old a"
    assert web.trashed("To/Show/e1.mkv").read_text() == "old e1"
    assert web.trashed("To/Show/Extras/x.mkv").read_text() == "old x"
    db.expedite()
    worker.run_once()
    assert files(web) == now and web.leftovers() == []


def test_deleted_items_waiting_in_place(web):
    """The fallback without a trash folder: they stay in the trash, and never pass for the new file."""
    for rel in ("From/Show/gone.mkv", "To/Show/e3.mkv"):
        path = make(web, rel, "deleted")
        db.mark(rel, False, path.stat().st_size, int(path.stat().st_mtime), 3600, origin="")
    make(web, "From/Show/e3.mkv", "new e3")
    assert send(web, "move", ["From/Show"]).get_json()["replaced"] == ["Show/e1.mkv"]
    send(web, "move", ["From/Show"], yes=True)
    assert [j["status"] for j in work()] == ["done"]
    assert files(web)["To/Show/e3.mkv"] == "new e3" and "To/Show/e3.mkv" not in db.active_marks()
    assert "From/Show/gone.mkv" in db.active_marks() and files(web)["From/Show/gone.mkv"] == "deleted"
    db.expedite()
    worker.run_once()
    assert "deleted" not in files(web).values() and files(web)["To/Show/e3.mkv"] == "new e3"


def test_restore_what_was_replaced(web):
    send(web, "move", ["From/a.txt"], yes=True)
    work()
    db.add_restore(db.trashed("To/a.txt"))
    worker.run_restore(worker.claim_rename())
    assert files(web)["To/a.txt"] == "new a" and files(web)["To/a (1).txt"] == "old a"


# ---- When it goes wrong -------------------------------------------------------------------

@pytest.mark.parametrize("stop", [worker.Cancelled(), OSError(errno.ENOSPC, "No space left on device")])
def test_a_copy_that_stops_leaves_the_old_one(web, monkeypatch, stop):
    before = files(web)

    def fail(*args):
        raise stop

    monkeypatch.setattr(worker, "verify", fail)
    send(web, "copy", ["From/Show"], yes=True)
    [job] = work()
    assert job["status"] in ("cancelled", "failed")
    assert files(web) == before and db.active_marks() == {} and web.leftovers() == []


def test_a_move_that_fails_puts_the_old_one_back(web, monkeypatch):
    before, real = files(web), os.rename

    def rename(a, b):
        if "From" in str(a):
            raise OSError(errno.EIO, "Input/output error")
        return real(a, b)

    monkeypatch.setattr(worker.os, "rename", rename)
    send(web, "move", ["From/a.txt"], yes=True)
    [job] = work()
    assert job["status"] == "failed"
    assert files(web) == before and db.active_marks() == {} and web.leftovers() == []


@pytest.mark.parametrize("kind", ["copy", "move"])
@pytest.mark.parametrize("item", ["a.txt", "Show/e1.mkv"])
@pytest.mark.parametrize("renames", [0, 1, 2])
def test_a_restart_never_loses_anything(anywhere, monkeypatch, kind, renames, item):
    """The container stops before the swap, between its two renames, or right after them."""
    web, real, count = anywhere, os.rename, [0]

    def rename(a, b):
        if count[0] == renames:
            raise SystemExit
        count[0] += 1
        real(a, b)

    send(web, kind, ["From/" + item.split("/")[0]], yes=True)
    with monkeypatch.context() as m:
        m.setattr(worker.os, "rename", rename)
        if renames == 2:
            m.setattr(worker.db, "mark", lambda *a, **k: (_ for _ in ()).throw(SystemExit()))
        with pytest.raises(SystemExit):
            worker.run_job(worker.claim_job())
    worker.recover_jobs()
    worker.recover_shrinks()
    worker.recover_trash()
    left = files(web)
    assert sorted(set(left.values())) == ["new a", "new b", "new e1", "old a", "old e1", "old e2"]
    assert left["To/" + item] == ("new" if renames == 2 else "old") + (" a" if item == "a.txt" else " e1")
    assert web.leftovers() == [] and db.active_marks() == {}


def test_the_old_one_gone_in_the_meantime(web):
    send(web, "move", ["From/a.txt"], yes=True)
    (web.root / "To/a.txt").unlink()
    [job] = work()
    assert job["status"] == "done" and job["note"] == "Moved." and files(web)["To/a.txt"] == "new a"


def test_a_merge_that_fails_part_way_can_be_done_again(web, monkeypatch):
    make(web, "From/Show/e2.mkv", "new e2")
    real = os.rename

    def rename(a, b):
        if str(a).endswith("From/Show/e2.mkv"):
            raise OSError(errno.EIO, "Input/output error")
        return real(a, b)

    with monkeypatch.context() as m:
        m.setattr(worker.os, "rename", rename)
        send(web, "move", ["From/Show"], yes=True)
        assert [j["status"] for j in work()] == ["failed"]
    assert files(web)["To/Show/e1.mkv"] == "new e1" and files(web)["To/Show/e2.mkv"] == "old e2"
    assert files(web)["From/Show/e2.mkv"] == "new e2"
    send(web, "move", ["From/Show"], yes=True)
    assert [j["status"] for j in work()] == ["done"]
    assert files(web)["To/Show/e2.mkv"] == "new e2" and not (web.root / "From/Show").exists()
    assert web.trashed("To/Show/e2.mkv").read_text() == "old e2"
