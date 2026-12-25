"""Bounded, one-way local event stream. Never read from the remote PTY here."""
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time


def launch_windows(port, ticket):
    if os.name != "nt":
        raise RuntimeError("Automatic split currently requires Windows Terminal")
    wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
    if not wt.is_file():
        raise RuntimeError("Windows Terminal app execution alias unavailable")
    args = [str(wt), "-w", "0", "split-pane", "-V", "--size", "0.42",
            "--title", "Remote PTY | Read only", "--suppressApplicationTitle",
            sys.executable, "-I", "-u", str(Path(__file__).with_name("viewer.py").resolve()),
            str(port), ticket, ";", "move-focus", "left"]
    # WT launches the visible pane. Do not let the launcher inherit MCP stdio.
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


class Observer:
    def __init__(self):
        self.events = queue.Queue(maxsize=256)
        self.ready = threading.Event()
        self.done = threading.Event()
        self.stopping = threading.Event()
        self.immediate = False
        self.skipped = 0
        self.last_event = time.monotonic()

    @property
    def active(self):
        return self.ready.is_set() and not self.stopping.is_set() and not self.done.is_set()

    def start(self, metadata, launch=launch_windows):
        ticket = secrets.token_hex(32)
        listener = socket.socket()
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            listener.settimeout(0.25)
            launch(listener.getsockname()[1], ticket)
        except Exception:
            listener.close()
            raise
        threading.Thread(target=self._serve, args=(listener, ticket, metadata), daemon=True).start()
        if not self.ready.wait(8) or not self.active:
            self.stop()
            raise RuntimeError("Observer did not connect to the local stream")

    def publish(self, kind, text):
        if not self.active:
            return
        self.last_event = time.monotonic()
        for i in range(0, len(text), 8192):
            try:
                self.events.put_nowait((kind, text[i:i+8192], self.skipped, time.time()))
                self.skipped = 0
            except queue.Full:
                self.skipped += len(text) - i
                break

    def stop(self, *, immediate=False):
        self.immediate = immediate
        self.stopping.set()

    @staticmethod
    def _send(conn, data):
        conn.sendall((json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8"))

    def _serve(self, listener, ticket, metadata):
        deadline = time.monotonic() + 8
        try:
            with listener:
                while not self.stopping.is_set() and time.monotonic() < deadline:
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        conn.settimeout(1)
                        try:
                            token = bytearray()
                            while len(token) < 64:
                                chunk = conn.recv(64 - len(token))
                                if not chunk:
                                    break
                                token.extend(chunk)
                        except OSError:
                            continue
                        if not secrets.compare_digest(token, ticket.encode("ascii")):
                            continue
                        listener.close()
                        self._send(conn, metadata)
                        self.ready.set()
                        while True:
                            if self.immediate:
                                return
                            try:
                                event = self.events.get(timeout=0.4)
                            except queue.Empty:
                                if self.stopping.is_set():
                                    if not self.immediate:
                                        self._send(conn, ["end", "", self.skipped, time.time()])
                                    return
                                event = None
                            self._send(conn, event)
        except OSError:
            pass
        finally:
            self.done.set()
