"""The switch in the potato queue: off pauses the video being shrunk where it is, and nothing new starts."""
import os
import threading
import time

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402
import db  # noqa: E402
import media  # noqa: E402
import settings  # noqa: E402
import worker  # noqa: E402
from conftest import digest  # noqa: E402

XHR = {"X-Requested-With": "XMLHttpRequest"}


def switch(on: bool) -> None:
    db.write_settings({"shrink_on": "1" if on else "0"})


def wait_for(check, seconds: float = 20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := check():
            return found
        time.sleep(0.05)
    raise AssertionError("it never happened")


@pytest.fixture
def slow(potato, clips, monkeypatch):
    """A video being shrunk slowly in its own thread, and the ffmpeg process doing it."""
    monkeypatch.setattr(worker, "PAUSE_POLL", 0.1)
    command, popen, started = media.command, worker.subprocess.Popen, []
    # Read the video at half its speed, so there's time to switch it off.
    monkeypatch.setattr(media, "command", lambda *a: [x for part in command(*a) for x in
                                                      (["-readrate", "0.5", part] if part == "-i" else [part])])

    def start(*args, **kwargs):
        proc = popen(*args, **kwargs)
        if "preexec_fn" in kwargs:   # only encode() has one; ffprobe doesn't
            started.append(proc)
        return proc

    monkeypatch.setattr(worker.subprocess, "Popen", start)
    potato.src = potato.add(clips.big, "Clip.mkv")
    potato.before = digest(potato.src)
    potato.id = potato.queue("Clip.mkv")
    thread = threading.Thread(target=worker.run_shrink, args=(worker.claim_shrink(),), daemon=True)
    thread.start()
    potato.thread = thread
    potato.proc = wait_for(lambda: started and started[0])
    yield potato
    switch(True)
    if potato.proc.poll() is None:
        potato.proc.kill()
    thread.join(10)


def frozen(proc) -> bool:
    with open(f"/proc/{proc.pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0] == "T"


def test_off_pauses_and_on_carries_on(slow):
    switch(False)
    row = wait_for(lambda: (r := slow.row(slow.id))["stage"] == "paused" and r)
    assert row["status"] == "running" and 0 < row["progress"] < 1
    assert frozen(slow.proc)
    time.sleep(0.5)
    assert frozen(slow.proc) and slow.row(slow.id)["progress"] == row["progress"]
    switch(True)
    slow.thread.join(30)
    assert slow.row(slow.id)["status"] == "done", slow.row(slow.id)["note"]
    assert slow.proc.returncode == 0   # the same ffmpeg finished it
    assert digest(slow.root / "Clip.mkv.old") == slow.before


def test_cancel_while_paused(slow):
    switch(False)
    wait_for(lambda: slow.row(slow.id)["stage"] == "paused")
    assert db.cancel_shrinks(slow.id) == 1
    slow.thread.join(8)   # less than the 10 s after which encode() would kill it
    assert not slow.thread.is_alive() and slow.proc.poll() is not None
    assert slow.row(slow.id)["status"] == "cancelled"
    assert digest(slow.src) == slow.before and slow.leftovers() == []


def test_nothing_starts_while_off(potato, clips, monkeypatch):
    class Stop(BaseException):
        pass

    claimed, naps = [], []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:
            switch(True)
        if len(naps) > 3:
            raise Stop

    monkeypatch.setattr(worker.hardware, "detect_and_save", lambda: {})
    monkeypatch.setattr(worker.time, "sleep", nap)
    monkeypatch.setattr(worker, "claim_shrink", lambda: claimed.append(len(naps)))
    switch(False)
    with pytest.raises(Stop):
        worker.shrink_loop()
    assert claimed == [3]   # only once it was back on


def test_the_page_can_switch_it(potato, monkeypatch):
    monkeypatch.setattr(app, "ROOT", potato.root)
    client = app.app.test_client()
    jobs = lambda: client.get("/potato/jobs", headers=XHR).get_json()
    assert jobs()["on"] is True
    assert client.post("/options", data={"shrink_on": "0"}, headers=XHR).get_json()["changed"] == 1
    assert jobs()["on"] is False and not settings.get("shrink_on")
    html = client.get("/").get_data(as_text=True)
    assert 'id="pq-on">' in html
    client.post("/options", data={"shrink_on": "1"}, headers=XHR)
    assert 'id="pq-on" checked>' in client.get("/").get_data(as_text=True)
    monkeypatch.setenv("POTATO_SHRINK_ON", "0")
    assert 'id="pq-on" disabled>' in client.get("/").get_data(as_text=True)
