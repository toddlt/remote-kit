"""Windows local-only OpenSSH/ConPTY test. uv run --with asyncssh python smoke_ssh.py"""
import asyncio
from pathlib import Path
import re
import secrets
import tempfile
import time
from unittest.mock import patch

import asyncssh
from winpty import PtyProcess

from session import Session
from ssh_host import human, spawn, verify
from ssh_link import Target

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
    process.stdout.write("fixture-ready$ ")
    while not process.stdin.at_eof():
        line = await process.stdin.readuntil("\r")
        marker = re.search(r"036B%s\\037' ([a-f0-9]{24})", line)
        if marker:
            key = marker[1]
            output = "fixture\nlocal\n/tmp\n/dev/pts/0\n" if "hostname" in line else "hello\n"
            process.stdout.write(f"\x1eB{key}\x1f{output}\x1eE{key}:0\x1f".replace("\n", "\r\n"))
    process.exit(0)


def exercise(config):
    original = PtyProcess.spawn
    dest = Target("local-test", "fixture", "local")

    def isolated(argv, **kwargs):
        return original([argv[0], "-F", str(config), *argv[1:]], **kwargs)

    with patch.object(PtyProcess, "spawn", side_effect=isolated):
        pty = spawn(dest)
    seen = []
    inputs = iter(zip(("First prompt:", "Second prompt:", "fixture-ready$"),
                      [answers[0] + "\r", answers[1] + "\r", "\x1d"]))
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
        assert human(pty, keyboard, lambda: time.monotonic() > deadline, seen.append), "login failed"
        assert all(answer not in "".join(seen) for answer in answers)
        s = Session(pty, "local-test")
        assert verify(s, dest)["hostname"] == "fixture"
        result = s.run("echo hello", 3000)
        assert result["output"].strip() == "hello" and result["exit_code"] == 0
        print("PASS")
    finally:
        pty.terminate()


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


if __name__ == "__main__":
    asyncio.run(main())
