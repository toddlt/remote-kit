"""Windows SSH host discovery and authenticated, JSON-only local RPC."""
from dataclasses import dataclass
import json
from multiprocessing.connection import Client
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import tomllib
from typing import Literal

from filelock import FileLock

Handoff = Literal["auto", "manual", "exec"]

class SSHError(Exception):
    """Messages must contain no terminal data or secrets."""


@dataclass(frozen=True)
class Target:
    host: str
    expected_host: str = ""
    expected_user: str = ""
    handoff: Handoff = "auto"


def target(name):
    pattern = r"(?:[A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9_][\w.-]*"
    if not re.fullmatch(pattern, name, re.ASCII):
        raise SSHError("Use a simple OpenSSH alias or user@host. Put options in SSH config.")
    path = Path.home() / ".remote-kit" / "config.toml"
    try:
        with path.open("rb") as f:
            entry = tomllib.load(f).get("connections", {}).get(name)
    except FileNotFoundError:
        entry = None
    if entry is None:
        return Target(name)
    if (not isinstance(entry, dict) or entry.get("type") != "ssh"
            or entry.get("auth", "interactive") != "interactive"
            or entry.get("handoff", "auto") not in ("auto", "manual", "exec")
            or set(entry) - {"type", "auth", "host", "expected_host", "expected_user", "handoff"}
            or not all(isinstance(v, str) and v.isprintable() for v in entry.values())
            or not re.fullmatch(pattern, entry.get("host", ""), re.ASCII)):
        raise SSHError("Invalid SSH connection definition in ~/.remote-kit/config.toml")
    return Target(entry["host"], entry.get("expected_host", ""), entry.get("expected_user", ""),
                  entry.get("handoff", "auto"))


def folder():
    root = Path.home() / ".remote-kit" / "ssh"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def path_for(sid):
    if not re.fullmatch("ssh-[0-9a-f]{32}", sid):
        raise SSHError("Invalid SSH session ID")
    return folder() / (sid + ".json")


def pipe(sid):
    path_for(sid)
    return "\\\\.\\pipe\\remote-kit-" + sid


def publish(sid, **state):
    path = path_for(sid)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(session_id=sid, pid=os.getpid(), **state)), encoding="utf-8")
    os.replace(tmp, path)


def read_state(sid):
    try:
        return json.loads(path_for(sid).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SSHError("SSH host unavailable or closed. Check ssh_list.") from None


def alive(pid):
    if sys.platform != "win32":
        return False
    import win32api
    import win32event
    try:
        handle = win32api.OpenProcess(0x100000, False, pid)
        try:
            return win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT
        finally:
            handle.Close()
    except win32api.error:
        return False


def public(state):
    return {k: state[k] for k in ("session_id", "profile", "target", "status", "policy", "reason")
            if k in state}


def send(conn, obj):
    conn.send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def receive(conn):
    return json.loads(conn.recv_bytes(2_000_000))


def launch(sid, name, policy, handoff):
    if sys.platform != "win32":
        raise SSHError("SSH requires local Windows Terminal and Windows OpenSSH")
    wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
    args = [str(wt), "-w", "0", "split-pane", "-V", "--size", "0.42", "--title",
            "Remote Kit | SSH", "--suppressApplicationTitle",
            sys.executable, "-E", "-s", "-u", str(Path(__file__).with_name("ssh_pane.py").resolve()),
            sid, name, policy, handoff]
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(80):
        if path_for(sid).exists():
            return
        time.sleep(0.1)
    path_for(sid).with_suffix(".cancel").touch()
    raise SSHError("SSH pane did not start. Check Windows Terminal and dependencies.")


class Link:
    """Hold one local lease per host, including while the user is authenticating."""
    def __init__(self, sid):
        self.sid = sid
        self.lock = threading.RLock()
        self.lease = FileLock(path_for(sid).with_suffix(".lock"), timeout=0, thread_local=False)
        self.lease.acquire()
        self.conn = None

    def release(self):
        with self.lock:
            if self.conn:
                self.conn.close()
                self.conn = None
            self.lease.release()

    def call(self, op, profile=None, **kwargs):
        with self.lock:
            if not self.lease.is_locked:
                raise SSHError("SSH session is detached")
            state = read_state(self.sid)
            if sys.platform == "win32" and not alive(state["pid"]):
                raise SSHError("SSH host exited. Check the remote state before reconnecting.")
            if profile is not None and state["profile"] != profile:
                raise SSHError("SSH profile mismatch")
            if state["status"] != "ready":
                if op == "close":
                    path_for(self.sid).with_suffix(".cancel").touch()
                    return dict(public(state), status="cancelling")
                if op == "status":
                    return public(state)
                raise SSHError("SSH not handed over. Only status and cancellation are available.")
            if self.conn is None:
                import win32crypt
                key = win32crypt.CryptUnprotectData(bytes.fromhex(state["auth"]), None, None, None, 1)[1]
                self.conn = Client(pipe(self.sid), family="AF_PIPE", authkey=key)
            try:
                send(self.conn, dict(op=op, **kwargs))
                if not self.conn.poll(36):
                    raise TimeoutError
                result = receive(self.conn)
            except (OSError, EOFError, ValueError):
                self.conn.close()
                self.conn = None
                raise SSHError("SSH host lost. Check state before retrying a command.") from None
            if "error" in result:
                raise SSHError(result["error"])
            return dict(result, session_id=self.sid, profile=state["profile"])


class SSHClients:
    def __init__(self):
        self.links = {}
        self.guard = threading.Lock()

    def open(self, name=None, policy="auto", sid=None, handoff=None):
        if not sid:
            dest = target(name)
            handoff = handoff or dest.handoff
            sid = "ssh-" + secrets.token_hex(16)
        elif read_state(sid)["status"] != "ready":
            raise SSHError("Only authenticated hosts can be resumed")
        link = Link(sid)
        try:
            if name:
                launch(sid, name, policy, handoff)
            result = link.call("status")
            with self.guard:
                self.links[sid] = link
            return result
        except Exception:
            link.release()
            raise

    def call(self, sid, op, profile=None, **args):
        with self.guard:
            link = self.links.get(sid)
        if not link:
            raise SSHError("Unknown SSH session. Check ssh_list and ssh_resume.")
        result = link.call(op, profile, **args)
        if op in ("close", "disconnect"):
            with self.guard:
                self.links.pop(sid, None)
            link.release()
        return result

    def listing(self):
        if sys.platform != "win32":
            return []
        items = []
        for path in folder().glob("ssh-*.json"):
            try:
                state = read_state(path.stem)
                if not alive(state["pid"]):
                    continue
                with self.guard:
                    owned = path.stem in self.links
                items.append(dict(public(state), attached_here=owned))
            except (SSHError, ValueError, KeyError, OSError):
                continue
        return items

    def shutdown(self):
        for link in list(self.links.values()):
            try:
                if not link.conn:
                    if read_state(link.sid)["status"] == "ready":
                        link.call("shutdown")
                    else:
                        link.call("close")
            except Exception:
                pass
            finally:
                # EOF makes the host apply its own policy.
                link.release()
        self.links.clear()
