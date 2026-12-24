"""The dashboard's session-signing key, created once and shared by every worker.

Gunicorn starts several workers that each import the dashboard. When no
``DASHBOARD_SECRET_KEY`` is set they all need the same persisted key file. The
old code let each worker generate its own key and overwrite the file, so a
session signed by one worker failed the CSRF/session check in another, which
looked like an endless sign-in loop.

``ensure_key_file`` fixes that in two ways:

* creation happens under an exclusive ``flock`` and the new key is written to a
  private temp file and renamed into place, so only one writer wins, every other
  process reads that same value, and no reader ever sees a half-written file;
* ``cli init`` calls it before Gunicorn starts, so workers normally only read.

It never logs or prints the key.
"""
from __future__ import annotations

import fcntl
import os
import secrets
from pathlib import Path

MIN_KEY_LENGTH = 32


def read_key_file(path: Path | str) -> str:
    """Return the stored key, or '' when the file is missing or unreadable."""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_key_file(path: Path | str) -> str:
    """Return the persisted key, creating it atomically if it does not exist yet.

    Raises ``OSError`` when the key cannot be persisted, so callers decide the
    policy (production fails closed; development may fall back, loudly).
    """
    path = Path(path)
    existing = read_key_file(path)
    if existing:
        return existing

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # Another worker may have created it while this one waited for the lock.
        existing = read_key_file(path)
        if existing:
            return existing

        generated = secrets.token_hex(32)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        descriptor = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(generated)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
        return generated


def is_usable(value: str) -> bool:
    return len(str(value or "").strip()) >= MIN_KEY_LENGTH
