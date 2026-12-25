"""One independent process owns one ttyd connection and arbitrates all input."""
from contextlib import suppress
from multiprocessing import AuthenticationError
from multiprocessing.connection import Listener
import queue
import re
import secrets
import sys
import threading
import time

from broker_link import path_for, pipe, publish, receive, send, target
from lifecycle import should_close
from observer import Observer, launch_windows
from session import Session
from ttyd_pane import launch
from ttyd_transport import TtydPTY
from viewer import clean


class ShellGate:
    """For shell-only gateways. Never examine pre-auth text for a prompt."""
    def __init__(self, dest):
        self.marker = "RK_AUTH_" + secrets.token_hex(16)
        user = re.escape(dest.expected_user) if dest.expected_user else r"[\w.-]+"
        identity = user + r"@[\w.-]+"
        # Default Debian/Ubuntu and RHEL prompts, including environment prefixes.
        # The command probe still checks the actual host/user; PS1 is not trusted.
        self.prompt = re.compile(
            r"(?:\([^()\r\n]{1,100}\) *)*(?:" + identity +
            r":(?:~|/)[^#$\r\n]*|\[" + identity + r" [^\]\r\n]+\])[#$] *")
        self.pending = ""
        self.tail = ""
        self.started = None
        self.match_at = None

    def feed(self, block, authenticated):
        visible = block
        if self.started is None:
            text = self.pending + block
            before, found, block = text.partition(self.marker)
            self.pending = ""
            if not found:
                # Hold only a possible fragment of our own LocalCommand marker.
                pos = text.rfind(self.marker[0])
                if pos >= 0 and self.marker.startswith(text[pos:]):
                    self.pending = text[pos:]
                    return text[:pos]
                return text
            visible = before + block
            self.started = time.monotonic()
            if authenticated:
                authenticated()
        self.tail = (self.tail + block)[-4096:]
        line = clean(self.tail).rsplit("\n", 1)[-1]
        self.match_at = time.monotonic() if self.prompt.fullmatch(line) else None
        return visible

    def typed(self):
        self.tail = ""
        self.match_at = None


class Views:
    """Independent bounded observer queues. No connection to the raw login stream."""
    def __init__(self):
        self.streams = []
        self.last_event = time.monotonic()

    @property
    def active(self):
        return any(v.active for v in self.streams)

    def publish(self, kind, text):
        self.last_event = time.monotonic()
        for stream in self.streams:
            stream.publish(kind, text)

    def stop(self, immediate=False):
        for stream in self.streams:
            stream.stop(immediate=immediate)


def panel():
    key = secrets.token_bytes(32)
    address = pipe("ttyd-" + secrets.token_hex(16))
    with Listener(address, family="AF_PIPE", authkey=key) as listener:
        launch(address, key.hex())
        result = queue.Queue()

        def accept():
            try:
                result.put(listener.accept())
            except (OSError, AuthenticationError):
                result.put(None)
        threading.Thread(target=accept, daemon=True).start()
        conn = result.get(timeout=12)
        if not conn:
            raise RuntimeError("Panel failed")
        return conn


class VerificationError(ValueError):
    """Only fixed stage names, status flags and numeric exit codes may cross IPC."""


def checked_output(s, stage, result):
    if result.get("status") == "disconnected":
        raise VerificationError(f"{stage}: terminal disconnected.")
    if result["more"] or result.get("dropped_chars"):
        raise VerificationError(f"{stage}: output exceeded the verification limit.")
    code = result["exit_code"]
    if code is None:
        if not s.begin:
            detail = "start marker received, completion missing"
        elif s.got_echo:
            detail = "input echo received, start marker missing"
        elif s.got_bytes:
            detail = "terminal traffic received, start marker missing"
        else:
            detail = "no terminal response"
        raise VerificationError(f"{stage}: timed out ({detail}).")
    if code != 0:
        raise VerificationError(f"{stage}: exit code {code}.")
    return clean(result["output"]).strip()


def verify(s, dest):
    def field(stage, expression):
        value = checked_output(s, stage, s.probe(expression))
        if not value or len(value.splitlines()) != 1:
            raise VerificationError(f"{stage}: missing or malformed response.")
        return value

    if field("Terminal round trip", "OK") != "OK":
        raise VerificationError("Terminal round trip: unexpected response.")
    field("Bash version", "$BASH_VERSION")
    tty = field("Input TTY", "$(test -t 0 && tty)")
    field("base64 lookup", "$(command -v base64)")
    host = field("Hostname", "$(hostname)")
    user = field("Username", "$(whoami)")
    cwd = field("Working directory", "$(pwd)")
    if dest.expected_host and host != dest.expected_host:
        raise VerificationError("Hostname does not match expected_host.")
    if dest.expected_user and user != dest.expected_user:
        raise VerificationError("Username does not match expected_user.")
    # Exercise the same path as an MCP command, without substituting another
    # protocol after login or exposing the probe output.
    checked_output(s, "Bash command channel (stdout TTY)", s.run("test -t 1", 8000))
    return dict(hostname=host, user=user, cwd=cwd, tty=tty)


class Broker:
    def __init__(self, name, dest, policy, cancelled):
        self.name, self.dest, self.policy = name, dest, policy
        self.cancelled = cancelled
        self.done = threading.Event()
        self.claimed = threading.Event()
        self.owner = "human"
        self.views = Views()
        self.raw = queue.Queue(512)
        self.s = None
        self.info = {}
        self.failure = None

    def idle(self, text):
        if self.owner == "human":
            try:
                self.raw.put_nowait(text)
            except queue.Full:
                self.done.set()  # Never block the unique reader or silently lose login prompts.

    def observe(self, enabled=True, launch_view=launch_windows, extra=False):
        with self.s.observer_lock:
            if not enabled:
                self.views.stop(immediate=True)
                return
            if self.views.active and not extra:
                return
            stream = Observer()
            stream.start({"Target": self.name, "Host": self.info["hostname"],
                          "User": self.info["user"], "Idle": "30s"}, launch_view)
            with self.s.cv:
                self.views.streams = [v for v in self.views.streams if v.active] + [stream]
                self.views.last_event = time.monotonic()
                self.s.observer = self.views

    def human(self, conn, gate=None, state=None, redraw=False):
        interactive = state is None  # Only after a verified session was handed to the user.
        if redraw:
            # At a known idle Bash only, clear the internal command history
            # from the visible screen before ConPTY repaints at the new size.
            self.s.pty.send("\x0c")
            time.sleep(.15)
        send(conn, {"interactive": interactive, "display": f"\n  {self.name}  /  HUMAN CONTROL\n" +
            ("  Automatic handoff after SSH login.\n" if gate else
             "  At the final idle Bash prompt, press Ctrl+] to give control to Agent.\n") +
            "  Ctrl+\\ closes the pane.\n"})
        deadline = time.monotonic() + 600 if state else float("inf")
        warned = False
        while not (self.cancelled() or self.s.stop.is_set() or self.done.is_set()):
            if time.monotonic() >= deadline:
                raise TimeoutError
            try:
                text = self.raw.get(timeout=0 if conn.poll() else .008)
                if gate:
                    text = gate.feed(text, lambda: state("authenticated"))
                # Keep terminal controls for interactive rendering. Login and
                # observer traffic remain separate and text-only.
                send(conn, {"terminal": text} if interactive else {"display": clean(text)})
            except queue.Empty:
                pass
            if conn.poll():
                key = receive(conn)
                if isinstance(key, dict):
                    if interactive and "size" in key:
                        self.s.pty.resize(*key["size"])
                    continue
                if key == "\x1d":
                    break
                if not key or key == "\x1c":
                    raise EOFError
                if gate:
                    gate.typed()
                self.s.pty.send(key)
            elif gate and gate.started and self.raw.empty():
                if gate.match_at and time.monotonic() - gate.match_at >= .5:
                    break
                if not warned and time.monotonic() - gate.started > 15:
                    warned = True
                    state("handoff_required", reason="SSH authenticated. No recognized shell prompt.")
                    send(conn, {"display": "\n  At an idle Bash prompt only, press Ctrl+].\n"})
        else:
            raise EOFError
        self.owner = "verifying"
        if state:
            state("verifying")
        send(conn, {"enabled": False, "display": "\n  Checking Bash and target...\n"})
        if interactive:
            # Never parse command frames at a narrow user-pane width. Let
            # ConPTY finish repainting before sending the first check.
            self.s.pty.resize(160, 40)
            time.sleep(.3)
        info = verify(self.s, self.dest)
        if self.info and any(info[k] != self.info[k] for k in ("hostname", "user", "tty")):
            raise VerificationError("Host, user or TTY changed during takeover.")
        self.info = info
        self.raw = queue.Queue(512)
        with suppress(Exception):
            self.observe(True, lambda port, ticket: send(conn, {"viewer": [port, ticket]}), True)
        self.owner = "agent"

    def takeover(self):
        if self.owner not in ("agent", "paused") or self.s.state != "idle" or self.s.buffer:
            return {"error": "Takeover requires idle Bash with no unread output."}
        conn = panel()
        redraw = self.owner == "agent"
        self.owner = "human"
        self.failure = None
        self.observe(False)

        def work():
            try:
                with conn:
                    self.human(conn, redraw=redraw)
            except VerificationError as exc:
                self.failure = str(exc)
                self.owner = "paused"
            except Exception:
                self.failure = "Human pane closed or verification failed. Agent input remains locked."
                self.owner = "paused"
        threading.Thread(target=work, daemon=True).start()

    def dispatch(self, msg):
        op = msg["op"]
        if op in ("run", "write", "observe") and self.owner != "agent":
            return {"error": "Input and output are private until the user releases control."}
        if op in ("run", "write"):
            fn = self.s.run if op == "run" else self.s.write
            return fn(msg["text"], msg["wait"], msg["limit"])
        if op == "takeover":
            error = self.takeover()
            if error:
                return error
        elif op == "set_policy":
            if msg["policy"] not in ("auto", "persistent", "ephemeral"):
                raise ValueError
            self.policy = msg["policy"]
        elif op == "observe":
            self.observe(msg["enabled"], extra=msg.get("extra", False))
        elif op == "close":
            return dict(status="closed")
        elif op == "disconnect":
            self.observe(False)
            return dict(status="detached")
        elif op not in ("status", "shutdown"):
            raise ValueError
        if self.owner != "agent":
            return dict(status=self.owner, reason=self.failure, policy=self.policy)
        return dict(self.info, status=self.s.state, policy=self.policy,
                    observing=self.views.active, viewers=sum(v.active for v in self.views.streams),
                    unread_chars=len(self.s.buffer), background=self.s.background)

    def shutdown(self):
        if self.policy == "ephemeral" or (self.owner == "agent" and
                should_close(self.policy, self.s.state, self.s.background)):
            self.done.set()
        else:
            self.observe(False)


    def serve(self, listener, update):
        while not self.done.is_set():
            try:
                conn = listener.accept()
            except AuthenticationError:
                continue
            except OSError:
                self.done.set()
                return
            with conn:
                self.claimed.set()
                try:
                    while True:
                        msg = receive(conn)
                        try:
                            result = self.dispatch(msg)
                            if msg["op"] == "set_policy":
                                update(self.policy)
                        except Exception:
                            result = {"error": "Terminal operation failed. Check state and pending output."}
                        send(conn, result)
                        if msg["op"] == "disconnect":
                            break
                        if msg["op"] == "close":
                            self.done.set()
                            return
                        if msg["op"] == "shutdown":
                            self.shutdown()
                            break
                except (EOFError, OSError, ValueError):
                    self.shutdown()


def run(sid, name, policy, handoff):
    import win32crypt

    dest = target(name)
    cancel = path_for(sid).with_suffix(".cancel")
    broker = Broker(name, dest, policy, cancel.exists)

    def state(status, current=policy, **extra):
        publish(sid, profile="ttyd:" + name, target=name, status=status, policy=current, **extra)

    pty = None
    try:
        state("waiting_auth")
        with panel() as conn:
            if cancel.exists():
                return
            gate = ShellGate(dest) if handoff == "auto" else None
            args = list(dest.command)
            if gate:
                args[1:1] = ["-tt", "-o", "EscapeChar=none", "-o", "PermitLocalCommand=yes",
                             "-o", "LocalCommand=echo " + gate.marker, "--"]
            pty = TtydPTY(args)
            broker.s = Session(pty, name, idle_sink=broker.idle)
            broker.human(conn, gate, state)
        key = secrets.token_bytes(32)
        sealed = win32crypt.CryptProtectData(key, None, None, None, None, 1).hex()
        with Listener(pipe(sid), family="AF_PIPE", authkey=key) as listener:
            def update(value):
                state("ready", value, auth=sealed)
            threading.Thread(target=broker.serve, args=(listener, update), daemon=True).start()
            update(policy)
            deadline = time.monotonic() + 120
            while not (cancel.exists() or broker.s.stop.is_set() or broker.done.wait(.2)):
                if not broker.claimed.is_set() and time.monotonic() > deadline:
                    break
                with broker.s.cv:
                    if (broker.views.active and broker.s.state == "idle" and
                            time.monotonic() - broker.views.last_event >= 30):
                        broker.views.stop(immediate=True)
    except Exception as exc:
        if not cancel.exists():
            reason = (str(exc) if isinstance(exc, VerificationError)
                      else "Panel or local ttyd unavailable, closed or timed out.")
            state("failed", reason=reason + " No usable session.")
            if pty:
                pty.terminate()
                pty = None
            for _ in range(150):
                if cancel.exists():
                    break
                time.sleep(.2)
    finally:
        broker.views.stop(immediate=True)
        if pty:
            with suppress(Exception):
                pty.terminate()
        path_for(sid).unlink(missing_ok=True)
        cancel.unlink(missing_ok=True)
        with suppress(OSError):
            path_for(sid).with_suffix(".lock").unlink(missing_ok=True)


if __name__ == "__main__":
    run(*sys.argv[1:])
