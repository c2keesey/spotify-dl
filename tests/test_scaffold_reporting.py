"""Error reporting must be something the person running the tool turned on."""

import importlib

import sentry_sdk

from spotify_dl import scaffold


def test_errors_are_reported_only_to_a_configured_destination(monkeypatch):
    destinations = []
    monkeypatch.setattr(
        sentry_sdk, "init", lambda *args, **kwargs: destinations.append(args)
    )

    monkeypatch.delenv("SPOTIFY_DL_SENTRY_DSN", raising=False)
    importlib.reload(scaffold)
    assert destinations == []

    monkeypatch.setenv("SPOTIFY_DL_SENTRY_DSN", "https://key@example.invalid/1")
    importlib.reload(scaffold)
    assert destinations == [("https://key@example.invalid/1",)]
