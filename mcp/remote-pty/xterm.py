#!/usr/bin/env python3
"""Attach your local terminal to a new Jupyter shell. Ctrl-] disconnects."""

import argparse
import codecs
import getpass
import json
import os
import re
import secrets
import shlex
import select
import shutil
import sys
import threading
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from websocket import (ABNF, WebSocketException, WebSocketTimeoutException,
                       create_connection)


@contextmanager
def terminal_input():
    """Yield a polling function that returns text, None on idle, or "" at EOF."""
    if os.name == "nt":
        with windows_input() as read:
            yield read
        return

    import termios
    import tty

    fd = sys.stdin.fileno()
    settings = termios.tcgetattr(fd) if os.isatty(fd) else None
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def read():
        if not select.select([fd], [], [], 0.1)[0]:
            return None
        data = os.read(fd, 4096)
        if not data:
            return ""
        return decoder.decode(data) or None

    try:
        if settings is not None:
            tty.setraw(fd)
        yield read
    finally:
        if settings is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, settings)


@contextmanager
def windows_input():
    """Forward Windows Terminal VT input, including mouse reports."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    stdin = msvcrt.get_osfhandle(sys.stdin.fileno())
    stdout = msvcrt.get_osfhandle(sys.stdout.fileno())

    def mode(handle):
        flags = wintypes.DWORD()
        if not kernel.GetConsoleMode(handle, ctypes.byref(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
        return flags.value

    def set_mode(handle, flags):
        if not kernel.SetConsoleMode(handle, flags):
            raise ctypes.WinError(ctypes.get_last_error())

    input_mode, output_mode = mode(stdin), mode(stdout)

    class KeyEvent(ctypes.Structure):
        _fields_ = [
            ("down", wintypes.BOOL), ("repeat", wintypes.WORD),
            ("key", wintypes.WORD), ("scan", wintypes.WORD),
            ("char", wintypes.WORD), ("modifiers", wintypes.DWORD),
        ]

    class InputRecord(ctypes.Structure):
        _fields_ = [("kind", wintypes.WORD), ("event", KeyEvent)]

    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReadConsoleInputW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(InputRecord), wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    decoder = codecs.getincrementaldecoder("utf-16-le")(errors="replace")

    def read():
        result = kernel.WaitForSingleObject(stdin, 100)
        if result == 258:  # WAIT_TIMEOUT
            return None
        if result != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        records = (InputRecord * 128)()
        count = wintypes.DWORD()
        if not kernel.ReadConsoleInputW(stdin, records, len(records), ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())
        chunks = []
        for record in records[:count.value]:
            if record.kind == 1:  # KEY_EVENT
                event = record.event
                # VT keyboard and mouse reports arrive as Unicode key records.
                if event.down and event.char:
                    units = event.char.to_bytes(2, "little") * event.repeat
                    chunks.append(decoder.decode(units))
        return "".join(chunks) or None

    # Enable VT input translation for mouse reports and output ANSI rendering.
    set_mode(stdin, (input_mode & ~(0x0001 | 0x0002 | 0x0004)) | 0x0200)
    try:
        set_mode(stdout, output_mode | 0x0001 | 0x0004)
        yield read
    finally:
        try:
            set_mode(stdin, input_mode)
        finally:
            set_mode(stdout, output_mode)


class ClientError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def config_path():
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "jupyter-shell" / "config.json"


def parse_url(value):
    url = urlsplit(value.strip())
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ClientError("Use an http:// or https:// Jupyter URL.")
    prefix = url.path.rstrip("/")
    if prefix.endswith("/lab"):
        prefix = prefix[:-4]
    return urlunsplit((url.scheme, url.netloc, prefix, "", "")), parse_qs(url.query).get("token", [""])[0]


def load_config():
    try:
        with config_path().open(encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        return {"active": None, "profiles": {}}
    if "url" in config:
        return {"active": "default", "profiles": {"default": config}}
    return config


def configure(action, name):
    config = load_config()
    profiles = config["profiles"]
    if action == "list":
        for key, profile in profiles.items():
            print("*" if key == config["active"] else " ", key, profile["url"])
        return
    if action == "use":
        if name not in profiles:
            raise ClientError("Unknown profile.")
        config["active"] = name
    else:
        if action == "add" and name in profiles:
            raise ClientError("Profile exists. Use config set NAME to update it.")
        name = name or config["active"] or "default"
        if not re.fullmatch(r"[\w.-]+", name):
            raise ClientError("Invalid profile name.")
        profiles[name] = prompt_profile()
        if not config["active"]:
            config["active"] = name
    write_config(config)
    print("Active profile:", config["active"], file=sys.stderr)


def prompt_profile():
    if not sys.stdin.isatty():
        raise ClientError("Run config in an interactive terminal.")
    base, token = parse_url(getpass.getpass("Jupyter URL (input hidden): "))
    token = token or getpass.getpass("Jupyter token: ")
    if not token:
        raise ClientError("A token is required.")
    return {"url": base, "token": token}


def write_config(config):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with handle:
            json.dump(config, handle, indent=2)
        os.replace(handle.name, path)
    finally:
        Path(handle.name).unlink(missing_ok=True)
    print(f"Saved configuration to {path}", file=sys.stderr)


def credentials(override, profile):
    config = load_config()
    if profile and profile not in config["profiles"]:
        raise ClientError("Unknown profile.")
    saved = config["profiles"].get(profile or config["active"], {})
    if profile:
        return saved["url"], saved["token"]
    saved_base = saved.get("url")
    env_url = os.environ.get("JUPYTER_URL")
    base, token = parse_url(override or env_url or saved_base
                            or "http://127.0.0.1:8888")
    # An environment token belongs to its environment URL, if supplied.
    env_base = parse_url(env_url)[0] if env_url else saved_base
    if not token and (not env_base or base == env_base):
        token = os.environ.get("JUPYTER_TOKEN")
    if not token and base == saved_base:
        token = saved.get("token")
    if not token and sys.stdin.isatty():
        token = getpass.getpass("Jupyter token: ")
    if not token:
        raise ClientError("Missing token. Run config or set JUPYTER_TOKEN.")
    return base, token


class Server:
    def __init__(self, base, token):
        self.base = base
        self.token = token
        self.opener = build_opener(NoRedirect())

    def api(self, method="GET", name=None):
        path = "/api/terminals"
        if name is not None:
            path += "/" + terminal_id(name)
        req = Request(self.base + path, method=method,
                      headers={"Authorization": f"token {self.token}"},
                      data=b"" if method == "POST" else None)
        with self.opener.open(req, timeout=10) as response:
            if method != "DELETE":
                return json.load(response)

    def connect(self, name):
        url = urlsplit(self.base)
        scheme = "wss" if url.scheme == "https" else "ws"
        address = urlunsplit((scheme, url.netloc,
                              url.path + "/terminals/websocket/" + terminal_id(name),
                              urlencode({"token": self.token}), ""))
        return create_connection(address, timeout=10, redirect_limit=0)

    @contextmanager
    def temporary(self):
        name = self.api("POST")["name"]
        try:
            ws = self.connect(name)
            try:
                yield ws
            finally:
                ws.close(timeout=1)
        finally:
            try:
                self.api("DELETE", name)
            except Exception as exc:
                if getattr(exc, "code", None) != 404:
                    print("Could not confirm terminal cleanup.", file=sys.stderr)


def terminal_id(name):
    if not name or name in (".", "..") or "/" in name or chr(92) in name:
        raise ClientError("Invalid terminal name.")
    return quote(name, safe="")


def relay(ws, read):
    """Return True for an intentional exit, False for transport loss."""
    done = threading.Event()
    ended = threading.Event()
    errors = []

    def receive():
        try:
            while not done.is_set():
                opcode, payload = ws.recv_data(control_frame=True)
                if opcode == ABNF.OPCODE_CLOSE:
                    break
                if opcode != ABNF.OPCODE_TEXT:
                    continue
                kind, *args = json.loads(payload)
                if kind == "disconnect":
                    ended.set()
                    break
                if kind == "stdout":
                    sys.stdout.buffer.write(args[0].encode())
                    sys.stdout.buffer.flush()
        except (WebSocketException, OSError):
            pass
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    ws.settimeout(30)
    size = shutil.get_terminal_size()
    ws.send(json.dumps(["set_size", size.lines, size.columns, 0, 0]))
    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    next_ping = time.monotonic() + 10
    next_resize = time.monotonic() + 0.2
    try:
        while not done.is_set():
            data = read()
            if data == "" or (data and "\x1d" in data):
                return True
            if done.is_set():
                break
            if time.monotonic() >= next_resize:
                current = shutil.get_terminal_size()
                if current != size:
                    size = current
                    ws.send(json.dumps(["set_size", size.lines, size.columns, 0, 0]))
                next_resize = time.monotonic() + 0.2
            if time.monotonic() >= next_ping:
                ws.ping()
                next_ping = time.monotonic() + 10
            if data:
                ws.send(json.dumps(["stdin", data]))
    finally:
        done.set()
        ws.abort()
        reader.join(timeout=2)
    if errors:
        raise errors[0]
    return ended.is_set()


def interactive(connect, retries):
    # Keep polling input during backoff and the blocking WebSocket handshake.
    with terminal_input() as read:
        try:
            failures = 0
            while True:
                if failures:
                    if failures > retries:
                        raise ClientError("Could not restore the Jupyter terminal.")
                    # Local text would overwrite cells in a remote full-screen UI.
                    if not sys.stderr.isatty():
                        print(f"Connection lost. Retrying {failures}/{retries}...", file=sys.stderr)
                    until = time.monotonic() + min(2 ** min(failures - 1, 3), 8)
                    while time.monotonic() < until:
                        data = read()
                        if data == "" or (data and "\x1d" in data):
                            return
                ws = None
                started = None
                try:
                    ws = connect()
                    if failures:
                        # Discard input queued during connection setup.
                        while True:
                            data = read()
                            if data is None:
                                break
                            if not data or "\x1d" in data:
                                return
                        if not sys.stderr.isatty():
                            print("Reconnected to Jupyter terminal.", file=sys.stderr)
                    else:
                        print("Connected to Jupyter shell. Press Ctrl-] to detach.",
                              file=sys.stderr, flush=True)
                    started = time.monotonic()
                    if relay(ws, read):
                        return
                except (WebSocketException, OSError) as exc:
                    if getattr(exc, "status_code", None) in (401, 403, 404):
                        raise ClientError("Terminal unavailable or access denied.") from exc
                finally:
                    if ws is not None:
                        ws.close(timeout=1)
                if started and time.monotonic() - started >= 10:
                    failures = 0
                failures += 1
        finally:
            if sys.stdout.isatty():
                # End synchronized output before leaving the alternate screen.
                # Reset margins, wrapping and attributes without erasing scrollback.
                sys.stdout.buffer.write(
                    b"\x1b[?2026l\x1b[?1049l"
                    b"\x1b[?1000;1002;1003;1004;1005;1006;1015;1016l"
                    b"\x1b[?2004l\x1b[?1l\x1b>\x1b[?6l\x1b[r"
                    b"\x1b[?7h\x1b[0m\x1b[?25h\x1b[2J\x1b[H"
                )
                sys.stdout.buffer.flush()


def command_line(command, nonce):
    # Split each marker in the input so the PTY's input echo cannot match it.
    quoted = shlex.quote(command)
    line = (f"printf '__JS_BEGIN_%s__' {nonce}; "
            f"sh -c {quoted} </dev/null; "
            f"printf '__JS_END_%s_%s__' {nonce} \"$?\"")
    # A canonical PTY input line has a finite buffer. Avoid silently clipping it.
    if len(line.encode("utf-8")) > 3800 or any(c in command for c in "\r\n\0"):
        raise ClientError("Supply one shell command line under the terminal input limit.")
    return line + "\r"


def execute(ws, line, nonce, timeout, max_output):
    start = f"__JS_BEGIN_{nonce}__".encode()
    end = f"__JS_END_{nonce}_".encode()
    end_pattern = re.compile(re.escape(end) + rb"([0-9]{1,3})__")
    deadline = time.monotonic() + timeout
    pending = b""
    started = False
    written = 0

    def emit(data):
        nonlocal written
        remaining = max_output - written
        sys.stdout.buffer.write(data[:remaining])
        sys.stdout.buffer.flush()
        written += min(remaining, len(data))
        if len(data) > remaining:
            raise ClientError(f"Output limit reached ({max_output} bytes).")

    try:
        ws.settimeout(timeout)
        ws.send(json.dumps(["stdin", line]))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            ws.settimeout(remaining)
            frame = ws.recv()
            if not frame:
                break
            kind, *args = json.loads(frame)
            if kind == "disconnect":
                break
            if kind != "stdout":
                continue
            pending += args[0].encode("utf-8")
            if not started:
                _, marker, after = pending.partition(start)
                if not marker:
                    pending = pending[-(len(start) - 1):]
                    continue
                pending, started = after, True
            match = end_pattern.search(pending)
            if match:
                emit(pending[:match.start()])
                return int(match[1])
            # Preserve a possible partial marker across WebSocket messages.
            tail = len(end) + 4
            if len(pending) > tail:
                emit(pending[:-tail])
                pending = pending[-tail:]
    except (TimeoutError, WebSocketTimeoutException):
        if started:
            emit(pending)
        print(f"Remote command timed out after {timeout:g}s.", file=sys.stderr)
        return 124
    except (WebSocketException, OSError) as exc:
        if started:
            emit(pending)
        raise ClientError("Terminal connection was interrupted before an exit code was received; "
                          "the remote command may still be running.") from exc
    if started:
        emit(pending)
    raise ClientError("Jupyter terminal closed before reporting an exit code.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    config = commands.add_parser("config", help="Manage server profiles")
    config.add_argument("operation", nargs="?", choices=["list", "add", "set"])
    config.add_argument("name", nargs="?")
    commands.add_parser("use", help="Select default profile").add_argument("name")
    for action, help_text in [
        ("new", "Create an interactive terminal"),
        ("attach", "Connect to an existing terminal"),
        ("list", "Show terminal IDs and last activity"),
        ("kill", "Terminate a terminal by ID"),
        ("exec", "Run one command in a temporary terminal"),
    ]:
        cmd = commands.add_parser(action, help=help_text,
                                  aliases=["shell"] if action == "new" else [])
        target = cmd.add_mutually_exclusive_group()
        target.add_argument("--profile", help="Use this profile for one invocation")
        if action == "new":
            target.add_argument("url", nargs="?")
        else:
            target.add_argument("--url")
        if action in ("attach", "kill"):
            cmd.add_argument("id")
        if action in ("new", "attach"):
            cmd.add_argument("--retries", type=int, default=6, help="Reconnect attempts (default 6)")
        if action == "exec":
            cmd.add_argument("--timeout", type=float, default=60, help="Seconds (default 60)")
            cmd.add_argument("--max-output", type=int, default=1048576, help="Bytes (default 1 MiB)")
            cmd.add_argument("command")

    cli = sys.argv[1:]
    if not cli or cli[0].startswith(("http://", "https://", "--profile", "--retries")):
        cli.insert(0, "new")
    args = parser.parse_args(cli)
    if args.action == "config":
        if bool(args.name) != (args.operation in ("add", "set")):
            config.error("Use config, config list, config add NAME or config set NAME.")
        configure(args.operation, args.name)
        return 0
    if args.action == "use":
        configure("use", args.name)
        return 0

    server = Server(*credentials(args.url, args.profile))
    if args.action == "list":
        print("ID\tLAST ACTIVITY")
        for item in server.api():
            print(item["name"], item.get("last_activity", "-"), sep="\t")
        return 0
    if args.action == "kill":
        server.api("DELETE", args.id)
        return 0
    if args.action == "exec":
        if not 0 < args.timeout < float("inf") or args.max_output <= 0:
            parser.error("Invalid timeout or output limit.")
        nonce = secrets.token_hex(16)
        line = command_line(args.command, nonce)
        with server.temporary() as ws:
            return execute(ws, line, nonce, args.timeout, args.max_output)

    if args.retries < 0:
        parser.error("--retries must be nonnegative.")
    if os.name == "nt" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("Run interactive mode directly in a Windows Terminal tab.")
    if args.action == "attach":
        name = args.id
        server.api("GET", name)
    else:
        name = server.api("POST")["name"]
    print(f"Terminal {name}. Resume with attach {name} on this server.", file=sys.stderr)
    try:
        interactive(lambda: server.connect(name), args.retries)
    finally:
        if sys.stdout.isatty():
            print(f"Disconnected from terminal {name}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ClientError as exc:
        sys.exit(str(exc))
    except HTTPError as exc:
        sys.exit(f"Jupyter API request failed (HTTP {exc.code}).")
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        # Some exceptions contain the credential-bearing WebSocket URL.
        sys.exit(f"Jupyter shell failed ({type(exc).__name__}).")