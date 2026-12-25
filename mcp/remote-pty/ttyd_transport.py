"""One local ttyd child and exactly one upstream WebSocket per PTY."""
import base64
import codecs
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import time

import websocket


def executable():
    found = shutil.which("ttyd.exe")
    if found:
        return found
    link = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WinGet/Links/ttyd.exe"
    if not link.is_file():
        raise FileNotFoundError("Install ttyd first")
    return str(link)


class TtydPTY:
    printable_frames = True

    def __init__(self, command):
        self.name = "ttyd"
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.ws = None
        self.size = (160, 40)
        with socket.socket() as local:
            local.bind(("127.0.0.1", 0))
            port = local.getsockname()[1]
        credential = "rk:" + secrets.token_hex(32)
        token = base64.b64encode(credential.encode()).decode()
        args = [executable(), "-W", "-O", "-o", "-m", "1", "-c", credential,
                "-i", "127.0.0.1", "-p", str(port), "-w", str(Path.home()), "--", *command]
        env = dict(os.environ, SSH_ASKPASS_REQUIRE="never")
        for key in ("JUPYTER_URL", "JUPYTER_TOKEN"):
            env.pop(key, None)
        self.child = subprocess.Popen(args, cwd=Path.home(), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + 6
            while True:
                if self.child.poll() is not None:
                    raise RuntimeError("Local ttyd exited")
                try:
                    self.ws = websocket.create_connection(
                        f"ws://127.0.0.1:{port}/ws", subprotocols=["tty"], timeout=3,
                        http_no_proxy=["127.0.0.1"], redirect_limit=0,
                        header=["Authorization: Basic " + token])
                    break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)
            self.ws.send_binary(json.dumps(dict(AuthToken=token, columns=self.size[0], rows=self.size[1])).encode())
            self.ws.settimeout(None)
        except Exception:
            self.terminate()
            raise

    def read(self):
        while True:
            data = self.ws.recv()
            if not data:
                raise EOFError
            if data[:1] == b"0":
                text = self.decoder.decode(data[1:])
                if text:
                    return text

    def send(self, text):
        self.ws.send_binary(b"0" + text.encode())

    def resize(self, columns, rows):
        if not (type(columns) is int and type(rows) is int and
                2 <= columns <= 1000 and 2 <= rows <= 500):
            return
        if (columns, rows) != self.size:
            payload = json.dumps(dict(columns=columns, rows=rows)).encode()
            self.ws.send_binary(b"1" + payload)
            self.size = (columns, rows)

    def ping(self):
        self.ws.ping()

    def detach(self):
        self.terminate()

    def terminate(self):
        if self.ws:
            self.ws.shutdown()
        try:
            self.child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait(timeout=3)
