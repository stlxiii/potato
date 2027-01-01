"""Videos without subtitles (the check that opens videos), and marking what detect mode found as checked."""
import os
import shutil
import subprocess
import time
from collections import deque

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import detect  # noqa: E402
import media  # noqa: E402
import worker  # noqa: E402
from conftest import ff  # noqa: E402

CHECK = db.NO_SUBTITLES
VIDEO = ["-f", "lavfi", "-i", "testsrc=size=64x48:rate=5:duration=1"]


@pytest.fixture(scope="session")
def subbed(tmp_path_factory):
    """Tiny videos with a subtitle track: a French one, a forced one, and both kinds."""
    d = tmp_path_factory.mktemp("subbed")
    srt = d / "a.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nBonjour\n")
    made = {}
    for name, tracks in {"french": [0], "forced": ["forced"], "both": ["forced", 0]}.items():
        made[name] = d / f"{name}.mkv"
        ff(*VIDEO, *[x for _ in tracks for x in ("-i", str(srt))], "-map", "0:v",
           *[x for i in range(len(tracks)) for x in ("-map", f"{i + 1}:s")], "-c:v", "libx264", "-c:s", "srt",
           "-metadata:s:s:0", "language=fre",
           *[x for i, t in enumerate(tracks) for x in (f"-disposition:s:{i}", str(t))], str(made[name]))
    return made


@pytest.fixture
def scan(potato, monkeypatch):
    """Detect mode on with only the new check, pointed at the test folder."""
    monkeypatch.setattr(detect, "ROOT", potato.root)
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setattr(detect, "PACE", 0)
    monkeypatch.setenv("POTATO_DETECT", "1")
    monkeypatch.setenv("POTATO_DETECT_NOSUBS", "1")
    db.connect().close()
    potato.opened = []
    real = media.probe

    def probe(path, timeout=120):
        if path.is_relative_to(potato.root):  # a shrink looks at its copy too
            potato.opened.append(path.relative_to(potato.root).as_posix())
        return real(path, timeout)

    monkeypatch.setattr(detect.media, "probe", probe)

    def names(relist=False) -> None:
        detect.walk(deque([""]), detect.active(), relist, lambda: False)

    def run(relist=False) -> list[str]:
        """Look at everything, and return the videos it opened."""
        potato.opened.clear()
        names(relist)
        while detect.look_inside():
            pass
        return list(potato.opened)

    def found() -> dict[str, str]:
        with db.connect() as conn:
            return {r["rel"]: r["detail"] for r in conn.execute("SELECT rel, detail FROM findings WHERE check_id = ?", (CHECK,))}

    potato.names, potato.run, potato.found = names, run, found
    potato.client = app.app.test_client()
    return potato


def put(potato, *rels: str) -> None:
    for rel in rels:
        path = potato.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def fake(monkeypatch, subtitles: bool = False) -> None:
    """Every video reads fine, so tests about names and marks need no real ones."""
    real = detect.media.probe

    def probe(path, timeout=120):
        try:
            real(path, timeout)
        except (ValueError, OSError):
            pass
        return {"streams": [{"codec_type": "subtitle"}] if subtitles else []}
    monkeypatch.setattr(detect.media, "probe", probe)


# ---- Which videos are opened ------------------------------------------------------------

def without(files, exts=media.SUBTITLE_EXTS):
    return sorted(detect.without_subtitle_file(files, [], "", exts))


def test_a_subtitle_file_named_like_the_video_is_enough():
    assert without(["A.mkv", "A.srt", "B.mkv", "B.en.srt", "C.MP4", "c.fr.SRT", "D.mkv", "poster.jpg"]) == ["D.mkv"]
    assert without(["A.mkv", "Another.srt", "A 2.srt"]) == ["A.mkv"]


def test_forced_and_other_files_are_not_enough():
    assert without(["A.mkv", "A.en.forced.srt"]) == ["A.mkv"]
    assert without(["A.mkv", "A.en.forced.srt", "A.en.srt"]) == []
    assert without(["A.mkv", "A.txt"]) == ["A.mkv"]
    assert without(["A.mkv", "A.txt"], (".txt",)) == []
    assert without(["Forced.March.mkv", "Forced.March.srt"]) == []  # the word in the video's own name


def test_a_subtitle_goes_with_the_longest_name():
    assert without(["Show.mkv", "Show.S01E01.mkv", "Show.S01E01.en.srt"]) == ["Show.mkv"]


def test_hidden_videos_are_left_alone():
    assert without([".potato-3-A.mkv", "._A.mkv"]) == []


def test_what_counts_as_subtitles():
    sub = {"codec_type": "subtitle"}
    assert media.has_subtitles({"streams": [{"codec_type": "video"}, sub]})
    assert not media.has_subtitles({"streams": [{"codec_type": "video", "closed_captions": 0}]})
    assert media.has_subtitles({"streams": [{"codec_type": "video", "closed_captions": 1}]})
    assert not media.has_subtitles({"streams": [{**sub, "disposition": {"forced": 1}}]})
    assert media.has_subtitles({"streams": [{**sub, "disposition": {"forced": 1}}, {**sub, "disposition": {"forced": 0}}]})


# ---- Looking inside ---------------------------------------------------------------------

def test_real_videos(scan, clips, subbed):
    scan.add(clips.lean, "M/None.mkv")
    scan.add(clips.lean, "M/File.mkv")
    put(scan, "M/File.en.srt")
    scan.add(clips.garbage, "M/Broken.mkv")
    for name, clip in subbed.items():
        scan.add(clip, f"M/{name}.mkv")
    assert sorted(scan.run()) == ["M/Broken.mkv", "M/None.mkv", "M/both.mkv", "M/forced.mkv", "M/french.mkv"]
    assert scan.found() == {"M/None.mkv": "no", "M/forced.mkv": "no", "M/Broken.mkv": "error"}


def test_each_video_is_opened_once_until_it_changes(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "B/b.mkv")
    assert scan.run() == ["A/a.mkv", "B/b.mkv"]
    assert scan.run(relist=True) == []
    assert scan.found() == {"A/a.mkv": "no", "B/b.mkv": "no"}
    (scan.root / "A/a.mkv").write_bytes(b"longer")
    scan.names(relist=True)
    assert scan.found() == {"B/b.mkv": "no"}  # not known any more until it's opened
    assert scan.run() == ["A/a.mkv"]
    assert scan.found() == {"A/a.mkv": "no", "B/b.mkv": "no"}


def test_results_survive_turning_the_check_off(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv")
    scan.run()
    monkeypatch.setenv("POTATO_DETECT_NOSUBS", "0")
    monkeypatch.setenv("POTATO_DETECT_PARTIAL", "1")
    scan.names()
    assert scan.found() == {}
    monkeypatch.setenv("POTATO_DETECT_NOSUBS", "1")
    assert scan.run() == []
    assert scan.found() == {"A/a.mkv": "no"}


def test_adding_a_subtitle_file_clears_it(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv")
    scan.run()
    put(scan, "A/a.srt")
    scan.names(relist=True)
    assert scan.found() == {}


def test_an_unreadable_video_is_tried_again_a_day_later(scan, clips):
    scan.add(clips.garbage, "A/a.mkv")
    assert scan.run() == ["A/a.mkv"]
    assert scan.run(relist=True) == []
    with db.connect() as conn:
        conn.execute("UPDATE detect_videos SET at = at - ?", (detect.RETRY_UNREADABLE + 5,))
    assert scan.found() == {"A/a.mkv": "error"}  # still shown meanwhile
    assert scan.run() == ["A/a.mkv"]


def test_a_probe_that_hangs_counts_as_unreadable(scan, monkeypatch):
    def hang(path, timeout):
        raise subprocess.TimeoutExpired("ffprobe", timeout)
    monkeypatch.setattr(detect.media, "probe", hang)
    put(scan, "a.mkv")
    scan.run()
    assert scan.found() == {"a.mkv": "error"}


def test_the_opened_folder_goes_first(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "M/S/in.mkv", "M/z.mkv", "Z/z.mkv")
    db.set_detect_focus("M")
    assert scan.run() == ["M/z.mkv", "M/S/in.mkv", "A/a.mkv", "Z/z.mkv"]


def test_an_opened_page_has_its_own_videos_opened_at_once(scan, monkeypatch):
    fake(monkeypatch)
    monkeypatch.setattr(detect, "OPEN_PAUSE", 0)
    put(scan, "A/a.mkv", "M/1.mkv", "M/2.mkv", "M/S/3.mkv", "M2/4.mkv")
    scan.names()
    with pytest.raises(detect.Interrupted):
        detect.look_inside_opened("M", lambda: True)
    assert scan.opened == []
    monkeypatch.setattr(detect, "FOCUS_VIDEOS", 2)
    detect.look_inside_opened("M", lambda: False)
    assert scan.opened == ["M/1.mkv", "M/2.mkv"]  # the rest waits for its turn
    detect.look_inside_opened("M", lambda: False)
    assert scan.opened[2:] == ["M/S/3.mkv"]


def test_at_home_they_go_by_path(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "B/b.mkv", "A/a.mkv", "C/c.mkv")
    db.set_detect_focus("")
    assert scan.run() == ["A/a.mkv", "B/b.mkv", "C/c.mkv"]


def test_links_and_videos_gone_since_are_not_opened(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "A/b.mkv")
    (scan.outside / "x.mkv").write_bytes(b"x")
    (scan.root / "A/link.mkv").symlink_to(scan.outside / "x.mkv")
    scan.names()
    (scan.root / "A/a.mkv").unlink()
    while detect.look_inside():
        pass
    assert scan.opened == ["A/b.mkv"]
    assert scan.found() == {"A/b.mkv": "no"}


def test_a_video_renamed_while_it_was_open_is_not_mixed_up(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "a.mkv")
    scan.names()
    row = db.next_video("", 0)
    with db.connect() as conn:
        db.rename_marks("a.mkv", "b.mkv", conn)
    db.video_opened(row, "no")
    assert scan.found() == {}


def to_trash(scan, rel: str) -> None:
    path = scan.root / rel
    db.mark(rel, path.is_dir(), path.stat().st_size, int(path.stat().st_mtime), 3600)
    for row in db.to_move():
        worker.move_to_trash(row)


def restore(scan, origin: str) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs (kind, src, dest_dir, is_dir, status, created_at) VALUES ('restore', ?, '', 0, 'pending', ?)",
                     (scan.trashed(origin).relative_to(scan.root).as_posix(), int(time.time())))
    worker.run_restore(worker.claim_rename())


def test_the_trash_is_not_opened_and_restoring_needs_no_new_look(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "A/b.mkv", "B/S/c.mkv")
    scan.run()
    to_trash(scan, "A/a.mkv")
    to_trash(scan, "B")
    assert scan.run(relist=True) == []
    assert scan.found() == {"A/b.mkv": "no"}
    restore(scan, "A/a.mkv")
    restore(scan, "B")
    assert scan.run(relist=True) == []
    assert scan.found() == {"A/a.mkv": "no", "A/b.mkv": "no", "B/S/c.mkv": "no"}


# ---- Marked as checked ------------------------------------------------------------------

def checked(scan) -> set[str]:
    with db.connect() as conn:
        return {r["rel"] for r in conn.execute("SELECT rel FROM checked")}


def press(scan, path: str, on: int = 1, inside: int = 0):
    return scan.client.post("/detect/checked", data={"path": path, "on": on, "inside": inside},
                            headers={"X-Requested-With": "XMLHttpRequest"})


def state(scan, path: str = "") -> dict:
    return scan.client.get("/detect", query_string={"path": path}).get_json()


def test_mark_and_undo(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv")
    scan.run()
    assert "No subtitles" in state(scan, "A")["flags"]["A/a.mkv"][0]
    assert press(scan, "A/a.mkv").get_json() == {"ok": True, "count": 1}
    now = state(scan, "A")
    assert now["flags"] == {} and "No subtitles" in now["checked"]["A/a.mkv"][0]
    home = state(scan)
    assert home["inside"] == [] and home["checked_inside"] == ["A"]
    assert db.detect_count([CHECK]) == 0
    html = scan.client.get("/", query_string={"path": "A"}).get_data(as_text=True)
    assert 'class="row"' in html and 'data-checked="No subtitles' in html
    scan.run(relist=True)
    assert state(scan, "A")["flags"] == {}  # a new look doesn't bring it back
    assert press(scan, "A/a.mkv", on=0).get_json()["count"] == 1
    assert "A/a.mkv" in state(scan, "A")["flags"] and state(scan)["inside"] == ["A"]


def test_a_different_problem_still_shows(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "Season 1/S02E01.mkv")
    scan.run()
    press(scan, "Season 1/S02E01.mkv")
    monkeypatch.setenv("POTATO_DETECT_SEASON", "1")
    scan.run()
    now = state(scan, "Season 1")
    assert len(now["flags"]["Season 1/S02E01.mkv"]) == 1 and "season" in now["flags"]["Season 1/S02E01.mkv"][0]
    assert len(now["checked"]["Season 1/S02E01.mkv"]) == 1


def test_everything_inside_a_folder(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "A/S/b.mkv", "A2/c.mkv")
    scan.run()
    assert press(scan, "A", inside=1).get_json()["count"] == 2
    assert checked(scan) == {"A/a.mkv", "A/S/b.mkv"}
    put(scan, "A/new.mkv")
    scan.run(relist=True)
    assert list(state(scan, "A")["flags"]) == ["A/new.mkv"]  # only what was there then
    assert press(scan, "A", on=0, inside=1).get_json()["count"] == 2
    assert checked(scan) == set()


def test_marking_works_in_read_only_mode_and_only_for_what_is_there(scan, monkeypatch):
    fake(monkeypatch)
    monkeypatch.setenv("POTATO_READ_ONLY", "1")
    put(scan, "a.mkv")
    scan.run()
    assert press(scan, "a.mkv").get_json()["count"] == 1
    assert press(scan, "a.mkv").get_json()["count"] == 0
    assert press(scan, "gone.mkv").status_code == 404
    assert press(scan, "../outside/x").status_code == 404
    assert scan.client.post("/detect/checked", data={"path": "a.mkv", "on": 0}, headers={"Origin": "http://evil"}).status_code == 403
    assert checked(scan) == {"a.mkv"}


def job(scan, kind: str, src: str, dest_dir: str, dest: str | None = None) -> None:
    with db.connect() as conn:
        conn.execute("INSERT INTO jobs (kind, src, dest_dir, dest, is_dir, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                     (kind, src, dest_dir, dest, (scan.root / src).is_dir(), int(time.time())))
    if kind == "rename":
        worker.run_rename(worker.claim_rename())
    else:
        worker.run_job(worker.claim_job())


def test_the_mark_follows_a_rename_and_a_move(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/S/a.mkv", "A_S/a.mkv", "B/b.mkv")
    scan.run()
    press(scan, "A", inside=1)
    job(scan, "rename", "A/S/a.mkv", "A/S", "A/S/new.mkv")
    assert checked(scan) == {"A/S/new.mkv"}
    job(scan, "rename", "A", "", "C")
    assert checked(scan) == {"C/S/new.mkv"}
    job(scan, "move", "C/S", "B")
    assert checked(scan) == {"B/S/new.mkv"}
    assert scan.run(relist=True) == []  # and nothing is opened again
    assert scan.found() == {"B/S/new.mkv": "no", "A_S/a.mkv": "no", "B/b.mkv": "no"}


def test_the_mark_goes_along_to_another_volume(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/F/a.mkv")
    (scan.root / "B").mkdir()
    scan.run()
    press(scan, "A/F/a.mkv")
    monkeypatch.setattr(worker.volumes, "top", lambda path, root: path)
    job(scan, "move", "A/F", "B")
    assert checked(scan) == {"A/F/a.mkv", "B/F/a.mkv"}  # the original is on its way to the trash


def test_the_mark_goes_to_the_trash_and_back_but_not_past_it(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv")
    scan.run()
    press(scan, "A/a.mkv")
    to_trash(scan, "A/a.mkv")
    put(scan, "A/a.mkv")
    scan.run(relist=True)
    assert list(state(scan, "A")["flags"]) == ["A/a.mkv"]  # a new one with the same name
    (scan.root / "A/a.mkv").unlink()
    restore(scan, "A/a.mkv")
    assert checked(scan) == {"A/a.mkv"}
    to_trash(scan, "A")
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM marks WHERE status = 'pending'").fetchone()
        worker.process(conn, row)
    assert not (scan.root / "A").exists() and checked(scan) == set()
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM detect_videos").fetchone()[0] == 0


def test_the_mark_stays_on_a_shrunk_video_and_its_original(scan, clips):
    scan.add(clips.avi, "A/old.avi")
    scan.run()
    press(scan, "A/old.avi")
    assert scan.shrink("A/old.avi")["status"] == "done"
    original = scan.trashed("A/old.avi").relative_to(scan.root).as_posix()
    assert checked(scan) == {"A/old.mkv", original}
    scan.run(relist=True)
    assert state(scan, "A")["flags"] == {}


def test_replacing_a_checked_file_takes_its_mark_to_the_trash(scan, monkeypatch):
    fake(monkeypatch)
    put(scan, "A/a.mkv", "B/a.mkv")
    scan.run()
    press(scan, "B/a.mkv")
    with worker.FILES_LOCK:
        worker.swap_in(scan.root / "A/a.mkv", scan.root / "B/a.mkv")
    with db.connect() as conn:
        db.rename_marks("A/a.mkv", "B/a.mkv", conn)
    assert checked(scan) == {scan.trashed("B/a.mkv").relative_to(scan.root).as_posix()}


def test_removing_your_own_check_forgets_its_marks(scan, monkeypatch):
    check_id = db.save_custom_check(None, "Nfo", "files", "*.nfo", True)
    put(scan, "a.nfo")
    scan.run()
    press(scan, "a.nfo")
    assert checked(scan) == {"a.nfo"}
    db.delete_custom_check(check_id)
    assert checked(scan) == set()
