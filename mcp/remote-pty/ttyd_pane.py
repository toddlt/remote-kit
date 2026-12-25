"""Human-only login/takeover panel. Never connects to ttyd or MCP."""
from contextlib import suppress
from multiprocessing.connection import Client
import os
from pathlib import Path
import subprocess
import sys
import time

from broker_link import send, receive
from viewer import view
from xterm import windows_input


def launch(address, ticket):
    wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
    subprocess.Popen([str(wt), "-w", "0", "split-pane", "-V", "--size", "0.42",
        "--title", "Remote Kit | Terminal", "--suppressApplicationTitle",
        sys.executable, "-E", "-s", "-u", str(Path(__file__).resolve()), address, ticket],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)


def interact(conn):
    enabled = True
    with windows_input() as read:
        while True:
            if conn.poll():
                msg = receive(conn)
                if "viewer" in msg:
                    print("\033[2J\033[H", end="", flush=True)
                    return msg["viewer"]
                if "enabled" in msg:
                    enabled = msg["enabled"]
                print(msg.get("display", ""), end="", flush=True)
                continue
            if enabled:
                key = read()
                if key == "":
                    return
                if key:
                    send(conn, key)
                    if key == "\x1c":
                        return
                    if key == "\x1d":
                        enabled = False
            else:
                time.sleep(.025)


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
