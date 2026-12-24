"""Read-only local viewer. No Jupyter credentials, shell access or input forwarding."""
import datetime
import json
import os
import re
import select
import socket
import sys
import time


def clean(value):
    # Strip terminal actions including cursor motion, clipboard changes and OSC links.
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\a\x1b]*(?:\a|\x1b\\))", "", value)
    return "".join(ch for ch in text.replace("\r\n", "\n").replace("\r", "\n")
                   if ch.isprintable() or ch in "\n\t")


def quit_pressed():
    if os.name == "nt" and sys.stdin.isatty() and sys.stdout.isatty():
        import msvcrt
        return msvcrt.kbhit() and msvcrt.getwch() in ("q", "Q", "\x1b")
    return False


def show(port, ticket):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(ticket.encode("ascii"))
        pending = b""
        while not quit_pressed():
            if not select.select([conn], [], [], 0.1)[0]:
                continue
            block = conn.recv(65536)
            if not block:
                break
            pending += block
            *lines, pending = pending.split(b"\n")
            for line in lines:
                event = json.loads(line)
                if event is None:
                    continue
                if isinstance(event, dict):
                    print("\033[96m  REMOTE PTY    /    READ ONLY\033[0m    [q] Close")
                    for key, val in event.items():
                        print(f"  {clean(key):<10} {clean(val)}")
                    print("  " + "─" * 36)
                    continue
                kind, raw, dropped, stamp = event
                now = datetime.datetime.fromtimestamp(stamp).strftime("%H:%M:%S")
                text = clean(raw)
                if dropped:
                    print(f"\n[skipped {dropped} characters]")
                if kind == "command":
                    print(f"\n\033[96m{now}  $ {text}\033[0m")
                elif kind == "output":
                    print(text, end="")
                elif kind == "exit":
                    color = 92 if text.startswith("0 ") else 93
                    print(f"\n\033[{color}m{now}  exit {text}\033[0m")
                elif kind == "end":
                    return
                else:
                    print(f"\n{now}  {text}")
            sys.stdout.flush()
    return False


if __name__ == "__main__":
    if os.name == "nt" and sys.stdout.isatty():
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32")
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(1))
        mode = wintypes.DWORD()
        if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel.SetConsoleMode(handle, mode.value | 4)
    try:
        if show(int(sys.argv[1]), sys.argv[2]) is not False:
            print("\n  Stream ended  ·  [q] Close  ·  auto-close in 30s")
            if sys.stdin.isatty() and sys.stdout.isatty():
                for _ in range(300):
                    if quit_pressed():
                        break
                    time.sleep(0.1)
    except (OSError, ValueError, KeyboardInterrupt):
        pass
