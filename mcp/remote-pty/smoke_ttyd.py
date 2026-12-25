"""Real local ttyd + OpenSSH loopback. --panes also tests Windows Terminal."""
import asyncio
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from unittest.mock import patch

import asyncssh
from winpty import PtyProcess  # Git Bash test server only

import broker_link
from broker_link import Brokers, BrokerError, Target

answers = [secrets.token_hex(8), secrets.token_hex(4)]


class Fixture(asyncssh.SSHServer):
    def kbdint_auth_supported(self):
        return True

    def get_kbdint_challenge(self, username, lang, submethods):
        return ("local fixture", "", "", [("First prompt: ", False), ("Second prompt: ", False)])

    def validate_kbdint_response(self, username, responses):
        return responses == answers


BASH = r"C:\Program Files\Git\bin\bash.exe"


sizes = []


async def shell(process):
    assert process.get_terminal_type() and not process.command
    proc = PtyProcess.spawn([BASH, "--noprofile", "--norc", "-i"], dimensions=(40,160),
        env=dict(os.environ, PS1="(test_env) user@local-test:~$ ", INPUTRC="/dev/null", TERM="xterm-256color"))

    proc.write(r""" bind '"\e[3~": delete-char'""" + "\r")
    if "--readonly" in sys.argv:
        proc.write(" PROMPT_COMMAND=':'; readonly PROMPT_COMMAND; printf 'HOOK%s\\n' OK\r")
        pending = ""
        while "HOOKOK" not in pending:
            pending += await asyncio.wait_for(asyncio.to_thread(proc.read, 32768), 5)
        # Preserve any prompt which arrived in the same PTY read.
        process.stdout.write(pending.partition("HOOKOK")[2])

    async def forward():
        try:
            while block := await asyncio.to_thread(proc.read, 32768):
                # The target simulates Linux, not a second Windows keyboard encoder.
                process.stdout.write(block.replace("\x1b[?9001h", ""))
        except (EOFError, OSError):
            pass

    task = asyncio.create_task(forward())
    try:
        while True:
            try:
                data = await process.stdin.read(4096)
            except asyncssh.TerminalSizeChanged as resize:
                sizes.append((resize.width, resize.height))
                proc.setwinsize(resize.height, resize.width)
                continue
            if not data:
                break
            proc.write(data)
    finally:
        proc.close(force=True)
        task.cancel()


async def resume_stdio(root, sid, expected):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    fixture = root / "mcp_fixture.py"
    fixture.write_text(f"""import sys
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from pathlib import Path
import server, broker_link
broker_link.folder = lambda: Path({str(root)!r})
server.mcp.run(transport="stdio")
""", encoding="utf-8")
    params = StdioServerParameters(command=sys.executable, args=[str(fixture)])
    async with stdio_client(params) as io, ClientSession(*io) as c:
        await c.initialize()
        info = (await c.call_tool("ttyd_resume", {"session_id":sid})).structuredContent
        assert info["profile"] == "ttyd:local-test" and info["status"] == "idle"
        result = await c.call_tool("exec_command", dict(session_id=sid, profile=info["profile"],
            command="echo $$ $FROM_AGENT $FROM_PANEL", yield_time_ms=4000))
        assert result.structuredContent["output"].strip() == expected


def exercise(config):
    root = config.parent
    panes = "--panes" in sys.argv
    prefix = f"import sys\nsys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
    (root / "broker.py").write_text(prefix + f"""
from pathlib import Path
import subprocess, broker, broker_link, ttyd_pane
broker_link.folder = lambda: Path({str(root)!r})
broker.target = lambda name: broker_link.Target(("ssh","local-test"))
original = broker.TtydPTY
broker.TtydPTY = lambda args: original([args[0],"-F",{str(config)!r},*args[1:]])
ttyd_pane.__file__ = str(Path(__file__).with_name("ttyd_pane.py"))
if not {panes!r}:
    def hidden(address,ticket):
        subprocess.Popen([sys.executable,ttyd_pane.__file__,address,ticket],
                          creationflags=subprocess.CREATE_NO_WINDOW)
    broker.launch = hidden
broker.run(*sys.argv[1:])
""", encoding="utf-8")
    (root / "ttyd_pane.py").write_text(prefix + f"""
import ttyd_pane, time, contextlib, os
from pathlib import Path
flag = Path(__file__).with_suffix(".second")
steps = [("First prompt:",{answers[0]!r}+chr(13)),("Second prompt:",{answers[1]!r}+chr(13))]
if flag.exists():
    steps = [("HUMAN CONTROL",chr(12)),
             ("HUMAN CONTROL","export FROM_PANEL=verifieX"),
             ("verifieX",chr(127)+"dZ"),
             ("dZ",chr(27)+"[D"+chr(27)+"[3~; echo PANEL"+chr(39)+chr(39)+"_OK"+chr(13)),
             ("PANEL_OK",chr(29))]
flag.touch()
seen = ""
def receive(conn):
    global seen
    msg = original(conn)
    seen += msg.get("display","") + msg.get("terminal","")
    return msg
original = ttyd_pane.receive
ttyd_pane.receive = receive
@contextlib.contextmanager
def fixture_input(**kwargs):
    def read():
        time.sleep(.025)
        if steps and steps[0][0] in seen:
            time.sleep(.35)
            return steps.pop(0)[1]
    if {panes!r}:
        with original_input(**kwargs):
            yield read
    else:
        yield read
original_input = ttyd_pane.windows_input
ttyd_pane.windows_input = fixture_input
if not {panes!r}:
    from viewer import show
    ttyd_pane.view = show
    ttyd_pane.pane_size = lambda: (78,24)
    def rendered(text):
        if chr(27)+"[2J" in text and "PANEL_OK" not in seen:
            flag.with_suffix(".clear").touch()
    ttyd_pane.write_terminal = rendered
ttyd_pane.main(*sys.argv[1:])
""", encoding="utf-8")
    clients = Brokers()
    sid = None

    def call(op, **kw):
        return clients.call(sid, op, "ttyd:local-test", **kw)

    def wait():
        end = time.monotonic()+14
        while time.monotonic()<end:
            status = call("status")
            if status["status"] == "idle":
                assert status["observing"]
                return status
            assert status["status"] not in ("failed","paused"), status.get("reason")
            time.sleep(.15)
        raise TimeoutError(status["status"])

    def command(cmd):
        result = call("run", text=cmd, wait=4000, limit=4096)
        assert result["exit_code"] == 0, result["status"]
        return result["output"].strip()

    def denied():
        try:
            command("echo wrong-owner")
        except BrokerError:
            return
        raise AssertionError("Agent input was accepted during human control")

    with patch.object(broker_link,"__file__",str(root/"broker_link.py")), \
            patch.object(broker_link,"folder",return_value=root), \
            patch.object(broker_link,"target",return_value=Target(("ssh","local-test"),handoff="auto")):
        try:
            sid = clients.open(name="local-test",policy="persistent")["session_id"]
            denied()
            first = wait()
            pid = command("export FROM_AGENT=verified; echo $$")
            assert pid.isdigit()
            assert command("echo first\necho next").split() == ["first", "next"]
            assert call("run", text="false",wait=4000,limit=4096)["exit_code"] == 1
            assert call("run", text="read value; echo got-$value", wait=500, limit=4096)["status"] == "running"
            try:
                call("takeover")
            except BrokerError:
                pass
            else:
                raise AssertionError("Busy takeover accepted")
            assert "got-test" in call("write",text="test\r",wait=4000,limit=4096)["output"]
            assert call("run", text="sleep 10", wait=600, limit=4096)["status"] == "running"
            assert call("write", text="\x03", wait=4000, limit=4096)["exit_code"] == 130
            assert command("echo $$") == pid
            print("PASS automatic login and agent command", flush=True)
            if panes:
                assert call("observe",enabled=True,extra=True)["viewers"] == 2
                assert command("echo two-viewers") == "two-viewers"
            assert call("takeover")["status"] == "human"
            denied()
            assert wait()["tty"] == first["tty"]
            if not panes:
                assert (78, 24) in sizes and sizes[-1] == (160, 40), sizes
                assert (root / "ttyd_pane.clear").exists(), "no erase-screen received"
            print("PASS pane dimensions", sizes, flush=True)
            expected = f"{pid} verified verified"
            assert command("echo $$ $FROM_AGENT $FROM_PANEL") == expected
            print("PASS exclusive human takeover and return to same Bash", flush=True)
            call("disconnect")
            asyncio.run(resume_stdio(root, sid, expected))
            clients.open(sid=sid)
            assert command("echo $$ $FROM_AGENT $FROM_PANEL") == expected
            clients.shutdown()
            clients = Brokers()
            clients.open(sid=sid)
            assert command("echo $$ $FROM_AGENT $FROM_PANEL") == expected
            print("PASS detach and broker recovery", flush=True)
        finally:
            if sid:
                try:
                    call("close")
                finally:
                    clients.shutdown()
                    for _ in range(60):
                        if not broker_link.path_for(sid).exists():
                            break
                        time.sleep(.1)


async def main():
    key = asyncssh.generate_private_key("ssh-ed25519")
    async with asyncssh.listen("127.0.0.1", 0, server_factory=Fixture, server_host_keys=[key],
                               process_factory=shell, line_editor=False) as server:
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
