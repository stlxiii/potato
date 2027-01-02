"""The web app's side of renaming, viewing .md and .txt files, and naming a subtitle like another file.
Requests go through Flask's test client, signed in as the dev copy is (POTATO_DEV)."""
import os
import threading
import time

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import settings  # noqa: E402
import worker  # noqa: E402

XHR = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def web(potato, monkeypatch):
    monkeypatch.setattr(app, "ROOT", potato.root)
    # The test folders aren't mounted volumes, which can_write asks for: count any writable folder.
    monkeypatch.setattr(app, "can_write", lambda d: not app.read_only() and os.access(d, os.W_OK))
    db.connect().close()  # made before any thread opens it: switching a new file to WAL needs it alone
    potato.client = app.app.test_client()
    return potato


def put(potato, rel: str, data) -> None:
    path = potato.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())


def view(web, rel: str):
    return web.client.get("/view", query_string={"path": rel})


# ---- Viewing ----------------------------------------------------------------------------

def test_markdown_is_formatted_and_html_in_it_is_only_text(web):
    put(web, "Notes/a.md", "# Title\n\n<script>alert(1)</script>\n<form action=\"/delete\" method=\"post\"></form>\n\n"
        "[web](https://example.com) [other](b.txt) [video](film.mkv) [away](../../etc/x.txt) [js](javascript:alert(1))\n\n"
        "![a picture](https://example.com/x.png)\n")
    put(web, "Notes/b.txt", "hello")
    page = view(web, "Notes/a.md")
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "<h1>Title</h1>" in html
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert "<form action=\"/delete\"" not in html
    assert '<a href="https://example.com" target="_blank" rel="noopener noreferrer">' in html
    assert 'href="/view?path=Notes/b.txt"' in html
    assert "film.mkv" not in html and "etc/x.txt" not in html and 'href="javascript' not in html
    assert '<span class="img-alt">Picture: a picture</span>' in html and "<img" not in html
    assert "script-src 'nonce-" in page.headers["Content-Security-Policy"]


def test_text_is_shown_as_it_is(web):
    put(web, "a.txt", "<b>not bold</b>\nline 2")
    html = view(web, "a.txt").get_data(as_text=True)
    assert "<pre>&lt;b&gt;not bold&lt;/b&gt;\nline 2</pre>" in html


def test_older_windows_text_and_utf16_are_read(web):
    put(web, "cafe.txt", "café".encode("cp1252"))
    put(web, "wide.txt", "\ufeffwide text".encode("utf-16-le"))
    assert "café" in view(web, "cafe.txt").get_data(as_text=True)
    assert "wide text" in view(web, "wide.txt").get_data(as_text=True)


def test_long_file_shows_only_its_start(web, monkeypatch):
    monkeypatch.setattr(app, "VIEW_MAX", 10)
    put(web, "long.txt", "a" + "é" * 20)  # two bytes each: the cut at 10 bytes falls inside one
    html = view(web, "long.txt").get_data(as_text=True)
    assert "<pre>a" + "é" * 4 + "</pre>" in html and "only its first" in html


@pytest.mark.parametrize("rel", ["film.mkv", "Folder", "binary.txt", "missing.txt", "../outside/secret.txt",
                                 "link.txt", "fake.txt/"])
def test_other_files_are_not_shown(web, rel):
    put(web, "film.mkv", b"\x1a\x45\xdf\xa3")
    put(web, "binary.txt", b"bin\x00ary")
    (web.root / "Folder").mkdir()
    (web.outside / "secret.txt").write_text("secret")
    (web.root / "link.txt").symlink_to(web.outside / "secret.txt")
    page = view(web, rel)
    assert page.status_code == 302
    assert b"secret" not in page.get_data()


def test_subtitles_are_shown_as_text(web):
    put(web, "Film/Film.en.srt", "1\n00:00:01,000 --> 00:00:02,000\n<i>Caf\u00e9</i>\n")
    put(web, "Film/Film.fr.srt", "1\n00:00:01,000 --> 00:00:02,000\nCaf\u00e9\n".encode("cp1252"))
    put(web, "Film/Film.sub", b"\x00\x00\x01\xba")  # a VobSub picture file: not text
    html = view(web, "Film/Film.en.srt").get_data(as_text=True)
    assert '<div class="ln">1</div><div class="ln">00:00:01,000 --&gt; 00:00:02,000</div><div class="ln">&lt;i&gt;Caf\u00e9&lt;/i&gt;</div>' in html
    assert "Caf\u00e9" in view(web, "Film/Film.fr.srt").get_data(as_text=True)
    assert view(web, "Film/Film.sub").status_code == 302


def check(web, rel: str) -> bool:
    return web.client.get("/view/check", query_string={"path": rel}).get_json()["text"]


@pytest.mark.parametrize("rel, data", [
    ("Film.nfo", b"<movie><title>Film</title></movie>"), ("old.nfo", b"\xda\xc4\xc4\xbf \xb0\xb1\xb2 GROUP\r\n\x1a"),
    ("noext", b"plain"), (".plexmatch", b"title: Show"), ("site.url", b"[InternetShortcut]\r\nURL=https://example.com\r\n"),
    ("data.json", b"{}"), ("odd.whatever", "caf\u00e9".encode()), ("drawing.svg", b"<svg onload='alert(1)'/>"), ("empty", b""),
])
def test_any_text_file_can_be_read(web, rel, data):
    put(web, rel, data)
    assert check(web, rel) is True and view(web, rel).status_code == 200
    assert b"<svg onload" not in view(web, rel).get_data()  # shown as text, never as part of the page


@pytest.mark.parametrize("rel, data", [
    ("Thumbs.db", b"\xd0\xcf\x11\xe0\x00\x00"), ("noext", b"\x7fELF\x02\x01\x01\x00"), ("paper.pdf", b"%PDF-1.4\n1 0 obj\n"),
    ("packed", bytes(range(1, 256))), ("fake.txt", b"bin\x00ary"), ("song.mp3", b"text"), ("film.mkv", b"text"), ("a.zip", b"text"),
])
def test_other_files_are_not_text(web, rel, data):
    put(web, rel, data)
    assert check(web, rel) is False and view(web, rel).status_code == 302


def test_old_drawings_keep_their_characters(web):
    put(web, "old.nfo", b"\xda\xc4\xc4\xbf\xb0\xdb")
    assert "\u250c\u2500\u2500\u2510\u2591\u2588" in view(web, "old.nfo").get_data(as_text=True)


def test_the_check_stays_inside_the_data_folder(web):
    (web.outside / "secret.txt").write_text("secret")
    (web.root / "link.txt").symlink_to(web.outside / "secret.txt")
    (web.root / "Folder").mkdir()
    assert not any(check(web, rel) for rel in ("../outside/secret.txt", "link.txt", "Folder", "missing.txt", ""))


def test_text_rows_open_the_viewer(web):
    put(web, "Notes/a.md", "x")
    put(web, "Notes/film.mkv", b"x")
    put(web, "Notes/noext", b"x")
    html = web.client.get("/", query_string={"path": "Notes"}).get_data(as_text=True)
    assert 'href="/view?path=Notes/noext"' in html
    assert 'href="/view?path=Notes/a.md"' in html
    assert "/view?path=Notes/film.mkv" not in html


# ---- Renaming ---------------------------------------------------------------------------

def ask_rename(web, rel: str, name: str, run_worker: bool = True):
    """POST /rename, with the worker's rename loop answering it in the background."""
    done = threading.Event()

    def one_rename():
        while not done.is_set():
            job = worker.claim_rename()
            if job:
                worker.run_rename(job)
                return
            time.sleep(0.02)

    thread = threading.Thread(target=one_rename, daemon=True)
    if run_worker:
        thread.start()
    try:
        return web.client.post("/rename", data={"path": rel, "name": name}, headers=XHR)
    finally:
        done.set()
        if run_worker:
            thread.join(5)


def test_rename_is_done_by_the_worker_and_answered(web):
    put(web, "Movies/a.srt", b"subs")
    answer = ask_rename(web, "Movies/a.srt", "  Film (2020).en.srt  ")
    assert answer.status_code == 200 and answer.json["ok"], answer.json
    assert (web.root / "Movies/Film (2020).en.srt").read_bytes() == b"subs"


@pytest.mark.parametrize("name, message", [("", "Type a name"), ("a/b", "“/”"), ("..", "“..”"), ("x\ty", "control"),
                                           ("é" * 128, "too long"), ("b.txt", "already something called"),
                                           ("a.txt", "already its name")])
def test_bad_names_are_refused_before_the_worker_is_asked(web, name, message):
    put(web, "a.txt", b"a")
    put(web, "b.txt", b"b")
    answer = ask_rename(web, "a.txt", name, run_worker=False)
    assert answer.status_code == 400 and message in answer.json["error"]
    assert db.job(1) is None  # nothing queued
    assert (web.root / "a.txt").read_bytes() == b"a"


def test_a_taken_name_is_told_apart_so_the_page_can_offer_deleting_instead(web):
    """Rename like…: only a real file that stays is a reason to delete the one being renamed."""
    put(web, "English.srt", b"spare")
    put(web, "Film.en.srt", b"right")
    (web.root / "Folder.en.srt").mkdir()
    os.symlink("English.srt", web.root / "Link.en.srt")
    ask = lambda name: ask_rename(web, "English.srt", name, run_worker=False)
    answer = ask("Film.en.srt")
    assert answer.status_code == 400 and answer.json["taken"] is True
    assert ask("Folder.en.srt").json["taken"] is False
    assert ask("Link.en.srt").json["taken"] is False  # it leads to this very file
    assert "taken" not in ask("a/b").json
    db.mark("Film.en.srt", False, 5, int((web.root / "Film.en.srt").stat().st_mtime), 3600)
    answer = ask("Film.en.srt")  # deleting this one as well would leave neither
    assert "taken" not in answer.json and "in the trash" in answer.json["error"]
    assert (web.root / "English.srt").read_bytes() == b"spare" and (web.root / "Film.en.srt").read_bytes() == b"right"


def test_rename_refused_in_read_only_mode_and_for_the_trash(web):
    put(web, "a.txt", b"a")
    put(web, "Show/e1.mkv", b"e")
    db.write_settings({"read_only": "1"})
    assert ask_rename(web, "a.txt", "b.txt", run_worker=False).status_code == 409
    db.write_settings({"read_only": "0"})
    st = (web.root / "Show").stat()
    db.mark("Show", True, st.st_size, int(st.st_mtime), 3600)
    answer = ask_rename(web, "Show/e1.mkv", "e2.mkv", run_worker=False)
    assert answer.status_code == 400 and "trash" in answer.json["error"]


def test_rename_unanswered_by_the_worker_is_dropped(web, monkeypatch):
    monkeypatch.setattr(app, "RENAME_WAIT", 0.3)
    put(web, "a.txt", b"a")
    answer = ask_rename(web, "a.txt", "b.txt", run_worker=False)
    assert answer.status_code == 503
    assert worker.claim_rename() is None  # not done later behind the user's back
    assert (web.root / "a.txt").is_file()


def test_request_from_another_site_is_refused(web):
    put(web, "a.txt", b"a")
    answer = web.client.post("/rename", data={"path": "a.txt", "name": "b.txt"}, headers={"Origin": "http://evil.example"})
    assert answer.status_code == 403


# ---- Naming a subtitle like another file ------------------------------------------------

@pytest.mark.parametrize("sub, kept", [
    ("English.srt", ".en.srt"), ("2_English.srt", ".en.srt"), ("en.srt", ".en.srt"),
    ("Film.2020.eng.forced.srt", ".eng.forced.srt"), ("x.pt-BR.srt", ".pt-BR.srt"), ("x.fr.sdh.ass", ".fr.sdh.ass"),
    ("Film.2020.1080p.WEB-DL.srt", ".srt"), ("Show.S01E01.WEB.DL.srt", ".srt"), ("x.Français.srt", ".fr.srt"),
    ("subs.vtt", ".vtt"), ("subs.SRT", ".SRT"),
])
def test_what_a_subtitle_keeps_when_renamed(sub, kept):
    assert app.subtitle_suffix(sub) == kept


def folder_page(web, rel):
    return web.client.get("/", query_string={"path": rel}).get_data(as_text=True)


def test_every_subtitle_is_marked_and_nothing_else(web):
    for name in ("Film.mkv", "Part 2.mkv", "English.srt", "French.SRT", "poster.jpg", "notes.txt", "movie.nfo"):
        put(web, f"Film/{name}", b"x")
    (web.root / "Film/Folder.srt").mkdir()
    html = folder_page(web, "Film")
    assert html.count('data-subtitle="') == 2
    assert 'data-subtitle=".en.srt"' in html and 'data-subtitle=".fr.SRT"' in html


# ---- Which files count as subtitles -----------------------------------------------------

def save_options(web, **fields):
    return web.client.post("/options", data=fields, headers=XHR)


def test_your_own_subtitle_extensions(web):
    put(web, "Film/Film.sup", b"text")
    put(web, "Film/Film.srt", b"text")
    assert 'data-subtitle=".sup"' not in folder_page(web, "Film")
    assert save_options(web, subtitle_exts=" .SUP, *.ass  sup").status_code == 200
    assert settings.get("subtitle_exts") == "sup, ass"
    html = folder_page(web, "Film")
    assert 'data-subtitle=".sup"' in html and 'data-subtitle=".srt"' not in html
    assert view(web, "Film/Film.sup").status_code == 200
    assert view(web, "Film/Film.srt").status_code == 200  # no longer a subtitle, but still text
    default = settings.BY_KEY["subtitle_exts"].default
    assert save_options(web, subtitle_exts=default).status_code == 200
    assert 'data-subtitle=".srt"' in folder_page(web, "Film")


@pytest.mark.parametrize("raw", ["", " , ", "mkv", "srt, MP4", "s/rt", "a.b", "x" * 13, "é",
                                 ",".join(f"e{n}" for n in range(41))])
def test_extensions_that_are_refused(web, raw):
    answer = save_options(web, subtitle_exts=raw)
    assert answer.status_code == 400 and answer.get_json()["error"]
    assert settings.subtitle_exts() == set(app.media.SUBTITLE_EXTS)


def test_the_variable_decides_the_extensions(web, monkeypatch):
    monkeypatch.setenv("POTATO_SUBTITLE_EXTS", "sup")
    assert save_options(web, subtitle_exts="srt").get_json()["changed"] == 0
    assert settings.subtitle_exts() == {".sup"}


# ---- Sign-in cookie ---------------------------------------------------------------------

@pytest.fixture
def password(web, monkeypatch):
    """potato with a password, as the real one runs, instead of the dev copy's open door."""
    monkeypatch.setattr(app, "DEV", False)
    monkeypatch.setattr(app, "PASSWORD", "pw")
    monkeypatch.setattr(app, "SIGN_IN", app.hmac.new(app.app.secret_key.encode(), b"pw", "sha256").hexdigest())
    return web


def sign_in(web, **request):
    page = web.client.post("/login", data={"password": "pw"}, **request)
    assert page.status_code == 302, page.get_data(as_text=True)
    cookies = page.headers.getlist("Set-Cookie")
    assert len(cookies) == 1 and cookies[0].startswith("potato_dev_session=")
    return cookies[0]


@pytest.mark.parametrize("request_kw", [
    {},                                                        # http://your-server:8383
    {"headers": {"X-Forwarded-Proto": "http"}},                # a proxy's plain HTTP port
])
def test_cookie_over_plain_http_is_not_secure_and_sign_in_works(password, request_kw):
    cookie = sign_in(password, **request_kw)
    assert "Secure" not in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert password.client.get("/", **request_kw).status_code == 200


@pytest.mark.parametrize("request_kw", [
    {"base_url": "https://localhost"},                         # HTTPS straight to potato
    {"headers": {"X-Forwarded-Proto": "https"}},               # HTTPS through a proxy
    {"headers": {"X-Forwarded-Proto": "https, http"}},         # through two proxies
])
def test_cookie_over_https_is_secure_and_sign_in_works(password, request_kw):
    cookie = sign_in(password, **request_kw)
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert password.client.get("/", **request_kw).status_code == 200


def test_signing_out_over_https_clears_the_secure_cookie(password):
    https = {"headers": {"X-Forwarded-Proto": "https"}}
    sign_in(password, **https)
    page = password.client.post("/logout", **https)
    cookie = page.headers.get("Set-Cookie", "")
    assert page.status_code == 302 and "Expires=Thu, 01 Jan 1970" in cookie and "Secure" in cookie
    assert password.client.get("/", **https).status_code == 302  # back to the sign-in page


def test_text_boxes_wait_for_a_tap_by_default(password):
    """Keyboard only when you tap (on by default): no box takes the cursor by itself."""
    assert "autofocus" not in password.client.get("/login").get_data(as_text=True)
    sign_in(password)
    assert "const TAP_TO_TYPE = true;" in password.client.get("/").get_data(as_text=True)


def test_text_boxes_take_the_cursor_with_the_option_off(password, monkeypatch):
    monkeypatch.setenv("POTATO_TAP_TO_TYPE", "0")
    assert "autofocus" in password.client.get("/login").get_data(as_text=True)
    sign_in(password)
    assert "const TAP_TO_TYPE = false;" in password.client.get("/").get_data(as_text=True)
