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
        return detect.walk(deque([""]), detect.active(), False, lambda: False)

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


@pytest.mark.parametrize("folder, name, flagged", [
    ("Season 2", "Show.S02E05.mkv", False), ("season 02", "show.s02e5.1080p.MKV", False),
    ("Season 2", "Show - s2e05.en.srt", False), ("SEASON 12 (2010)", "Show S12E100.mp4", False),
    ("Season 00", "Show S00E03.mkv", False), ("Season 2", "Show.S02E05E06.mkv", False),
    ("Season 2", "Show.S03E05.mkv", True), ("Season 2", "Show.S12E05.mkv", True),  # another season's
    ("Season 1", "Show.S11E05.srt", True), ("Season 20", "Show.S02E05.mkv", True),
    ("Season 2", "Show.S01E01.S02E01.mkv", False), ("Season 2", "Show_S03E05.mkv", True),
    ("Season 2", "Pilot.mkv", False), ("Season 2", "Show.3x05.mkv", False),         # not numbered S00E00
    ("Season 2", "05 Pilot.mkv", False), ("Season 2", "Show.S03Extra.mkv", False), ("Season 2", "Show [A7S3E1F0].mkv", False),
    ("Season 2", "S03E05.jpg", False), ("Season 2", "S03E05.nfo", False),            # not a video or subtitle
    ("Season 2010", "S03E05.mkv", False), ("Specials", "S03E05.mkv", False),         # not one or two digits
    ("My Season 2", "S03E05.mkv", False), ("Season Two", "S03E05.mkv", False), ("", "S03E05.mkv", False),
])
def test_episodes_in_the_wrong_season(folder, name, flagged):
    assert bool(detect.wrong_season([name], [], folder)) == flagged


def test_the_season_check_finds_files_and_knows_your_subtitles(scan, monkeypatch):
    monkeypatch.setenv("POTATO_DETECT_SUBTITLES", "0")
    put(scan, "Show/Season 1/Show.S01E01.mkv", "Show/Season 1/Show.S02E01.mkv", "Show/Season 1/Show.S02E01.sup")
    scan.run()
    assert scan.found() == set()  # off until it's turned on
    monkeypatch.setenv("POTATO_DETECT_SEASON", "1")
    scan.run()
    assert scan.found() == {("Show/Season 1/Show.S02E01.mkv", "season")}
    monkeypatch.setenv("POTATO_SUBTITLE_EXTS", "srt, sup")
    scan.run()
    assert scan.found() == {("Show/Season 1/Show.S02E01.mkv", "season"), ("Show/Season 1/Show.S02E01.sup", "season")}


def test_your_own_subtitle_extensions_are_looked_for(scan, monkeypatch):
    put(scan, "Film/Film.mkv", "Film/Other.srt", "Film/Other.sup")
    scan.run()
    assert scan.found() == {("Film/Other.srt", "subtitles")}
    before = detect.signature(detect.active())
    monkeypatch.setenv("POTATO_SUBTITLE_EXTS", "sup")
    assert detect.signature(detect.active()) != before  # so the folder is listed again, though it's unchanged
    scan.run()
    assert scan.found() == {("Film/Other.sup", "subtitles")}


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
    checks = detect.active()
    subfolders, listed = detect.visit("Movies", checks, relist=False, trashed={})
    assert not listed and sorted(subfolders) == ["Movies/Film (2020)", "Movies/Other"]
    assert detect.visit("Movies", checks, relist=True, trashed={})[1]  # the daily pass lists it anyway
    touch_folder(scan, "Movies")
    assert detect.visit("Movies", checks, relist=False, trashed={})[1]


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
        detect.walk(queue, detect.active(), False, lambda: True)
    assert queue == deque([""])  # nothing taken off: the pass carries on from here later
    detect.walk(queue, detect.active(), False, lambda: False)
    assert not queue and ("top.part", "partial") in scan.found()


def test_the_opened_folder_is_always_listed(scan):
    library(scan)
    scan.run()
    os.rename(scan.root / "Movies/Other/x.mkv.part", scan.root / "Movies/Other/y.mkv.part")
    # Same change time as before, as on a share where the file sits on another disk.
    st = (scan.root / "Movies/Other").stat()
    os.utime(scan.root / "Movies/Other", ns=(st.st_atime_ns, db.detect_folder("Movies/Other")["mtime_ns"]))
    detect.walk(deque(["Movies/Other"]), detect.active(), False, lambda: False, start="Movies/Other")
    assert ("Movies/Other/y.mkv.part", "partial") in scan.found()
    assert ("Movies/Other/x.mkv.part", "partial") not in scan.found()


def trash(potato, rel: str) -> None:
    path = potato.root / rel
    db.mark(rel, path.is_dir(), 1, int(path.stat().st_mtime), 3600)


def test_items_in_the_trash_are_not_flagged_until_restored(scan):
    put(scan, "A/film.mkv.part", "B/Season 1/Old.srt")
    scan.run()
    both = {("A/film.mkv.part", "partial"), ("B/Season 1/Old.srt", "subtitles")}
    assert scan.found() == both
    trash(scan, "A/film.mkv.part")
    trash(scan, "B")  # a whole folder: nothing inside it counts either
    scan.run()
    assert scan.found() == set()
    detect.walk(deque(["B/Season 1"]), detect.active(), False, lambda: False, start="B/Season 1")
    assert scan.found() == set()  # opened from the trash
    assert db.unmark("A/film.mkv.part") and db.unmark("B")
    scan.run()
    assert scan.found() == both


def test_a_video_in_the_trash_does_not_count_for_the_others(scan):
    put(scan, "Film/Film.mkv", "Film/Film.srt")
    poster = f"custom-{db.save_custom_check(None, 'Poster', 'missing', 'poster.*', True)}"
    scan.run()
    assert scan.found() == {("Film", poster)}
    trash(scan, "Film/Film.mkv")
    scan.run()
    assert scan.found() == {("Film/Film.srt", "subtitles")}  # left alone; no video, so no poster needed
    assert db.unmark("Film/Film.mkv")
    scan.run()
    assert scan.found() == {("Film", poster)}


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
    assert d == {"ok": True, "on": True, "flags": {}, "inside": ["Movies/Film (2020)", "Movies/Other"],
                 "checked": {}, "checked_inside": []}
    d = web.client.get("/detect", query_string={"path": ""}).get_json()
    assert d["flags"] == {"top.part": [detect.CHECKS["partial"].message]} and d["inside"] == ["Movies"]
    assert web.client.get("/detect", query_string={"path": "../outside"}).status_code == 400


def test_the_trash_is_not_yellow_even_before_the_next_look(web):
    trash(web, "top.part")
    trash(web, "Movies/Other")
    d = web.client.get("/detect", query_string={"path": ""}).get_json()
    assert d["flags"] == {} and d["inside"] == ["Movies"]
    d = web.client.get("/detect", query_string={"path": "Movies"}).get_json()
    assert d["inside"] == ["Movies/Film (2020)"]


def test_nothing_is_yellow_with_detect_mode_off_or_the_check_off(web, monkeypatch):
    monkeypatch.setenv("POTATO_DETECT_SUBTITLES", "0")
    html = web.client.get("/", query_string={"path": "Movies"}).get_data(as_text=True)
    assert 'class="row"' in row_class(html, "Film (2020)") and 'class="row flag-inside"' in row_class(html, "Other")
    monkeypatch.setenv("POTATO_DETECT", "0")
    html = web.client.get("/", query_string={"path": "Movies"}).get_data(as_text=True)
    assert "flag" not in row_class(html, "Other")
    assert web.client.get("/detect", query_string={"path": "Movies"}).get_json()["on"] is False


# ---- Your own checks --------------------------------------------------------------------

def add_check(kind: str, pattern: str, name: str = "Mine", enabled: bool = True) -> str:
    return f"custom-{db.save_custom_check(None, name, kind, pattern, enabled)}"


def test_your_checks_flag_files_folders_and_video_folders(scan):
    put(scan, "Movies/Film (2020)/Film (2020).mkv", "Movies/Film (2020)/Film.NFO", "Movies/Film (2020)/poster.jpg",
        "Movies/Bad name/Bad name.mkv", "Movies/Bad name/Sample/sample.mkv", "Movies/Notes/readme.txt", "loose.nfo")
    nfo = add_check("files", "*.nfo, *.exe")
    sample = add_check("folders", "sample")
    poster = add_check("missing", "poster.*, folder.jpg")
    year = add_check("misnamed", "* (????)")
    add_check("files", "*.txt", enabled=False)
    scan.run()
    assert scan.found() == {
        ("Movies/Film (2020)/Film.NFO", nfo), ("loose.nfo", nfo),
        ("Movies/Bad name/Sample", sample),
        ("Movies/Bad name", poster), ("Movies/Bad name/Sample", poster),   # videos but no poster
        ("Movies/Bad name", year), ("Movies/Bad name/Sample", year),       # no year in the name
    }


def test_editing_a_check_looks_again_and_removing_it_drops_its_findings(scan):
    put(scan, "a.nfo", "b.txt")
    check = add_check("files", "*.nfo")
    scan.run()
    assert scan.found() == {("a.nfo", check)}
    db.save_custom_check(int(check.split("-")[1]), "Mine", "files", "*.txt", True)
    scan.run()  # nothing changed on disk, but the check did: every folder is listed again
    assert scan.found() == {("b.txt", check)}
    db.delete_custom_check(int(check.split("-")[1]))
    assert scan.found() == set()


def test_your_checks_are_named_in_the_sheet(web):
    check_id = db.save_custom_check(None, "Info files", "files", "*.mkv.part", True)
    web.run()
    d = web.client.get("/detect", query_string={"path": "Movies/Other"}).get_json()
    assert d["flags"]["Movies/Other/x.mkv.part"] == [
        detect.CHECKS["partial"].message, "Named like “*.mkv.part” (your check “Info files”)."]
    assert check_id


@pytest.mark.parametrize("fields, error", [
    ({"name": "", "kind": "files", "pattern": "*.nfo"}, "Give the check a name"),
    ({"name": "x", "kind": "rm -rf", "pattern": "*.nfo"}, "Pick what the check looks at"),
    ({"name": "x", "kind": "files", "pattern": " , "}, "Add a name pattern"),
    ({"name": "x", "kind": "files", "pattern": "a/b"}, "without /"),
    ({"name": "x", "kind": "files", "pattern": ",".join(["*"] * 11)}, "up to 10 patterns"),
    ({"id": "abc", "name": "x", "kind": "files", "pattern": "*"}, "That check is gone"),
])
def test_bad_checks_are_refused(web, fields, error):
    r = web.client.post("/checks", data=fields, headers={"X-Requested-With": "XMLHttpRequest"})
    assert r.status_code in (400, 404) and error in r.get_json()["error"]
    assert db.custom_checks() == []


def test_checks_can_be_added_switched_and_removed(web):
    xhr = {"X-Requested-With": "XMLHttpRequest"}
    r = web.client.post("/checks", data={"name": " Info   files ", "kind": "files", "pattern": "*.nfo ,, *.EXE"}, headers=xhr)
    check = r.get_json()["checks"][0]
    assert check["name"] == "Info files" and check["pattern"] == "*.nfo, *.EXE" and check["enabled"]
    r = web.client.post("/checks/switch", data={"id": check["id"], "enabled": "0"}, headers=xhr)
    assert r.get_json()["checks"][0]["enabled"] is False
    r = web.client.post("/checks/delete", data={"id": check["id"]}, headers=xhr)
    assert r.get_json()["checks"] == []
    assert web.client.post("/checks/delete", data={"id": check["id"]}, headers=xhr).status_code == 404
