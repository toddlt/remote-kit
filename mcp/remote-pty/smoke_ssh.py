"""Windows loopback OpenSSH/ConPTY test. Add --panes to exercise Windows Terminal."""
import asyncio
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
from unittest.mock import patch

import asyncssh
from winpty import PtyProcess

from session import Session
from ssh_host import bootstrap, human, spawn, verify
from ssh_link import SSHClients, Target, alive, path_for, read_state
import ssh_link

answers = [secrets.token_hex(8), secrets.token_hex(4)]


class Fixture(asyncssh.SSHServer):
    def kbdint_auth_supported(self):
        return True

    def get_kbdint_challenge(self, username, lang, submethods):
        return ("local fixture", "", "", [("First prompt: ", False), ("Second prompt: ", False)])

    def validate_kbdint_response(self, username, responses):
        return responses == answers


async def fixture_shell(process):
    # Deterministic PTY responses only. Never execute incoming text.
    if process.command:
        nonce = re.search(r"[a-f0-9]{32}", process.command)[0]
        process.stdout.write(f"@RK_LOGIN_{nonce}@\r\n@RK_READY_{nonce}@\r\n")
    process.stdout.write("fixture-ready$ ")
    while not process.stdin.at_eof():
        line = await process.stdin.readuntil("\r")
        marker = re.search(r"@RK_B%s@' ([a-f0-9]{24})", line)
        if marker:
            key = marker[1]
            output = "fixture\nlocal\n/tmp\n/dev/pts/0\n" if "hostname" in line else "hello\n"
            process.stdout.write(f"@RK_B{key}@{output}@RK_E{key}:0@".replace("\n", "\r\n"))
    process.exit(0)


def exercise(config):
    original = PtyProcess.spawn
    dest = Target("local-test", "fixture", "local")

    def isolated(argv, **kwargs):
        return original([argv[0], "-F", str(config), *argv[1:]], **kwargs)

    command, marker = bootstrap()
    with patch.object(PtyProcess, "spawn", side_effect=isolated):
        pty = spawn(dest, command)
    seen = []
    inputs = iter(zip(("First prompt:", "Second prompt:"),
                      [answers[0] + "\r", answers[1] + "\r"]))
    step = next(inputs)

    def keyboard():
        nonlocal step
        if step and step[0] in "".join(seen):
            print("matched", step[0], flush=True)
            data = step[1]
            step = next(inputs, None)
            return data
        time.sleep(0.03)

    try:
        deadline = time.monotonic() + 15
        confirmed = []
        assert human(pty, keyboard, lambda: time.monotonic() > deadline, seen.append,
                     marker, lambda: confirmed.append(True)), "login failed"
        assert confirmed == [True]
        assert all(answer not in "".join(seen) for answer in answers)
        s = Session(pty, "local-test")
        assert verify(s, dest)["hostname"] == "fixture"
        result = s.run("echo hello", 3000)
        assert result["output"].strip() == "hello" and result["exit_code"] == 0
        print("PASS")
    finally:
        pty.terminate()


def pane_test(config):
    """Exercise visible Windows Terminal panes against only our isolated local fixture."""
    root = config.parent
    bootstrap = f"import sys\nsys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
    (root / "ssh_host.py").write_text(bootstrap + f"""
import ssh_host
from ssh_link import Target
from winpty import PtyProcess
original = PtyProcess.spawn
def local(argv, **kw):
    return original([argv[0], "-F", {str(config)!r}, *argv[1:]], **kw)
PtyProcess.spawn = local
ssh_host.target = lambda name: Target("local-test", "fixture", "local")
verify = ssh_host.verify
def fail_once(session, dest):
    verify(session, dest)
    ssh_host.verify = verify
    raise ssh_host.ProbeError("Local test: retry verification")
ssh_host.verify = fail_once
ssh_host.run(*sys.argv[1:])
""", encoding="utf-8")
    # Never forward user keystrokes to the test endpoint.
    (root / "ssh_pane.py").write_text(bootstrap + f"""
from contextlib import contextmanager
import os
from pathlib import Path
import time
import ssh_pane
Path(__file__).with_suffix(".pid").write_text(str(os.getpid()))
ssh_pane.__file__ = __file__
poll = ssh_pane.Frames.poll
steps = iter(zip(("First prompt:", "Second prompt:", "HANDOFF PAUSED"),
                 [{answers[0]!r} + chr(13), {answers[1]!r} + chr(13), chr(29)]))
step = next(steps)
seen = ""
def capture(self):
    global seen
    frame = poll(self)
    if frame:
        seen += frame.get("display", "")
    return frame
ssh_pane.Frames.poll = capture
@contextmanager
def fixture_input():
    def read():
        global step
        time.sleep(.04)
        if step and step[0] in seen:
            if step[0] == "HANDOFF PAUSED":
                time.sleep(1)
            value = step[1]
            step = next(steps, None)
            return value
    yield read
ssh_pane.windows_input = fixture_input
ssh_pane.main(*sys.argv[1:])
""", encoding="utf-8")

    clients = SSHClients()
    sid = None
    try:
        with patch.object(ssh_link, "__file__", str(root / "ssh_link.py")):
            info = clients.open(name="local-test", policy="persistent")
        sid = info["session_id"]

        def wait_for(predicate, timeout):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if predicate():
                    return
                time.sleep(0.2)
            raise TimeoutError("Host did not reach expected state")

        def check_command():
            result = clients.call(sid, "run", text="echo hello", wait=3000, limit=512)
            assert result["output"].strip() == "hello" and result["exit_code"] == 0

        host_pid = read_state(sid)["pid"]
        wait_for(lambda: clients.call(sid, "status").get("reason") == "Local test: retry verification", 20)
        wait_for(lambda: clients.call(sid, "status")["status"] == "idle", 20)
        print("PASS: handoff retried on the original SSH connection", flush=True)
        pane_pid = int((root / "ssh_pane.pid").read_text())
        assert pane_pid != host_pid and alive(pane_pid)
        check_command()
        print("Connected. Waiting for idle pane expiry...", flush=True)
        wait_for(lambda: not clients.call(sid, "status")["observing"], 40)
        wait_for(lambda: not alive(pane_pid), 6)
        assert alive(host_pid)
        check_command()
        clients.call(sid, "disconnect")
        clients.open(sid=sid)
        assert clients.call(sid, "observe", enabled=True)["observing"]
        check_command()
        time.sleep(1)
        assert not clients.call(sid, "observe", enabled=False)["observing"]
        check_command()
        assert read_state(sid)["pid"] == host_pid
        print("PASS: pane expired, background command, resume, reopen, stop, command")
    finally:
        try:
            if sid:
                clients.call(sid, "close")
                wait_for(lambda: not path_for(sid).exists(), 6)
        finally:
            clients.shutdown()


async def main():
    key = asyncssh.generate_private_key("ssh-ed25519")
    async with asyncssh.listen("127.0.0.1", 0, server_factory=Fixture, server_host_keys=[key],
                               process_factory=fixture_shell, line_editor=False) as server:
        with tempfile.TemporaryDirectory() as tmp:
            port = server.get_port()
            hosts = Path(tmp) / "known_hosts"
            hosts.write_text(f"[127.0.0.1]:{port} " + key.export_public_key().decode("ascii"))
            config = Path(tmp) / "config"
            config.write_text(f"Host local-test\n  HostName 127.0.0.1\n  Port {port}\n"
                              f'  UserKnownHostsFile "{hosts.as_posix()}"\n  StrictHostKeyChecking yes\n'
                              "  PreferredAuthentications keyboard-interactive\n  User local\n")
            await asyncio.to_thread(exercise, config)
            if "--panes" in sys.argv:
                await asyncio.to_thread(pane_test, config)


if __name__ == "__main__":
    asyncio.run(main())
