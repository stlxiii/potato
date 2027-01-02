"""Editing lines of a subtitle file: the bytes (texts.py), the worker that writes them, and the page."""
import json
import os
import threading

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import texts  # noqa: E402
import worker  # noqa: E402

SRT = "1\r\n00:00:01,000 --> 00:00:02,000\r\nHéllo\r\n\r\n2\r\n"


# ---- Changing lines ---------------------------------------------------------------------

@pytest.mark.parametrize("data", [
    SRT.encode(), b"\xef\xbb\xbf" + SRT.encode(), SRT.encode("cp1252"),
    b"\xff\xfe" + SRT.encode("utf-16-le"), b"\xfe\xff" + SRT.encode("utf-16-be")])
def test_only_the_line_changes_whatever_the_encoding(data):
    out = texts.edit(data, ".srt", [[2, "Salut é"]])
    text, bom, codec = texts.decode(data, ".srt")
    assert out == bom + text.replace("Héllo", "Salut é").encode(codec)


def test_endings_stay_as_they_are():
    assert texts.edit(b"a\nb\r\nc\rd\xc2\x85e\xe2\x80\xa8f", ".srt", [[0, "A"], [2, ""]]) == b"A\nb\r\n\rd\xc2\x85e\xe2\x80\xa8f"
    assert texts.lines("a\nb\r\nc\rd\x85e\n") == ["a", "b", "c", "d\x85e", ""]


@pytest.mark.parametrize("changes", [None, [], "x", [[9, "x"]], [[-1, "x"]], [[0]], [["0", "x"]], [[True, "x"]], [[0, 5]],
                                     [[0, "a\nb"]], [[0, "a\rb"]], [[0, "\0"]], [[0, "\ud800"]]])
def test_bad_changes_are_refused(changes):
    with pytest.raises(ValueError):
        texts.edit(b"a\nb", ".srt", changes)


def test_what_an_old_encoding_lacks_is_refused():
    with pytest.raises(ValueError, match="♪"):
        texts.edit("é\n".encode("cp1252"), ".srt", [[0, "é ♪"]])


def test_a_file_with_unreadable_characters_is_not_editable():
    assert not texts.editable(b"caf\x81\xe9", ".srt")
    with pytest.raises(ValueError):
        texts.edit(b"caf\x81\xe9\nb", ".srt", [[1, "c"]])


def test_a_change_that_would_read_differently_is_refused():
    with pytest.raises(ValueError):
        texts.edit("é".encode("cp1252"), ".srt", [[0, "Ã©"]])  # those two bytes are é in UTF-8


# ---- The worker -------------------------------------------------------------------------

def put(potato, rel: str = "Film/Film.srt", data: bytes = SRT.encode()):
    path = potato.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def edit(path, rel="Film/Film.srt", changes=None, version=None):
    job_id = db.add_edit(rel, version or texts.version(path.read_bytes()), changes or [[2, "Hi"]])
    worker.run_edit(worker.claim_rename())
    return db.job(job_id)


def test_the_worker_writes_it(potato):
    path = put(potato)
    path.chmod(0o640)
    job = edit(path)
    assert (job["status"], job["data"]) == ("done", texts.version(path.read_bytes()))
    assert path.read_bytes() == SRT.replace("Héllo", "Hi").encode()
    assert path.stat().st_mode & 0o777 == 0o640
    assert os.listdir(path.parent) == ["Film.srt"]


def test_a_file_changed_meanwhile_is_kept(potato):
    path = put(potato)
    job = edit(path, version="0" * 64)
    assert job["status"] == "failed" and "changed" in job["note"] and job["data"] is None
    assert path.read_bytes() == SRT.encode() and os.listdir(path.parent) == ["Film.srt"]


def test_a_failed_swap_puts_the_old_one_back(potato, monkeypatch):
    path = put(potato)
    real = os.rename

    def rename(a, b):
        if str(a).endswith(".new"):
            raise OSError(5, "no luck")
        real(a, b)
    monkeypatch.setattr(worker.os, "rename", rename)
    assert edit(path)["status"] == "failed"
    assert path.read_bytes() == SRT.encode() and os.listdir(path.parent) == ["Film.srt"]


def test_links_and_trashed_files_are_refused(potato):
    path = put(potato)
    (path.parent / "link.srt").symlink_to(path)
    assert edit(path, rel="Film/link.srt")["status"] == "failed"
    db.mark("Film", True, 1, 1, 3600)
    assert edit(path)["status"] == "failed"
    assert path.read_bytes() == SRT.encode()


def test_read_only_mode_holds_it_back(potato):
    db.add_edit("Film/Film.srt", "x", [[0, "x"]])
    assert worker.claim_rename(read_only=True) is None


@pytest.mark.parametrize("files, content, status", [
    ({"Film.srt": b"old", "new": b"half"}, b"old", "failed"),   # stopped while writing
    ({"old": b"old", "new": b"new"}, b"new", "done"),           # between the two renames
    ({"Film.srt": b"new", "old": b"old"}, b"new", "done"),      # before tidying up
    ({"old": b"old"}, b"old", "failed"),
    ({"Film.srt": b"old"}, b"old", "failed")])
def test_after_a_restart_the_file_is_whole(potato, files, content, status):
    job_id = db.add_edit("Film/Film.srt", "x", [[0, "x"]])
    worker.claim_rename()
    for name, data in files.items():
        put(potato, f"Film/{name if name == 'Film.srt' else f'.potato-edit-{job_id}.{name}'}", data)
    worker.recover_jobs()
    assert (potato.root / "Film/Film.srt").read_bytes() == content
    assert os.listdir(potato.root / "Film") == ["Film.srt"]
    assert db.job(job_id)["status"] == status


# ---- In the web app ---------------------------------------------------------------------

@pytest.fixture
def web(potato, monkeypatch):
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setattr(app, "can_write", lambda d: not app.read_only() and os.access(d, os.W_OK))
    potato.client = app.app.test_client()
    db.connect().close()

    def send(run=True, headers=None, **fields):
        if run:
            def work():
                for _ in range(200):
                    job = worker.claim_rename()
                    if job:
                        return worker.run_edit(job)
                    worker.time.sleep(0.02)
            threading.Thread(target=work, daemon=True).start()
        return potato.client.post("/view/edit", json=fields, headers={"X-Requested-With": "XMLHttpRequest"} if headers is None else headers)

    potato.send = send
    potato.page = lambda rel: potato.client.get("/view", query_string={"path": rel}).get_data(as_text=True)
    return potato


def test_the_page_shows_lines_and_saves_one(web):
    path = put(web)
    html = web.page("Film/Film.srt")
    version = texts.version(path.read_bytes())
    assert '<div class="ln">Héllo</div><div class="ln"></div><div class="ln">2</div>' in html
    assert json.dumps(version) in html and "can-edit" in html and 'id="replace-all"' in html
    answer = web.send(path="Film/Film.srt", version=version, changes=[[2, "Hi <b>"]]).get_json()
    assert answer == {"ok": True, "version": texts.version(path.read_bytes())}
    assert "Hi &lt;b&gt;" in web.page("Film/Film.srt")


def test_what_cannot_be_edited_can_still_be_searched(web, monkeypatch):
    path = put(web)
    monkeypatch.setenv("POTATO_READ_ONLY", "1")
    html = web.page("Film/Film.srt")
    assert "can-edit" not in html and 'id="replace-all"' not in html and 'id="find-text"' in html and "Read-only mode" in html
    assert web.send(run=False, path="Film/Film.srt", version=texts.version(path.read_bytes()), changes=[[2, "x"]]).status_code == 409


def test_only_subtitles_and_only_from_potato(web):
    path = put(web, "Film/notes.txt")
    good = {"version": texts.version(path.read_bytes()), "changes": [[2, "x"]]}
    assert 'id="lines"' not in web.page("Film/notes.txt")
    assert web.send(run=False, path="Film/notes.txt", **good).status_code == 409
    put(web)
    assert web.send(run=False, path="../outside/x.srt", **good).status_code == 409
    assert web.send(run=False, path="Film/Film.srt", version="old", changes=[[2, "x"]]).status_code == 409
    assert web.send(run=False, path="Film/Film.srt", version=good["version"], changes=[[99, "x"]]).status_code == 409
    assert web.send(run=False, headers={"Origin": "http://evil"}, path="Film/Film.srt", **good).status_code == 403
    assert web.client.post("/view/edit", data="nonsense", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 409


def test_without_a_worker_nothing_is_saved_later(web, monkeypatch):
    path = put(web)
    monkeypatch.setattr(app, "EDIT_WAIT", 0.1)
    assert web.send(run=False, path="Film/Film.srt", version=texts.version(path.read_bytes()), changes=[[2, "x"]]).status_code == 503
    assert worker.claim_rename() is None
