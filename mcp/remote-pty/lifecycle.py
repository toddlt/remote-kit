"""Local recovery index. One atomic file and one cross-process lease per terminal."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import tempfile
from typing import Literal

from filelock import FileLock, Timeout

Policy = Literal["auto", "persistent", "ephemeral"]


def directory():
    path = Path.home() / ".remote-kit" / "sessions"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def should_close(policy, state, background):
    if state not in ("idle", "running"):
        return False
    return policy == "ephemeral" or (policy == "auto" and state == "idle" and not background)


def slot(profile, terminal):
    name = sha256(json.dumps([profile, terminal]).encode()).hexdigest()
    return directory() / (name + ".json")


class Record:
    def __init__(self, profile, terminal):
        self.path = slot(profile, terminal)
        self.lock = FileLock(self.path.with_suffix(".lock"), timeout=0, thread_local=False)
        self.lock.acquire()
        self.data = dict(profile=profile, terminal_id=terminal, record_id=secrets.token_hex(12))

    def load(self, record_id=None):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (data["profile"] != self.data["profile"] or data["terminal_id"] != self.data["terminal_id"]
                or (record_id is not None and data["record_id"] != record_id)):
            raise ValueError("Recovery record changed")
        self.data = data

    def save(self, **changes):
        data = dict(self.data, **changes, updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False, mode="w",
                                         encoding="utf-8") as out:
            json.dump(data, out)
        try:
            os.replace(out.name, self.path)
            self.data = data
        finally:
            Path(out.name).unlink(missing_ok=True)

    def forget(self):
        self.path.unlink(missing_ok=True)

    def release(self):
        self.lock.release()


def saved(profile):
    result = []
    for path in directory().glob("*.json"):
        lock = FileLock(path.with_suffix(".lock"), timeout=0)
        try:
            with lock:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["profile"] != profile or path != slot(profile, data["terminal_id"]):
                    continue
                entry = {k: data[k] for k in ("profile", "terminal_id", "container", "record_id",
                                               "policy", "last_state", "updated", "background")}
                result.append(entry)
        except (Timeout, FileNotFoundError, KeyError, ValueError):
            continue
    return sorted(result, key=lambda r: r["updated"], reverse=True)
