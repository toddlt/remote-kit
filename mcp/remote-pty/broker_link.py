"""Local ttyd broker discovery and authenticated, JSON-only local RPC."""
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

Handoff = Literal["auto", "manual"]

class BrokerError(Exception):
    """Messages must contain no terminal data or secrets."""


@dataclass(frozen=True)
class Target:
    command: tuple[str, ...]
    expected_host: str = ""
    expected_user: str = ""
    handoff: Handoff = "manual"


def target(name):
    pattern = r"(?:[A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9_][\w.-]*"
    if not re.fullmatch(pattern, name, re.ASCII):
        raise BrokerError("Use a local connection name or OpenSSH alias")
    try:
        with (Path.home() / ".remote-kit/config.toml").open("rb") as f:
            entry = tomllib.load(f).get("connections", {}).get(name)
    except FileNotFoundError:
        entry = None
    if entry is None:
        return Target(("ssh", name), handoff="auto")
    if isinstance(entry, dict):
        cmd = entry.get("command")
        if (entry.get("type") == "ttyd" and isinstance(cmd, list) and cmd
                and all(isinstance(x, str) and x and x.isprintable() for x in cmd)
                and not set(entry) - {"type", "command", "expected_host", "expected_user", "handoff"}
                and all(isinstance(v, str) and v.isprintable() for k, v in entry.items() if k != "command")):
            simple = len(cmd) == 2 and cmd[0] in ("ssh", "ssh.exe") and re.fullmatch(pattern, cmd[1])
            mode = entry.get("handoff", "auto" if simple else "manual")
            if mode == "manual" or (mode == "auto" and simple):
                return Target(tuple(cmd), entry.get("expected_host", ""), entry.get("expected_user", ""), mode)
    raise BrokerError("Invalid ttyd definition in ~/.remote-kit/config.toml")


def folder():
    root = Path.home() / ".remote-kit" / "ttyd"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def path_for(sid):
    if not re.fullmatch("ttyd-[0-9a-f]{32}", sid):
        raise BrokerError("Invalid ttyd session ID")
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
        raise BrokerError("ttyd host unavailable or closed. Check ttyd_list.") from None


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
        raise BrokerError("Local ttyd requires Windows Terminal and ttyd for Windows")
    from ttyd_transport import executable
    try:
        executable()
    except FileNotFoundError:
        raise BrokerError("ttyd.exe not found on PATH. Restart Codex from a terminal where ttyd is available.") from None
    child = subprocess.Popen([sys.executable, "-E", "-s", "-u",
        str(Path(__file__).with_name("broker.py").resolve()), sid, name, policy, handoff],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    for _ in range(80):
        if path_for(sid).exists():
            return
        if child.poll() is not None:
            break
        time.sleep(0.1)
    if child.poll() is None:
        path_for(sid).with_suffix(".cancel").touch()
    raise BrokerError("ttyd pane did not start. Check Windows Terminal and dependencies.")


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
            if not path_for(self.sid).exists():
                try:
                    Path(self.lease.lock_file).unlink(missing_ok=True)
                except OSError:
                    pass

    def call(self, op, profile=None, **kwargs):
        with self.lock:
            if not self.lease.is_locked:
                raise BrokerError("ttyd session is detached")
            state = read_state(self.sid)
            if sys.platform == "win32" and not alive(state["pid"]):
                raise BrokerError("ttyd host exited. Check the remote state before reconnecting.")
            if profile is not None and state["profile"] != profile:
                raise BrokerError("ttyd profile mismatch")
            if state["status"] != "ready":
                if op == "close":
                    path_for(self.sid).with_suffix(".cancel").touch()
                    return dict(public(state), status="cancelling")
                if op == "status":
                    return public(state)
                raise BrokerError("ttyd not handed over. Only status and cancellation are available.")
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
                raise BrokerError("ttyd host lost. Check state before retrying a command.") from None
            if "error" in result:
                raise BrokerError(result["error"])
            return dict(result, session_id=self.sid, profile=state["profile"])


class Brokers:
    def __init__(self):
        self.links = {}
        self.guard = threading.Lock()

    def open(self, name=None, policy="auto", sid=None, handoff=None):
        if not sid:
            dest = target(name)
            if handoff == "auto" and dest.handoff != "auto":
                raise BrokerError("This command requires manual handoff")
            handoff = handoff or dest.handoff
            sid = "ttyd-" + secrets.token_hex(16)
        elif read_state(sid)["status"] != "ready":
            raise BrokerError("Only authenticated hosts can be resumed")
        link = Link(sid)
        try:
            if name:
                launch(sid, name, policy, handoff)
            result = link.call("status")
            with self.guard:
                self.links[sid] = link
            return result
        except Exception:
            if name and path_for(sid).exists():
                path_for(sid).with_suffix(".cancel").touch()
            link.release()
            raise

    def call(self, sid, op, profile=None, **args):
        with self.guard:
            link = self.links.get(sid)
        if not link:
            raise BrokerError("Unknown ttyd session. Check ttyd_list and ttyd_resume.")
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
        for path in folder().glob("ttyd-*.json"):
            try:
                state = read_state(path.stem)
                if not alive(state["pid"]):
                    continue
                with self.guard:
                    owned = path.stem in self.links
                items.append(dict(public(state), attached_here=owned))
            except (BrokerError, ValueError, KeyError, OSError):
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
