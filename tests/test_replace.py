"""Copying or moving onto a name that's taken: the page asks first, and what's replaced goes to the trash
only once the new item is ready to take its place."""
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


def send(web, kind: str, paths: list[str], dest: str = "To", replace: list[str] = ()):
    return web.client.post("/transfer", data={"kind": kind, "path": paths, "dest": dest, "replace": list(replace)}, headers=XHR)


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
    assert answer.status_code == 409
    assert answer.get_json()["conflicts"] == [{"name": "a.txt", "is_dir": False}, {"name": "Show", "is_dir": True}]
    # One of the two confirmed isn't enough: the other wasn't shown when the user said yes.
    assert send(web, "copy", ["From/a.txt", "From/Show"], replace=["a.txt"]).status_code == 409
    assert work() == [] and files(web) == before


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
    answer = send(web, "move", ["From/Show"], replace=["Show"])
    assert answer.status_code == 400 and "mounted volume" in answer.get_json()["problems"][0]
    job = web.queue("To/a.txt")
    assert worker.claim_shrink()["id"] == job
    answer = send(web, "move", ["From/a.txt"], replace=["a.txt"])
    assert answer.status_code == 400 and "being shrunk" in answer.get_json()["problems"][0]


# ---- Replacing ----------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["copy", "move"])
def test_replaced_items_go_to_the_trash(anywhere, kind):
    web = anywhere
    assert send(web, kind, ["From/a.txt", "From/b.txt", "From/Show"], replace=["a.txt", "Show"]).get_json()["count"] == 3
    jobs = work()
    assert [j["status"] for j in jobs] == ["done"] * 3, [j["note"] for j in jobs]
    assert [j["dest"] for j in jobs] == ["To/a.txt", "To/b.txt", "To/Show"]
    assert ["What it replaced is in the trash" in j["note"] for j in jobs] == [True, False, True]
    now = files(web)
    assert {k: v for k, v in now.items() if k.startswith("To/")} == {
        "To/a.txt": "new a", "To/b.txt": "new b", "To/Show/e1.mkv": "new e1"}
    assert any(k.startswith("From/") for k in now) == (kind == "copy")
    assert web.trashed("To/a.txt").read_text() == "old a"
    assert (web.trashed("To/Show") / "e2.mkv").read_text() == "old e2"
    db.expedite()
    worker.run_once()
    assert files(web) == now and web.leftovers() == []


def test_restore_what_was_replaced(web):
    send(web, "move", ["From/a.txt"], replace=["a.txt"])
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
    send(web, "copy", ["From/Show"], replace=["Show"])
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
    send(web, "move", ["From/a.txt"], replace=["a.txt"])
    [job] = work()
    assert job["status"] == "failed"
    assert files(web) == before and db.active_marks() == {} and web.leftovers() == []


@pytest.mark.parametrize("kind", ["copy", "move"])
@pytest.mark.parametrize("renames", [0, 1, 2])
def test_a_restart_never_loses_anything(anywhere, monkeypatch, kind, renames):
    """The container stops before the swap, between its two renames, or right after them."""
    web, real, count = anywhere, os.rename, [0]

    def rename(a, b):
        if count[0] == renames:
            raise SystemExit
        count[0] += 1
        real(a, b)

    send(web, kind, ["From/a.txt"], replace=["a.txt"])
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
    assert left["To/a.txt"] == ("new a" if renames == 2 else "old a")
    assert web.leftovers() == [] and db.active_marks() == {}


def test_the_old_one_gone_in_the_meantime(web):
    send(web, "move", ["From/a.txt"], replace=["a.txt"])
    (web.root / "To/a.txt").unlink()
    [job] = work()
    assert job["status"] == "done" and job["note"] == "Moved." and files(web)["To/a.txt"] == "new a"
