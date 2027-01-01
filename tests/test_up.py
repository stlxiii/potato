"""The button that goes up to the parent folder."""
import os
import re

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402


@pytest.fixture
def up(potato, monkeypatch):
    """Where the button on a folder's page goes, and what it says; None without one."""
    monkeypatch.setattr(app, "ROOT", potato.root)
    (potato.root / "Movies/A & B/Extras").mkdir(parents=True)
    client = app.app.test_client()

    def look(path: str) -> tuple[str, str] | None:
        html = client.get("/", query_string={"path": path}).get_data(as_text=True)
        found = re.search(r'id="up-btn" href="([^"]*)" title="([^"]*)"', html)
        return found and (found[1], found[2])
    return look


def test_up_goes_to_the_parent(up, monkeypatch):
    monkeypatch.setattr(app, "only_folder", lambda: None)
    assert up("Movies/A & B/Extras") == ("/?path=Movies/A+%26+B", "Up to A &amp; B")
    assert up("Movies/A & B") == ("/?path=Movies", "Up to Movies")
    assert up("Movies") == ("/", "Up to Home")
    assert up("") is None


def test_no_up_past_the_only_folder(up, monkeypatch):
    monkeypatch.setattr(app, "only_folder", lambda: "Movies")
    assert up("Movies") is None
    assert up("Movies/A & B") == ("/?path=Movies", "Up to Movies")
