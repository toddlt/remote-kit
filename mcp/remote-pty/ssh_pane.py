"""Disposable Windows Terminal login UI. The SSH host has no console of its own."""
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from viewer import view
from xterm import windows_input


def send_frame(stream, data):
    """Only used on anonymous pipes inherited by the child, never the MCP stdio."""
    payload = (json.dumps(data, ensure_ascii=True) + "\n").encode("ascii")
    while payload:
        n = stream.write(payload)
        if not n:
            raise BrokenPipeError
        payload = payload[n:]
    stream.flush()


class Frames:
    def __init__(self, stream):
        import msvcrt
        self.handle = msvcrt.get_osfhandle(stream.fileno())
        self.pending = b""

    def poll(self):
        import win32file
        import win32pipe
        import pywintypes
        try:
            if b"\n" not in self.pending:
                _, available, _ = win32pipe.PeekNamedPipe(self.handle, 0)
                if not available:
                    return None
                _, chunk = win32file.ReadFile(self.handle, min(available, 65536))
                self.pending += chunk
                if len(self.pending) > 1_000_000:
                    raise ValueError("Oversized login frame")
                if b"\n" not in self.pending:
                    return None
            line, self.pending = self.pending.split(b"\n", 1)
            return json.loads(line)
        except pywintypes.error as exc:
            raise EOFError from exc

    def read_key(self):
        try:
            key = self.poll()
        except EOFError:
            return ""
        if key is None:
            time.sleep(0.025)
        return key


def start_host(sid, name, policy, handoff):
    # Do not inherit WT's console or use a console-bound ssh.exe. Only these two
    # anonymous pipes cross the UI boundary, and only during authentication.
    return subprocess.Popen(
        [sys.executable, "-E", "-s", "-u", str(Path(__file__).with_name("ssh_host.py").resolve()),
         sid, name, policy, handoff],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def login(child):
    frames = Frames(child.stdout)
    submitted = False
    with windows_input() as read:
        while True:
            message = frames.poll()
            if message is not None:
                if "viewer" in message:
                    print("\033[2J\033[H", end="", flush=True)
                    return message["viewer"]
                if message.get("retry"):
                    submitted = False
                if message.get("verifying"):
                    submitted = True
                print(message["display"], end="", flush=True)
                continue
            if submitted:
                time.sleep(0.025)
                continue
            key = read()
            if key:
                send_frame(child.stdin, key)
                if key == "\x1c":
                    return None
                if key == "\x1d":
                    submitted = True
            elif key == "":
                return None


def main(sid, name, policy, handoff):
    child = start_host(sid, name, policy, handoff)
    try:
        stream = login(child)
    finally:
        # Do not wait for or terminate the independent host on pane exit.
        child.stdin.close()
        child.stdout.close()
    if stream:
        with suppress(OSError):
            wt = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WindowsApps/wt.exe"
            subprocess.Popen([str(wt), "-w", "0", "move-focus", "left"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        view(*stream)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (EOFError, OSError, ValueError, KeyboardInterrupt):
        print("\nSSH login ended. Check ssh_list before reconnecting.")
        time.sleep(12)
