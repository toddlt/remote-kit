"""Jupyter-specific transport and VTraining bootstrap."""
import json
import os
import re
import secrets
import time
from contextlib import contextmanager

import xterm


def profile_info():
    config = xterm.load_config()
    default = config["active"]
    if os.getenv("JUPYTER_URL") or os.getenv("JUPYTER_TOKEN"):
        default = "<environment>"
    return dict(profiles=sorted(config["profiles"]), default=default)


def checked(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,252}", name):
        raise ValueError("Invalid job, terminal or worker name")
    return name


class JupyterPTY:
    def __init__(self, server, name):
        self.server = server
        self.name = name
        self.ws = server.connect(name)
        self.ws.send(json.dumps(["set_size", 40, 180, 0, 0]))

    def send(self, data):
        self.ws.send(json.dumps(["stdin", data]))

    def read(self):
        while True:
            frame = self.ws.recv()
            if not frame:
                raise EOFError
            kind, *args = json.loads(frame)
            if kind == "disconnect":
                raise EOFError
            if kind == "stdout":
                return args[0]

    def ping(self):
        self.ws.ping()

    def detach(self):
        self.ws.abort()
        self.ws.close(timeout=1)

    def terminate(self):
        try:
            self.server.api("DELETE", self.name)
        except xterm.HTTPError as e:
            if e.code != 404:
                raise

    def enter(self, worker):
        # Match the worker prompt only after the outer shell has been replaced.
        key = secrets.token_hex(12)
        self.send(f"printf 'ENTER_%s\\n' {key}; exec vtraining exec {checked(worker)} || exit\r")
        end = time.monotonic() + 20
        data = ""
        while time.monotonic() < end:
            data = (data + self.read())[-16384:]
            _, found, tail = data.partition("ENTER_" + key)
            if found and re.search(r"[#$] *$", re.sub(r"\033\[[0-9;?]*[a-zA-Z]", "", tail)):
                return
        raise TimeoutError("No worker prompt")


@contextmanager
def open_pty(profile, worker=None, terminal_id=None):
    selected = None if profile == "<environment>" else profile
    server = xterm.Server(*xterm.credentials(None, selected))
    name = checked(terminal_id) if terminal_id else server.api("POST")["name"]
    pty = None
    try:
        pty = JupyterPTY(server, name)
        pty.profile = profile
        if worker and not terminal_id:
            pty.enter(worker)
        pty.ws.settimeout(35)
        yield pty
    except Exception:
        if pty:
            pty.detach()
        if not terminal_id:
            try:
                server.api("DELETE", name)
            except Exception as e:
                if getattr(e, "code", None) != 404:
                    raise RuntimeError(f"Check cleanup of terminal {name}") from None
        raise
