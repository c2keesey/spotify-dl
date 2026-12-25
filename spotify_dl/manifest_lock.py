"""One writer at a time for the manifest and the audio cache beside it.

The manifest is read whole, changed in memory and written back whole, so two
processes doing that at once each overwrite what the other recorded. A sync
holds an exclusive advisory lock on ``.spotify_dl_manifest.lock`` in the
output directory for as long as it works from its loaded copy. spotify-macro's
audio acquisition and embedding extraction take the same lock on the same
file; the two projects share nothing but the file name and ``flock``.

The lock belongs to the open file, so the kernel drops it when the holder
exits, however it exits: there is never a stale lock to clear. The text in
the file only says who holds it, for the message another process prints when
it is turned away.
"""

import contextlib
import fcntl
import json
import os
import socket
import time
from datetime import datetime
from pathlib import Path

LOCK_FILENAME = ".spotify_dl_manifest.lock"

# sysexits.h EX_TEMPFAIL: nothing is wrong, the work could not be done now.
EXIT_TRY_LATER = 75


class ManifestBusy(RuntimeError):
    """Another process holds the manifest lock; nothing was read or changed."""

    def __init__(self, lock_path, holder):
        self.lock_path = lock_path
        self.holder = holder or {}
        super().__init__(
            f"{lock_path.parent} is in use by {describe_holder(self.holder)}; "
            "nothing was changed. Run this again when it has finished."
        )


def describe_holder(holder):
    """Return a short description of a lock holder for a log line."""
    if not holder:
        return "another process"
    parts = [str(holder.get("purpose") or "another process")]
    if holder.get("pid"):
        parts.append(f"pid {holder['pid']}")
    if holder.get("since"):
        parts.append(f"since {holder['since']}")
    return ", ".join(parts)


def _read_holder(handle):
    """Return what the current holder wrote, or {} when it wrote nothing."""
    try:
        handle.seek(0)
        payload = json.loads(handle.read() or "{}")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


@contextlib.contextmanager
def manifest_lock(output_dir, *, purpose, wait_seconds=0.0, poll_seconds=1.0):
    """Hold the manifest lock for ``output_dir`` for the length of the block.

    Raises ``ManifestBusy`` when another process still holds it after
    ``wait_seconds``. The lock is not reentrant: take it once, at the top of a
    process, never inside a block that already holds it.
    """
    lock_path = Path(output_dir) / LOCK_FILENAME
    # "a+" creates the file without emptying it, so a holder's note survives
    # being opened by a process that is about to be turned away.
    with open(lock_path, "a+", encoding="utf-8") as handle:
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ManifestBusy(lock_path, _read_holder(handle)) from None
                time.sleep(min(poll_seconds, remaining))

        handle.seek(0)
        handle.truncate()
        json.dump(
            {
                "purpose": purpose,
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "since": datetime.now().astimezone().isoformat(timespec="seconds"),
            },
            handle,
        )
        handle.flush()
        try:
            yield lock_path
        finally:
            # A later holder that writes no note must not inherit this one.
            with contextlib.suppress(OSError):
                handle.seek(0)
                handle.truncate()
                handle.flush()
