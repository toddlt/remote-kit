"""Bash protocol shared by any duplex text PTY transport."""
import base64
import re
import secrets
import shlex
import threading
import time
from typing import Protocol


class PTY(Protocol):
    name: str
    def send(self, data: str) -> None: ...
    def read(self) -> str: ...
    def ping(self) -> None: ...
    def detach(self) -> None: ...
    def terminate(self) -> None: ...


class Session:
    def __init__(self, pty: PTY, target: str, replay_key=None):
        self.pty, self.target = pty, target
        self.printable = getattr(pty, "printable_frames", False) is True
        self.lock = threading.Lock()
        self.cv = threading.Condition()
        self.stop = threading.Event()
        self.state = "idle"
        self.buffer = ""
        self.dropped = 0
        self.code = None
        self.pending = ""
        self.begin = None
        self.end = None
        self.observer = None
        self.observer_lock = threading.Lock()
        self.started = 0
        self.background = False
        self.checkpoint = None
        self.replaying = bool(replay_key)
        if replay_key:
            self._expect(replay_key)
        threading.Thread(target=self._receive, daemon=True).start()
        threading.Thread(target=self._heartbeat, daemon=True).start()

    def _lost(self):
        self.stop.set()
        with self.cv:
            self.state = "disconnected"
            if self.observer:
                self.observer.stop()
            self.cv.notify_all()

    @property
    def observed(self):
        return self.observer is not None and self.observer.active

    def emit(self, kind, text):
        if self.observer:
            self.observer.publish(kind, text)

    def _heartbeat(self):
        while not self.stop.wait(10):
            try:
                self.pty.ping()
            except Exception:
                self._lost()
                return

    def _receive(self):
        try:
            while not self.stop.is_set():
                data = self.pty.read()
                with self.cv:
                    if self.state == "running":
                        self._feed(data)
                        self.cv.notify_all()
        except Exception:
            # Never propagate credential-bearing WebSocket exceptions.
            pass
        finally:
            self._lost()

    def _append(self, data):
        self.emit("output", data)
        self.buffer += data
        self.dropped += max(0, len(self.buffer) - 262144)
        self.buffer = self.buffer[-262144:]

    def _expect(self, key):
        self.key = key
        prefix, suffix = ("@RK_", "@") if self.printable else ("\x1e", "\x1f")
        self.begin = prefix + "B" + key + suffix
        self.end = re.compile(prefix + "E" + re.escape(key) + r":(\d{1,3})(:jobs)?" + suffix)
        self.pending = ""
        self.state, self.code = "running", None
        self.started = time.monotonic()

    def replay_verified(self, timeout=3):
        """Do not write to a recovered terminal until a known frame is replayed."""
        with self.cv:
            self.cv.wait_for(lambda: not self.begin or self.stop.is_set(), timeout)
            return not self.begin and not self.stop.is_set()

    def _feed(self, data):
        data = self.pending + data
        self.pending = ""
        if self.begin:
            _, found, tail = data.partition(self.begin)
            if not found:
                # A busy PTY may have evicted the beginning of the command.
                end = self.end.search(data) if self.replaying else None
                if not end:
                    self.pending = data[-64:]
                    return
                tail = data[end.start():]
            self.begin = None
            data = tail
        match = self.end.search(data)
        if match:
            self._append(data[:match.start()])
            self.code = int(match[1])
            self.background = bool(match[2])
            self.emit("exit", f"{self.code}  ·  {time.monotonic() - self.started:.2f}s")
            self.state = "idle"
            self.cv.notify_all()
        else:
            # Hold a possible split frame without delaying normal interactive prompts.
            pos = data.rfind("@" if self.printable else "\x1e")
            if self.printable and pos >= 0:
                marker = "@RK_E" + self.key + ":"
                tail = data[pos:]
                if not (marker.startswith(tail) or tail.startswith(marker)):
                    pos = -1
            if pos >= 0 and len(data) - pos < 64:
                self.pending, data = data[pos:], data[:pos]
            self._append(data)

    def _send(self, data):
        try:
            self.pty.send(data)
        except Exception:
            self._lost()
            raise RuntimeError("Transport lost. Check remote state before retrying.") from None

    def run(self, command, wait_ms=1000, limit=32000):
        if "\0" in command or len(command.encode()) > 65536:
            raise ValueError("Commands must fit in 64 KiB and contain no NUL")
        with self.lock:
            key = secrets.token_hex(12)
            with self.cv:
                if self.state != "idle" or self.buffer:
                    raise ValueError("Session busy, disconnected or output unread. Poll write_stdin.")
                if self.checkpoint:
                    self.checkpoint(key)
                self.replaying = False
                self._expect(key)
                self.emit("command", command)
            # Keep control characters out of readline. Chunk below canonical line limits.
            lines = []
            quoted = shlex.quote(command)
            if command.isprintable() and "!" not in command and len(quoted.encode()) <= 2600:
                source = quoted
            else:
                encoded = base64.b64encode(command.encode()).decode()
                lines.append(" __mcp_src=''\r")
                for i in range(0, len(encoded), 2800):
                    lines.append(f" __mcp_src+={encoded[i:i+2800]}\r")
                source = '"$(printf %s "$__mcp_src" | base64 -d)"'
            # Keep the nonce separate from each printf format so input echo cannot match.
            prefix, suffix = ("@RK_", "@") if self.printable else (r"\036", r"\037")
            # SSH prints completion inline. Keep the prompt hook for Ctrl+C.
            inline = '; __mcp_done "$?"' if self.printable else ""
            lines.append(
                " PROMPT_COMMAND='__mcp_done \"$?\"'; "
                " __mcp_done(){ unset PROMPT_COMMAND; "
                'local __mcp_jobs=""; [[ -n $(jobs -p) ]] && __mcp_jobs=:jobs; '
                f"printf '{prefix}E%s:%s%s{suffix}' {key} \"$1\" \"$__mcp_jobs\"; }}; "
                f"printf '{prefix}B%s{suffix}' {key}; "
                f"eval -- {source}{inline}\r"
            )
            self._send("".join(lines))
            return self._result(wait_ms, limit)

    def write(self, chars="", wait_ms=1000, limit=32000):
        with self.lock:
            if chars:
                if self.state != "running" or self.begin:
                    raise ValueError("Send input only to a started foreground command")
                self.emit("input", "Ctrl+C" if chars == "\x03" else "Input sent")
                self._send(chars)
            return self._result(wait_ms, limit)

    def _result(self, wait_ms, limit):
        deadline = time.monotonic() + min(30000, max(0, wait_ms)) / 1000
        limit = min(131072, max(1, limit))
        with self.cv:
            while self.state == "running" and len(self.buffer) < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cv.wait(remaining)
            output, self.buffer = self.buffer[:limit], self.buffer[limit:]
            dropped, self.dropped = self.dropped, 0
            return dict(status=self.state, exit_code=self.code, output=output,
                        more=bool(self.buffer), dropped_chars=dropped)

    def shutdown(self, terminate):
        self._lost()
        self.pty.detach()
        if terminate:
            self.pty.terminate()
