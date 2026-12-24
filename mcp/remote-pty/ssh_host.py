"""Independent Windows Terminal pane. Human authentication never uses MCP."""
import os
from multiprocessing import AuthenticationError
from multiprocessing.connection import Listener
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import time

from lifecycle import should_close
from observer import Observer
from session import Session
from ssh_link import path_for, pipe, publish, receive, send, target
from viewer import clean, render
from xterm import windows_input


class LocalPTY:
    def __init__(self, process):
        self.process = process
        self.buffer = queue.Queue(128)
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
        block = self.buffer.get()
        if block is None:
            raise EOFError
        return block

    def send(self, data):
        self.process.write(data)

    def ping(self):
        if not self.process.isalive():
            raise EOFError

    def detach(self):
        pass

    def terminate(self):
        self.process.close(force=True)


def spawn(dest):
    from winpty import PtyProcess
    exe = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
    if not exe.is_file():
        raise RuntimeError("Install Windows OpenSSH Client")
    env = dict(os.environ, SSH_ASKPASS_REQUIRE="never", PYWINPTY_BACKEND="0")
    for k in ("JUPYTER_URL", "JUPYTER_TOKEN"):
        env.pop(k, None)
    return LocalPTY(PtyProcess.spawn([str(exe), "-tt", "-o", "EscapeChar=none", "--", dest.host],
                                     env=env, dimensions=(40, 160)))


def human(pty, read, cancelled, display):
    """Only the local keyboard can transition from authentication to the probe."""
    deadline = time.monotonic() + 600
    while not cancelled() and time.monotonic() < deadline:
        for _ in range(128):
            try:
                block = pty.buffer.get_nowait()
            except queue.Empty:
                break
            if block is None:
                return False
            display(clean(block))
        chars = read()
        if chars == "\x1d":
            return not cancelled()
        if chars == "" or chars == "\x1c":
            return False
        if chars and "\x1d" not in chars:
            pty.send(chars)
    return False


def verify(session, dest):
    # No user-controlled values in the probe. Session discards pre-marker output.
    result = session.run('test -n "$BASH_VERSION" && test -t 0 && command -v base64 >/dev/null '
                         '&& hostname && whoami && pwd && tty', 10000)
    fields = clean(result["output"]).splitlines()
    if result["exit_code"] != 0 or len(fields) != 4 or not all(fields):
        raise RuntimeError("Expected interactive Bash")
    host, user, cwd, tty = fields
    if (dest.expected_host and host != dest.expected_host) or (
            dest.expected_user and user != dest.expected_user):
        raise RuntimeError("Target mismatch")
    return dict(hostname=host, user=user, cwd=cwd, tty=tty)


class Host:
    def __init__(self, session, info, policy):
        self.s = session
        self.info = info
        self.policy = policy
        self.done = threading.Event()
        self.observer = Observer()
        self.observer.ready.set()
        self.s.observer = self.observer

    def shutdown(self):
        if should_close(self.policy, self.s.state, self.s.background):
            self.done.set()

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
            self.s.observer = self.observer if msg["enabled"] else None
        elif op == "close":
            return dict(status="closed")
        elif op == "disconnect":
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


def run(sid, name, policy):
    import win32crypt

    dest = target(name)
    cancel = path_for(sid).with_suffix(".cancel")

    def state(status, current=policy, **extra):
        publish(sid, profile="ssh:" + name, target=dest.host, status=status,
                policy=current, **extra)

    print(f"\n  SSH  /  {dest.host}  ·  HUMAN CONTROL")
    print("  Login here. At an idle Bash prompt press Ctrl+] to hand over.")
    print("  Ctrl+\\ cancels. Closing this pane ends SSH.\n", flush=True)
    state("waiting_auth")
    pty = None
    try:
        if cancel.exists():
            return
        pty = spawn(dest)
        with windows_input() as read:
            if not human(pty, read, cancel.exists, lambda text: print(text, end="", flush=True)):
                return
            state("verifying")
            print("\n  Checking remote Bash and target...", flush=True)
            session = Session(pty, name)
            info = verify(session, dest)
            if cancel.exists():
                return
            host = Host(session, info, policy)
            key = secrets.token_bytes(32)
            sealed = win32crypt.CryptProtectData(key, None, None, None, None, 1).hex()
            with Listener(pipe(sid), family="AF_PIPE", authkey=key) as listener:
                def update(value):
                    state("ready", value, auth=sealed)

                threading.Thread(target=host.serve, args=(listener, update), daemon=True).start()
                print("\033[2J\033[H\033[96m  SSH   /   READ ONLY\033[0m")
                print(f"  {dest.host}  ·  {info['user']}@{info['hostname']}")
                print("  Closing this pane ends SSH. Ctrl+\\ ends this connection.\n", flush=True)
                update(policy)
                subprocess.Popen([str(Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"),
                                  "-w", "0", "move-focus", "left"], creationflags=subprocess.CREATE_NO_WINDOW,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                while not (cancel.exists() or host.done.is_set() or session.stop.is_set()):
                    if read() == "\x1c":
                        break
                    for _ in range(256):
                        try:
                            render(host.observer.events.get_nowait())
                        except queue.Empty:
                            break
    finally:
        path_for(sid).unlink(missing_ok=True)
        cancel.unlink(missing_ok=True)
        if pty:
            pty.terminate()


if __name__ == "__main__":
    try:
        run(*sys.argv[1:])
    except Exception:
        print("\nSSH connection or handoff failed. Check login, Bash, TTY and expected host/user.")
        time.sleep(5)
