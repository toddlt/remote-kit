"""Console-free SSH host. The login pane and observers can exit independently."""
from contextlib import suppress
import os
from multiprocessing import AuthenticationError
from multiprocessing.connection import Listener
from pathlib import Path
import queue
import secrets
import shlex
import sys
import threading
import time

from lifecycle import should_close
from observer import Observer, launch_windows
from session import Session
from ssh_link import path_for, pipe, publish, receive, send, target
from viewer import clean
from ssh_pane import Frames, send_frame


class LocalPTY:
    # Jump hosts and terminal renderers can consume ASCII control delimiters.
    printable_frames = True
    def __init__(self, process):
        self.process = process
        self.buffer = queue.Queue(128)
        self.paused = threading.Event()
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        try:
            while True:
                data = self.process.read(32768)
                if data:
                    self.buffer.put(data)
        except Exception:
            self.buffer.put(None)

    def read(self):
        while not self.paused.is_set():
            try:
                block = self.buffer.get(timeout=0.2)
            except queue.Empty:
                continue
            if block is None:
                break
            return block
        raise EOFError

    def return_to_human(self, session):
        # Stop the failed probe's reader before the login loop takes over.
        self.paused.set()
        if not session.stop.wait(2) or not self.process.isalive():
            raise EOFError
        self.paused.clear()

    def send(self, data):
        self.process.write(data)

    def ping(self):
        if not self.process.isalive():
            raise EOFError

    def detach(self):
        pass

    def terminate(self):
        self.process.close(force=True)


def bootstrap():
    """OpenSSH sends this exec request only after successful authentication."""
    nonce = secrets.token_hex(16)
    # Install the signal after profile loading. Login scripts often replace
    # PROMPT_COMMAND. Keep stdin on the SSH PTY throughout initialization.
    init = (
        'if [[ -r /etc/profile ]]; then . /etc/profile; fi; '
        'for __rk_file in ~/.bash_profile ~/.bash_login ~/.profile; do '
        'if [[ -r $__rk_file ]]; then . "$__rk_file"; break; fi; done; '
        'unset __rk_file PROMPT_COMMAND; '
        'builtin printf "\\n@RK_READY_%s@\\n" ' + nonce
    )
    shell = 'exec bash --rcfile <(printf "%s\\n" ' + shlex.quote(init) + ') -i'
    command = (
        'if test -t 0 && test -t 1; then printf "\\n@RK_LOGIN_%s@\\n" ' + nonce +
        '; else printf "\\n@RK_NOTTY_%s@\\n" ' + nonce + '; exit 1; fi; '
        'exec bash --noprofile --norc -c ' + shlex.quote(shell)
    )
    return command, "@RK_READY_" + nonce + "@"


def spawn(dest, command=None):
    from winpty import PtyProcess
    exe = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
    if not exe.is_file():
        raise RuntimeError("Install Windows OpenSSH Client")
    env = dict(os.environ, SSH_ASKPASS_REQUIRE="never", PYWINPTY_BACKEND="0")
    for k in ("JUPYTER_URL", "JUPYTER_TOKEN"):
        env.pop(k, None)
    args = [str(exe), "-tt", "-o", "EscapeChar=none", "--", dest.host]
    if command:
        args.append(command)
    return LocalPTY(PtyProcess.spawn(args, env=env, dimensions=(40, 160)))


def human(pty, read, cancelled, display, marker=None, authenticated=None, stalled=None):
    """Require a fresh shell marker or an explicit local handoff. Never guess from prompts."""
    deadline = time.monotonic() + 600
    pending = ""
    login = marker.replace("@RK_READY_", "@RK_LOGIN_") if marker else None
    notty = marker.replace("@RK_READY_", "@RK_NOTTY_") if marker else None
    hint_at = None
    while not cancelled() and time.monotonic() < deadline:
        if hint_at and time.monotonic() >= hint_at:
            reason = "Interactive TTY allocated. Bash initialization has not finished or its signal was lost."
            if stalled:
                stalled(reason)
            display(f"\n  {reason}\n  Still listening for Bash. No input needed on a blank pane.\n")
            hint_at = None
        for _ in range(128):
            try:
                block = pty.buffer.get_nowait()
            except queue.Empty:
                break
            if block is None:
                return False
            text = pending + block
            if marker:
                if notty and notty in text:
                    reason = "Remote command has no interactive TTY. Use manual mode on the next connection."
                    if stalled:
                        stalled(reason)
                    display(f"\n  {reason}\n  Cancel with Ctrl+\\.\n")
                    # No safe interactive channel. Accept cancellation only.
                    while not cancelled() and time.monotonic() < deadline:
                        if read() in ("", "\x1c"):
                            break
                    return False
                if login and login in text:
                    text = text.replace(login, "")
                    login = None
                    hint_at = time.monotonic() + 12
                    if authenticated:
                        authenticated()
                before, matched, _ = text.partition(marker)
                if matched:
                    display(clean(before))
                    return not cancelled()
                # Never withhold a complete authentication prompt.
                pos = text.rfind("@")
                pending = text[pos:] if pos >= 0 and (marker.startswith(text[pos:]) or
                          (login and login.startswith(text[pos:])) or notty.startswith(text[pos:])) else ""
                if pending:
                    text = text[:pos]
            display(clean(text))
        chars = read()
        if chars == "\x1d":
            return not cancelled()
        if chars == "" or chars == "\x1c":
            return False
        if chars and "\x1d" not in chars:
            pty.send(chars)
    return False


class ProbeError(RuntimeError):
    """Static messages only. Never include login or shell output."""


def verify(session, dest):
    # No user-controlled values in the probe. Session discards pre-marker output.
    # Ctrl+E, Ctrl+U: discard any unfinished Readline input without submitting it.
    session.pty.send("\x05\x15")
    result = session.run('(test -n "$BASH_VERSION" || exit 41; test -t 0 || exit 42; '
                         'command -v base64 >/dev/null || exit 43; '
                         'hostname && whoami && pwd && tty)', 10000)
    if result["exit_code"] is None:
        if session.begin:
            raise ProbeError("No Bash probe start marker received. Do not retry on a blank pane.")
        raise ProbeError("Bash probe started but did not finish. Check Bash hooks or stalled commands.")
    if result["exit_code"] != 0:
        raise ProbeError({41: "Bash is required.", 42: "No interactive TTY.",
                          43: "Missing base64."}.get(result["exit_code"],
                                                    "Host, user, directory or TTY check failed."))
    # Some PTYs emit CR CR LF, and shell hooks can add blank lines.
    fields = [line for line in clean(result["output"]).splitlines() if line.strip()]
    if len(fields) != 4:
        raise ProbeError("Unexpected probe output. Check shell hooks and terminal formatting.")
    host, user, cwd, tty = fields
    if dest.expected_host and host != dest.expected_host:
        raise ProbeError("Host does not match expected_host.")
    if dest.expected_user and user != dest.expected_user:
        raise ProbeError("User does not match expected_user.")
    return dict(hostname=host, user=user, cwd=cwd, tty=tty)


class Host:
    def __init__(self, session, info, policy):
        self.s = session
        self.info = info
        self.policy = policy
        self.done = threading.Event()
        self.claimed = threading.Event()

    def observe(self, enabled, launch=launch_windows):
        with self.s.observer_lock:
            if not enabled:
                if self.s.observer:
                    self.s.observer.stop(immediate=True)
                return
            if self.s.observed:
                return
            stream = Observer()
            stream.start({"SSH": self.s.target, "Host": self.info["hostname"],
                          "User": self.info.get("user", ""), "Idle": "30s · SSH stays connected"}, launch)
            with self.s.cv:
                if self.s.stop.is_set():
                    stream.stop(immediate=True)
                    raise EOFError
                self.s.observer = stream
                if self.s.state == "running":
                    self.s.emit("status", "Joined a running command")

    def expire_view(self):
        with self.s.cv:
            if (self.s.observed and self.s.state == "idle"
                    and time.monotonic() - self.s.observer.last_event >= 30):
                self.s.observer.stop(immediate=True)

    def shutdown(self):
        if should_close(self.policy, self.s.state, self.s.background):
            self.done.set()
        else:
            self.observe(False)

    def end_view(self):
        # Let the viewer display final output briefly without keeping SSH alive.
        stream = self.s.observer
        if stream and not stream.immediate:
            stream.stop()
            stream.done.wait(0.75)

    def dispatch(self, msg):
        op = msg["op"]
        if op in ("run", "write"):
            fn = self.s.run if op == "run" else self.s.write
            return fn(msg["text"], msg["wait"], msg["limit"])
        if op == "set_policy":
            if msg["policy"] not in ("auto", "persistent", "ephemeral"):
                raise ValueError
            self.policy = msg["policy"]
        elif op == "observe":
            self.observe(msg["enabled"])
        elif op == "close":
            return dict(status="closed")
        elif op == "disconnect":
            self.observe(False)
            return dict(status="detached")
        elif op not in ("status", "shutdown"):
            raise ValueError
        return dict(self.info, status=self.s.state, policy=self.policy,
                    observing=self.s.observed, unread_chars=len(self.s.buffer),
                    background=self.s.background)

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
                            result = {"error": "SSH operation failed. Check state and pending output."}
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


def run(sid, name, policy, handoff_mode):
    import win32crypt

    dest = target(name)
    cancel = path_for(sid).with_suffix(".cancel")

    def state(status, current=policy, **extra):
        publish(sid, profile="ssh:" + name, target=dest.host, status=status,
                policy=current, **extra)

    def display(text):
        send_frame(sys.stdout.buffer, {"display": text})

    def handoff(port, ticket):
        send_frame(sys.stdout.buffer, {"viewer": [port, ticket]})

    pty = None
    host = None
    try:
        if cancel.exists():
            return
        command, marker = bootstrap() if handoff_mode == "auto" else (None, None)
        hint = ("Automatic handoff. Respond only to login prompts." if marker else
                "Manual handoff: at the final idle Bash prompt press Ctrl+].")
        display(f"\n  SSH  /  {dest.host}\n  {hint}\n"
                "  Ctrl+\\ or closing this pane cancels login.\n\n")
        pty = spawn(dest, command)
        state("waiting_auth")
        keys = Frames(sys.stdin.buffer)
        while human(pty, keys.read_key, cancel.exists, display, marker,
                    lambda: state("authenticated"),
                    lambda reason: state("handoff_required", reason=reason)):
            marker = None  # After a failed check, only a human may retry.
            state("verifying")
            send_frame(sys.stdout.buffer, {"verifying": True,
                       "display": "\n  Checking remote Bash and target...\n"})
            session = Session(pty, name)
            try:
                info = verify(session, dest)
            except ProbeError as exc:
                pty.return_to_human(session)
                state("handoff_paused", reason=str(exc))
                send_frame(sys.stdout.buffer, {"retry": True, "display":
                    f"\n  HANDOFF PAUSED  /  {exc}\n  SSH process running. HUMAN CONTROL.\n"
                    "  Retry with Ctrl+] only after resolving the issue at an idle Bash prompt.\n"})
                continue
            break
        else:
            return
        sys.stdin.close()
        if cancel.exists():
            return
        host = Host(session, info, policy)
        key = secrets.token_bytes(32)
        sealed = win32crypt.CryptProtectData(key, None, None, None, None, 1).hex()
        with Listener(pipe(sid), family="AF_PIPE", authkey=key) as listener:
            def update(value):
                state("ready", value, auth=sealed)

            threading.Thread(target=host.serve, args=(listener, update), daemon=True).start()
            try:
                display("\n  Bash verified. Starting read-only viewer...\n")
                host.observe(True, handoff)
            except Exception:
                with suppress(Exception):
                    display("\n  Viewer unavailable. SSH verified. Check ssh_status.\n")
            with suppress(OSError):
                sys.stdout.close()
            update(policy)
            deadline = time.monotonic() + 120
            while not (cancel.exists() or session.stop.is_set() or host.done.wait(0.2)):
                if not host.claimed.is_set() and time.monotonic() >= deadline:
                    break
                host.expire_view()
    except Exception:
        with suppress(Exception):
            display("\nSSH connection or handoff failed. Check login, Bash, TTY and expected host/user.\n")
        raise
    finally:
        if pty:
            with suppress(Exception):
                pty.terminate()
        if host:
            host.end_view()
        path_for(sid).unlink(missing_ok=True)
        cancel.unlink(missing_ok=True)


if __name__ == "__main__":
    run(*sys.argv[1:])
