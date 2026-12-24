"""Windows loopback OpenSSH/ConPTY test. Add --panes to exercise Windows Terminal."""
import asyncio
from pathlib import Path
import re
import os
import subprocess
import secrets
import sys
import tempfile
import time
from unittest.mock import patch

import asyncssh
from winpty import PtyProcess

from session import Session
from ssh_host import ShellGate, LocalPTY, bootstrap, human, spawn, verify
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


BASH = r"C:\Program Files\Git\bin\bash.exe"


USER = subprocess.check_output([BASH, "--noprofile", "--norc", "-c", "whoami"], text=True).strip()


async def fixture_shell(process, shell_only=False, case=0):
    # Only run a locally constructed fixture command. Match the complete SSH
    # exec request and restrict all input to this isolated test client.
    assert process.get_terminal_type()
    if process.command is None:
        # A shell-only gateway allocates a PTY only for SSH shell requests.
        width = (160, 80, 100, 120)[case % 4]
        prompt = f"(env_py312_gpu_build) {USER}@compute-worker-node-001:~# "
        if case % 4 == 2:
            prompt = r"\[\e[32m\]" + prompt + r"\[\e[0m\]"
        if case % 4 == 3:
            prompt = f"[{USER}@worker dir]$ "
        if case:
            process.stdout.write("Welcome to test Linux\r\n" + "login banner\r\n" * 24)
            await asyncio.sleep(.06)
        shell = LocalPTY(PtyProcess.spawn(
            [BASH, "--noprofile", "--norc", "-i"], dimensions=(40, width),
            env=dict(os.environ, PS1=prompt, INPUTRC="/dev/null")))
    else:
        nonce = re.search(r"[a-f0-9]{32}", process.command or "")
        assert nonce and process.get_terminal_type()
        with patch("ssh_host.secrets.token_hex", return_value=nonce[0]):
            expected, _ = bootstrap()
        assert process.command == expected, "OpenSSH altered the bootstrap command"
        if shell_only:
            # Reproduce a gateway accepting PTY requests but using pipes for exec.
            result = await asyncio.to_thread(
                subprocess.run, [BASH, "--noprofile", "--norc", "-c", expected],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=5)
            assert result.returncode == 1 and b"@RK_NOTTY_" in result.stdout
            process.stdout.write(result.stdout.decode())
            process.exit(1)
            return
        command = expected.replace("/etc/profile", "/dev/null").replace(
            "~/.bash_profile ~/.bash_login ~/.profile", "/dev/null").replace(
            "unset __rk_file", "PROMPT_COMMAND=:; unset __rk_file")
        shell = LocalPTY(PtyProcess.spawn(
            [BASH, "--noprofile", "--norc", "-c", command], dimensions=(40, 160)))

    async def output():
        while True:
            block = await asyncio.to_thread(shell.buffer.get)
            if block is None:
                return
            size = (4096, 37, 11, 71, 19)[case % 5]
            for offset in range(0, len(block), size):
                process.stdout.write(block[offset:offset+size])
                if case:
                    await asyncio.sleep(.001)

    task = asyncio.create_task(output())
    try:
        while data := await process.stdin.read(4096):
            if case:
                assert "\x05" not in data and "\x15" not in data
                for offset in range(0, len(data), 47):
                    shell.send(data[offset:offset+47])
                    await asyncio.sleep(.002)
            else:
                shell.send(data)
    finally:
        shell.terminate()
        task.cancel()
        process.exit(0)


def exercise(config, gateway=False, expect_failure=False, case=0):
    original = PtyProcess.spawn
    dest = Target("local-test")
    gate = ShellGate(dest) if gateway else None

    def isolated(argv, **kwargs):
        return original([argv[0], "-F", str(config), *argv[1:]], **kwargs)

    command, marker = (None, None) if gate else bootstrap()
    with patch.object(PtyProcess, "spawn", side_effect=isolated):
        pty = spawn(dest, command, gate.marker if gate else None)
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
        if expect_failure:
            errors = []
            assert not human(pty, keyboard, lambda: bool(errors) or time.monotonic() > deadline,
                             seen.append, marker, stalled=errors.append)
            assert errors and "no interactive TTY" in errors[0]
            print("PASS: reproduced exec without TTY on gateway", flush=True)
            return
        assert human(pty, keyboard, lambda: time.monotonic() > deadline, seen.append,
                     marker, lambda: confirmed.append(True), gate=gate), "login failed"
        assert confirmed == [True]
        assert all(answer not in "".join(seen) for answer in answers)
        s = Session(pty, "local-test")
        info = verify(s, dest)
        assert info["tty"] and info["user"] == USER
        result = s.run("echo hello", 3000)
        assert result["output"].strip() == "hello" and result["exit_code"] == 0
        if case:
            cases = [("export RK_TEST_VAR=kept", "", 0),
                     ('echo "$RK_TEST_VAR"', "kept", 0), ("false", "", 1),
                     ("echo first\necho second", "first\nsecond", 0),
                     ("printf 'without-newline'", "without-newline", 0),
                     ("printf '%s\\n' user@host", "user@host", 0)]
            for command, expected, code in cases:
                result = s.run(command, 6000)
                from viewer import clean
                value = "\n".join(filter(None, clean(result["output"]).strip().splitlines()))
                assert result["exit_code"] == code and value == expected, (
                    case, command, result["status"], result["exit_code"], len(value), bool(s.begin))
            print(f"PASS case {case}: verified + 7 commands", flush=True)
            return
        print("shell" if gate else "exec", "PASS: OpenSSH -> interactive Bash -> verification -> command")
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
ssh_host.target = lambda name: Target("local-test")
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
steps = iter(zip(("First prompt:", "Second prompt:"),
                 [{answers[0]!r} + chr(13), {answers[1]!r} + chr(13)]))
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
        wait_for(lambda: clients.call(sid, "status")["status"] == "idle", 20)
        print("PASS: automatic handoff without a hotkey", flush=True)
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
    shell_only = False
    case = 0
    async def serve(process):
        await fixture_shell(process, shell_only, case)

    async with asyncssh.listen("127.0.0.1", 0, server_factory=Fixture, server_host_keys=[key],
                               process_factory=serve, line_editor=False) as server:
        with tempfile.TemporaryDirectory() as tmp:
            port = server.get_port()
            hosts = Path(tmp) / "known_hosts"
            hosts.write_text(f"[127.0.0.1]:{port} " + key.export_public_key().decode("ascii"))
            config = Path(tmp) / "config"
            config.write_text(f"Host local-test\n  HostName 127.0.0.1\n  Port {port}\n"
                              f'  UserKnownHostsFile "{hosts.as_posix()}"\n  StrictHostKeyChecking yes\n'
                              "  PreferredAuthentications keyboard-interactive\n  User local\n")
            await asyncio.to_thread(exercise, config)
            shell_only = True
            await asyncio.to_thread(exercise, config, False, True)
            await asyncio.to_thread(exercise, config, True)
            if "--loop" in sys.argv:
                for case in range(1, int(sys.argv[sys.argv.index("--loop") + 1]) + 1):
                    print(f"Starting case {case}", flush=True)
                    await asyncio.to_thread(exercise, config, True, False, case)
                case = 0
            if "--panes" in sys.argv:
                await asyncio.to_thread(pane_test, config)


if __name__ == "__main__":
    asyncio.run(main())
