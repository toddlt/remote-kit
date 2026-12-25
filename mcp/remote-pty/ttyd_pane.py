"""Human-only login/takeover panel. Never connects to ttyd or MCP."""
from contextlib import suppress
from multiprocessing.connection import Client
import os
from pathlib import Path
import subprocess
import sys
import time

from broker_link import send, receive
from terminal_vt import RESET, TerminalOutput
from viewer import view
from xterm import windows_input


def launch(address, ticket):
    wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
    subprocess.Popen([str(wt), "-w", "0", "split-pane", "-V", "--size", "0.42",
        "--title", "Remote Kit | Ctrl+] handoff", "--suppressApplicationTitle",
        sys.executable, "-E", "-s", "-u", str(Path(__file__).resolve()), address, ticket],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)


def write_terminal(text):
    # TextIOWrapper translates LF to CRLF on Windows. Preserve VT bytes exactly.
    if text:
        sys.stdout.buffer.write(text.encode("utf-8"))
        sys.stdout.buffer.flush()


def pane_size():
    try:
        return tuple(os.get_terminal_size(sys.stdout.fileno()))
    except OSError:
        return None


def interact(conn):
    enabled = True
    interactive = False
    screen = TerminalOutput()
    last_size = None
    next_size = 0
    with windows_input(poll_ms=10, vt_screen=True) as read:
        try:
            while True:
                # Bound each output burst so a continuous stream cannot starve Ctrl+C.
                for _ in range(32):
                    if not conn.poll():
                        break
                    msg = receive(conn)
                    if "viewer" in msg:
                        return msg["viewer"]
                    if "enabled" in msg:
                        enabled = msg["enabled"]
                    if "interactive" in msg:
                        interactive = msg["interactive"]
                    if interactive and "terminal" in msg:
                        write_terminal(screen.feed(msg["terminal"]))
                    if msg.get("display"):
                        print(msg["display"], end="", flush=True)
                if not enabled:
                    time.sleep(.015)
                    continue
                if interactive and time.monotonic() >= next_size:
                    size = pane_size()
                    if size and size != last_size:
                        send(conn, {"size": size})
                        last_size = size
                    next_size = time.monotonic() + .15
                key = read()
                if key == "":
                    return
                if key:
                    send(conn, key)
                    if key == "\x1c":
                        return
                    if key == "\x1d":
                        enabled = False
        finally:
            write_terminal((RESET if interactive else "") + "\x1b[2J\x1b[H")


def main(address, ticket):
    with Client(address, family="AF_PIPE", authkey=bytes.fromhex(ticket)) as conn:
        stream = interact(conn)
    if stream:
        with suppress(OSError):
            wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
            subprocess.Popen([str(wt), "-w", "0", "move-focus", "left"],
                             creationflags=subprocess.CREATE_NO_WINDOW)
        view(*stream)


if __name__ == "__main__":
    with suppress(EOFError, OSError, KeyboardInterrupt):
        main(*sys.argv[1:])
