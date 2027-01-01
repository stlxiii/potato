"""The option that deletes without asking first (the page does the asking)."""
import os

import pytest

os.environ["POTATO_DEV"] = "1"  # read when app is imported: no password, as on potato-dev

import app  # noqa: E402


@pytest.mark.parametrize("option, delay, asks", [(None, "8", "true"), ("0", "8", "true"), ("1", "8", "false"), ("1", "0", "false")])
def test_the_page_knows_whether_to_ask(potato, monkeypatch, option, delay, asks):
    monkeypatch.setattr(app, "ROOT", potato.root)
    monkeypatch.setenv("POTATO_DELETE_DELAY_HOURS", delay)
    if option:
        monkeypatch.setenv("POTATO_DELETE_UNASKED", option)
    assert f"ASK_DELETE = {asks};" in app.app.test_client().get("/").get_data(as_text=True)
