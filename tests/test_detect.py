"""Detect mode: the checks, the scanner (detect.py) and the yellow rows in the web app."""
import os
import shutil
import time
from collections import deque

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import detect  # noqa: E402


@pytest.fixture
def scan(potato, monkeypatch):
    """Detect mode on with both checks, pointed at the test folder."""
    monkeypatch.setattr(detect, "ROOT", potato.root)
    monkeypatch.setattr(detect, "PACE", 0)
    for env in ("POTATO_DETECT", "POTATO_DETECT_SUBTITLES", "POTATO_DETECT_PARTIAL"):
        monkeypatch.setenv(env, "1")
    db.connect().close()

    def run() -> int:
        return detect.walk(deque([""]), detect.enabled(), False, lambda: False)

    def found() -> set[tuple[str, str]]:
        with db.connect() as conn:
            return {(r["rel"], r["check_id"]) for r in conn.execute("SELECT rel, check_id FROM findings")}

    potato.run, potato.found = run, found
    return potato


def put(potato, *rels: str) -> None:
    for rel in rels:
        path = potato.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


def touch_folder(potato, rel: str) -> None:
    """Move a folder's change time on, as adding or removing something in it does on a real disk
    (a test can do both within the same tick of the clock)."""
    path = potato.root / rel
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


# ---- The checks -------------------------------------------------------------------------

@pytest.mark.parametrize("files, flagged", [
    (["Film.mkv", "Film.srt", "Film.en.srt", "Film.en.forced.srt", "FILM.EN.SRT"], set()),
    (["Film.mkv", "Other.srt", "Film 2.srt"], {"Other.srt", "Film 2.srt"}),
    (["English.srt", "poster.jpg"], {"English.srt"}),                        # no video at all
    (["Film.2020.1080p.mkv", "Film.2020.1080p.fr.ass"], set()),               # dots in the name
    (["Part 1.mkv", "Part 2.mp4", "Part 2.en.vtt", "Part 3.en.vtt"], {"Part 3.en.vtt"}),
    (["Film.mkv", "Film.nfo", "notes.txt"], set()),                           # not subtitles
])
def test_subtitles_without_video(files, flagged):
    assert set(detect.subtitles_without_video(files, [])) == flagged


@pytest.mark.parametrize("name, flagged", [
    ("Film.mkv.part", True), ("Film.part", True), ("Film.PART", True),
    ("Show.S03E01.Part.1.1080p.mkv", False), ("Show.S03E01.Part.1.en.srt", False), ("Film.part01.rar", False),
    ("Part 1.mkv", False), ("partial.mkv", False), ("Film.mkv", False),
])
def test_partial_files(name, flagged):
    assert bool(detect.partial_files([name], [])) == flagged


def test_nothing_runs_while_detect_mode_is_off(scan, monkeypatch):
    assert detect.enabled() == ["partial", "subtitles"]
    monkeypatch.setenv("POTATO_DETECT", "0")
    assert detect.enabled() == []
    monkeypatch.setenv("POTATO_DETECT", "1")
    monkeypatch.setenv("POTATO_DETECT_PARTIAL", "0")
    assert detect.enabled() == ["subtitles"]


# ---- The scanner ------------------------------------------------------------------------

def library(potato) -> None:
    put(potato, "Movies/Film (2020)/Film (2020).mkv", "Movies/Film (2020)/Film (2020).en.srt",
        "Movies/Film (2020)/Old.srt", "Movies/Other/x.mkv.part", "Movies/Other/x.part01.rar",
        ".hidden/stray.srt", "top.part")


def test_finds_problems_and_leaves_hidden_folders_alone(scan):
    library(scan)
    scan.run()
    assert scan.found() == {("Movies/Film (2020)/Old.srt", "subtitles"), ("Movies/Other/x.mkv.part", "partial"),
                            ("top.part", "partial")}


def test_fixing_a_problem_clears_it_on_the_next_look(scan):
    library(scan)
    scan.run()
    folder = scan.root / "Movies/Film (2020)"
    os.rename(folder / "Old.srt", folder / "Film (2020).fr.srt")
    touch_folder(scan, "Movies/Film (2020)")
    scan.run()
    assert ("Movies/Film (2020)/Old.srt", "subtitles") not in scan.found()
    assert ("Movies/Other/x.mkv.part", "partial") in scan.found()


def test_unchanged_folders_are_not_listed_again(scan):
    library(scan)
    scan.run()
    checks = detect.enabled()
    subfolders, listed = detect.visit("Movies", checks, relist=False)
    assert not listed and sorted(subfolders) == ["Movies/Film (2020)", "Movies/Other"]
    assert detect.visit("Movies", checks, relist=True)[1]  # the daily pass lists it anyway
    touch_folder(scan, "Movies")
    assert detect.visit("Movies", checks, relist=False)[1]


def test_a_removed_folder_is_forgotten(scan):
    library(scan)
    scan.run()
    shutil.rmtree(scan.root / "Movies/Other")
    touch_folder(scan, "Movies")
    scan.run()
    assert ("Movies/Other/x.mkv.part", "partial") not in scan.found()
    assert db.detect_folder("Movies/Other") is None


def test_a_check_turned_off_drops_its_findings_on_the_next_look(scan, monkeypatch):
    library(scan)
    scan.run()
    monkeypatch.setenv("POTATO_DETECT_PARTIAL", "0")
    scan.run()
    assert scan.found() == {("Movies/Film (2020)/Old.srt", "subtitles")}


def test_a_pass_stops_when_a_page_is_opened_and_can_carry_on(scan, monkeypatch):
    library(scan)
    monkeypatch.setattr(detect, "LOOK_EVERY", 0)
    queue = deque([""])
    with pytest.raises(detect.Interrupted):
        detect.walk(queue, detect.enabled(), False, lambda: True)
    assert queue == deque([""])  # nothing taken off: the pass carries on from here later
    detect.walk(queue, detect.enabled(), False, lambda: False)
    assert not queue and ("top.part", "partial") in scan.found()


def test_the_opened_folder_is_always_listed(scan):
    library(scan)
    scan.run()
    os.rename(scan.root / "Movies/Other/x.mkv.part", scan.root / "Movies/Other/y.mkv.part")
    # Same change time as before, as on a share where the file sits on another disk.
    st = (scan.root / "Movies/Other").stat()
    os.utime(scan.root / "Movies/Other", ns=(st.st_atime_ns, db.detect_folder("Movies/Other")["mtime_ns"]))
    detect.walk(deque(["Movies/Other"]), detect.enabled(), False, lambda: False, start="Movies/Other")
    assert ("Movies/Other/y.mkv.part", "partial") in scan.found()
    assert ("Movies/Other/x.mkv.part", "partial") not in scan.found()


# ---- In the web app ---------------------------------------------------------------------

@pytest.fixture
def web(scan, monkeypatch):
    monkeypatch.setattr(app, "ROOT", scan.root)
    monkeypatch.setattr(app, "can_write", lambda d: not app.read_only() and os.access(d, os.W_OK))
    scan.client = app.app.test_client()
    library(scan)
    scan.run()
    return scan


def row_class(html: str, name: str) -> str:
    start = html.index(f'data-name="{name}"')
    return html[html.rindex("<li ", 0, start):start]


def test_items_that_need_fixing_are_yellow(web):
    html = web.client.get("/", query_string={"path": "Movies"}).get_data(as_text=True)
    assert 'class="row flag-inside"' in row_class(html, "Film (2020)")
    assert 'class="row flag-inside"' in row_class(html, "Other")
    html = web.client.get("/", query_string={"path": "Movies/Film (2020)"}).get_data(as_text=True)
    assert 'class="row flag"' in row_class(html, "Old.srt")
    assert 'class="row"' in row_class(html, "Film (2020).en.srt")
    assert 'data-flags="Subtitle without a video' in html


def test_opening_a_folder_sends_detect_there_first(web):
    before = time.time()
    web.client.get("/", query_string={"path": "Movies/Other"})
    focus = db.detect_focus()
    assert focus["rel"] == "Movies/Other" and focus["at"] >= before


def test_the_page_can_ask_what_was_found(web):
    d = web.client.get("/detect", query_string={"path": "Movies"}).get_json()
    assert d == {"ok": True, "on": True, "flags": {}, "inside": ["Movies/Film (2020)", "Movies/Other"]}
    d = web.client.get("/detect", query_string={"path": ""}).get_json()
    assert d["flags"] == {"top.part": [detect.CHECKS["partial"].message]} and d["inside"] == ["Movies"]
    assert web.client.get("/detect", query_string={"path": "../outside"}).status_code == 400


def test_nothing_is_yellow_with_detect_mode_off_or_the_check_off(web, monkeypatch):
    monkeypatch.setenv("POTATO_DETECT_SUBTITLES", "0")
    html = web.client.get("/", query_string={"path": "Movies"}).get_data(as_text=True)
    assert 'class="row"' in row_class(html, "Film (2020)") and 'class="row flag-inside"' in row_class(html, "Other")
    monkeypatch.setenv("POTATO_DETECT", "0")
    html = web.client.get("/", query_string={"path": "Movies"}).get_data(as_text=True)
    assert "flag" not in row_class(html, "Other")
    assert web.client.get("/detect", query_string={"path": "Movies"}).get_json()["on"] is False
