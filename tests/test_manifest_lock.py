"""Tests for the one-writer lock on the manifest."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from spotify_dl import sync
from spotify_dl.manifest_lock import (
    EXIT_TRY_LATER,
    LOCK_FILENAME,
    ManifestBusy,
    manifest_lock,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Takes the lock in another process, says so, and holds it for a while.
HOLDER = """
import sys, time
from pathlib import Path
from spotify_dl.manifest_lock import manifest_lock

with manifest_lock(Path(sys.argv[1]), purpose="a test holder"):
    Path(sys.argv[1], "held").write_text("yes")
    time.sleep(float(sys.argv[2]))
"""


def _hold_elsewhere(directory, seconds):
    """Start a process that holds the lock, and wait until it has it."""
    process = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(directory), str(seconds)],
        cwd=PROJECT_ROOT,
    )
    deadline = time.monotonic() + 30
    while not (directory / "held").exists():
        assert process.poll() is None, "the holder exited before taking the lock"
        assert time.monotonic() < deadline, "the holder never took the lock"
        time.sleep(0.02)
    return process


def _config(tmp_path, output_dir):
    config_path = tmp_path / "sync_config.json"
    config_path.write_text(json.dumps({"output_dir": str(output_dir)}))
    return str(config_path)


def test_second_writer_is_turned_away_and_told_who_holds_it(tmp_path):
    with manifest_lock(tmp_path, purpose="the first writer"):
        with pytest.raises(ManifestBusy) as refused:
            with manifest_lock(tmp_path, purpose="the second writer"):
                pytest.fail("two writers held the manifest lock at once")

    assert "the first writer" in str(refused.value)
    assert f"pid {os.getpid()}" in str(refused.value)


def test_lock_is_free_again_after_the_block_and_leaves_no_note(tmp_path):
    with manifest_lock(tmp_path, purpose="first"):
        assert json.loads((tmp_path / LOCK_FILENAME).read_text())["purpose"] == "first"

    assert (tmp_path / LOCK_FILENAME).read_text() == ""
    with manifest_lock(tmp_path, purpose="second"):
        pass


def test_a_killed_holder_leaves_nothing_to_clear(tmp_path):
    holder = _hold_elsewhere(tmp_path, 30)
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait()

    with manifest_lock(tmp_path, purpose="the next writer"):
        pass


def test_waiting_gets_the_lock_once_the_holder_is_done(tmp_path):
    holder = _hold_elsewhere(tmp_path, 0.4)
    try:
        with manifest_lock(
            tmp_path, purpose="a patient writer", wait_seconds=20, poll_seconds=0.05
        ):
            assert holder.wait(timeout=5) == 0
    finally:
        holder.kill()
        holder.wait()


def test_sync_entry_point_runs_as_the_one_writer(tmp_path):
    output_dir = tmp_path / "out"
    seen = []

    @sync.one_writer("spotify-dl sync", create_output_dir=True)
    def fake_sync(config_path, dry_run=False):
        with pytest.raises(ManifestBusy):
            with manifest_lock(output_dir, purpose="spotify-macro"):
                pytest.fail("the manifest was not locked during the sync")
        seen.append(dry_run)
        return "synced"

    assert fake_sync(_config(tmp_path, output_dir), dry_run=True) == "synced"
    assert seen == [True]
    # Free again afterwards, and also when the sync raises.
    with manifest_lock(output_dir, purpose="spotify-macro"):
        pass

    @sync.one_writer("spotify-dl sync")
    def failing_sync(config_path):
        raise ValueError("the sync failed")

    with pytest.raises(ValueError):
        failing_sync(_config(tmp_path, output_dir))
    with manifest_lock(output_dir, purpose="spotify-macro"):
        pass


def test_sync_gives_way_to_another_writer_without_starting(tmp_path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()

    @sync.one_writer("spotify-dl sync")
    def fake_sync(config_path):
        pytest.fail("the sync started while another process held the manifest")

    holder = _hold_elsewhere(output_dir, 30)
    try:
        with pytest.raises(SystemExit) as stopped:
            fake_sync(_config(tmp_path, output_dir))
    finally:
        holder.kill()
        holder.wait()

    assert stopped.value.code == EXIT_TRY_LATER


def test_the_real_entry_points_take_the_lock(tmp_path, monkeypatch):
    """run_sync and run_repair are wrapped, not just a stand-in."""
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    reached = []
    monkeypatch.setattr(
        sync, "load_config", lambda path: reached.append(path) or sys.exit(3)
    )

    with manifest_lock(output_dir, purpose="spotify-macro audio acquisition"):
        for entry_point in (sync.run_sync, sync.run_repair):
            with pytest.raises(SystemExit) as stopped:
                entry_point(_config(tmp_path, output_dir))
            assert stopped.value.code == EXIT_TRY_LATER

    assert reached == []
    # Unlocked, they get as far as loading the config.
    with pytest.raises(SystemExit) as stopped:
        sync.run_sync(_config(tmp_path, output_dir))
    assert stopped.value.code == 3
    assert len(reached) == 1


def test_a_config_without_an_output_directory_is_left_to_the_function(tmp_path):
    config_path = tmp_path / "sync_config.json"
    config_path.write_text("{}")

    @sync.one_writer("spotify-dl sync")
    def fake_sync(path):
        return "reported by the function"

    assert fake_sync(str(config_path)) == "reported by the function"
    assert fake_sync(str(tmp_path / "missing.json")) == "reported by the function"
