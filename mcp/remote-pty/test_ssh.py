from multiprocessing.connection import Listener
from pathlib import Path
import os
from queue import Queue
import secrets
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from filelock import Timeout
from session import Session
from ssh_host import ShellGate, Host, LocalPTY, ProbeError, bootstrap, human, verify
from ssh_link import SSHClients, SSHError, Target, path_for, pipe, publish, target
from test_observer import EchoPTY


class SSHTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.sid = "ssh-" + secrets.token_hex(16)
        self.clients = SSHClients()
        self.addCleanup(self.clients.shutdown)

    def test_config(self):
        self.assertEqual(target("alice@dev").host, "alice@dev")
        for name in ("-oProxyCommand=x", "a;hi", "host\nwhoami", "host:22", "a b"):
            with self.assertRaises(SSHError):
                target(name)
        path = self.root / ".remote-kit/config.toml"
        path.parent.mkdir()
        path.write_text('[connections.lab]\ntype="ssh"\nhost="dev"\nexpected_user="user"\n')
        self.assertEqual(target("lab"), Target("dev", expected_user="user"))
        path.write_text('[connections.lab]\ntype="ssh"\nhost="dev"\npassword="invalid"\n')
        with self.assertRaises(SSHError):
            target("lab")

    @unittest.skipUnless(sys.platform == "win32" and Path(
        r"C:\Program Files\Git\bin\bash.exe").is_file(), "Requires Windows Git Bash")
    def test_real_bash_handoff_with_stray_brace(self):
        from winpty import PtyProcess
        pty = LocalPTY(PtyProcess.spawn(
            [r"C:\Program Files\Git\bin\bash.exe", "--noprofile", "--norc", "-i"],
            env=dict(os.environ, PS1="test-ready$ ", INPUTRC="/dev/null"), dimensions=(40, 160)))
        self.addCleanup(pty.terminate)
        deadline = time.monotonic() + 5
        prompt = ""
        while "test-ready$ " not in prompt:
            prompt += pty.buffer.get(timeout=max(0.1, deadline - time.monotonic()))
            self.assertLess(time.monotonic(), deadline)
        pty.send("}")
        s = Session(pty, "fixture")
        self.assertTrue(verify(s, Target("fixture"), manual=True)["tty"])
        self.assertEqual(s.run("false", 3000)["exit_code"], 1)
        self.assertEqual(s.run("echo user@host", 3000)["output"].strip(), "user@host")

    def test_auto_shell_only_after_local_auth_and_prompt(self):
        gate = ShellGate(Target("arbitrary-alias"))
        confirmed = Mock()
        for text in ("root@host:~# ", "Password: ", "OTP: ", "RK_AUTH_0000"):
            gate.feed(text, confirmed)
            self.assertIsNone(gate.match_at)
        confirmed.assert_not_called()
        self.assertEqual(gate.tail, "")
        self.assertEqual(gate.feed("\n" + gate.marker[:9], confirmed), "\n")
        self.assertEqual(gate.feed(gate.marker[9:] + "\r\n", confirmed), "\r\n")
        confirmed.assert_called_once()
        for text in ("# ", "$ ", "Choose asset: ", "Password: ", "user@box:~$ echo hello"):
            gate.feed("\n" + text, confirmed)
            self.assertIsNone(gate.match_at)
        for text in ("(env) root@server-2:~# ", "[alice@node work]$ ",
                     "\033[32mbob@node\033[0m:/work$ "):
            gate.feed("\r\n" + text, confirmed)
            self.assertIsNotNone(gate.match_at)
            gate.typed()
            self.assertIsNone(gate.match_at)

    def test_shell_gate_no_probe_during_menu_or_typing(self):
        gate = ShellGate(Target("other"))
        pty = Mock(buffer=Queue())
        pty.buffer.put(gate.marker + "\nroot@host:~# ")
        pty.buffer.put("\nSelect a machine: ")
        keys = iter([None, "\x1c"])
        self.assertFalse(human(pty, lambda: next(keys), lambda: False, Mock(), gate=gate))
        pty.send.assert_not_called()

    def test_input(self):
        pty = Mock(buffer=Queue())
        pty.buffer.put("prompt")
        seen = []
        keys = iter(["synthetic\r", "\x1d"])
        self.assertTrue(human(pty, lambda: next(keys), lambda: False, seen.append))
        pty.send.assert_called_once_with("synthetic\r")
        self.assertEqual(seen, ["prompt"])
        self.assertFalse(human(pty, lambda: "\x1c", lambda: False, seen.append))

    def test_auto_requires_fresh_marker(self):
        command, ready = bootstrap()
        self.assertNotIn(ready, command)
        login = ready.replace("READY", "LOGIN")
        pty = Mock(buffer=Queue())
        confirmed = Mock()
        for text in ("Password: ", "OTP: ", "root@host:~# ", command, login[:6], login[6:]):
            pty.buffer.put(text)
        def read():
            confirmed.assert_called_once()
            pty.send.assert_not_called()
            pty.buffer.put(ready[:8])
            pty.buffer.put(ready[8:])
        self.assertTrue(human(pty, read, lambda: False, Mock(), ready, confirmed))
        pty.send.assert_not_called()

    def test_late_ready_after_stall(self):
        _, ready = bootstrap()
        pty = Mock(buffer=Queue())
        pty.buffer.put(ready.replace("READY", "LOGIN"))
        stalled = Mock(side_effect=lambda reason: pty.buffer.put(ready))
        with patch("ssh_host.time.monotonic", side_effect=[0, 0, 0, 13, 13]):
            self.assertTrue(human(pty, lambda: None, lambda: False, Mock(), ready, Mock(), stalled))
        stalled.assert_called_once()
        pty.send.assert_not_called()

    def test_no_tty_blocks_handoff(self):
        _, ready = bootstrap()
        pty = Mock(buffer=Queue())
        error = ready.replace("READY", "NOTTY")
        pty.buffer.put(error[:7])
        pty.buffer.put(error[7:] + ready)
        stalled = Mock()
        keys = iter(["\x1d", "\x1c"])
        self.assertFalse(human(pty, lambda: next(keys), lambda: False, Mock(), ready, Mock(), stalled))
        self.assertIn("TTY", stalled.call_args.args[0])
        pty.send.assert_not_called()

    def test_connect_waits_for_result_or_stops_on_problem(self):
        import server
        for final in ("idle", "handoff_required", "handoff_paused"):
            with patch.object(server, "ssh") as ssh, patch("server.time.sleep"):
                ssh.open.return_value = dict(status="waiting_auth", session_id=self.sid)
                ssh.call.side_effect = [dict(status="authenticated"), dict(status=final)]
                self.assertEqual(server.ssh_connect("dev")["status"], final)
                self.assertEqual(ssh.call.call_count, 2)
                self.assertEqual(server.ssh_connect("dev", wait_ms=0)["status"], "waiting_auth")
                self.assertEqual(ssh.call.call_count, 2)

    @unittest.skipUnless(sys.platform == "win32" and Path(
        r"C:\Program Files\Git\bin\bash.exe").is_file(), "Requires Windows Git Bash")
    def test_real_bash_auto(self):
        from winpty import PtyProcess
        command, marker = bootstrap()
        # Skip machine-specific startup files in this local test.
        command = command.replace("/etc/profile", "/dev/null").replace(
            "~/.bash_profile ~/.bash_login ~/.profile", "/dev/null").replace(
            "unset __rk_file", "PROMPT_COMMAND=:; unset __rk_file")
        pty = LocalPTY(PtyProcess.spawn(
            [r"C:\Program Files\Git\bin\bash.exe", "--noprofile", "--norc", "-c", command],
            dimensions=(40, 160)))
        self.addCleanup(pty.terminate)
        deadline = time.monotonic() + 6
        confirmed = Mock()
        self.assertTrue(human(pty, lambda: time.sleep(.02), lambda: time.monotonic() > deadline,
                              Mock(), marker, confirmed))
        confirmed.assert_called_once()
        s = Session(pty, "fixture")
        self.assertTrue(verify(s, Target("fixture"))["tty"])
        self.assertEqual(s.run("echo auto")["output"].strip(), "auto")

    @unittest.skipUnless(sys.platform == "win32", "Windows anonymous pipes")
    def test_close_before_handoff_cancels(self):
        from ssh_pane import Frames, send_frame
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb", buffering=0) as source:
            keys = Frames(source)
            with os.fdopen(writer, "wb", buffering=0) as sink:
                send_frame(sink, "test\r")
                self.assertEqual(keys.read_key(), "test\r")
            pty = Mock(buffer=Queue())
            self.assertFalse(human(pty, keys.read_key, lambda: False, Mock()))
            pty.send.assert_not_called()

    def test_idle_view_is_independent_of_session(self):
        from observer import Observer
        s = Session(EchoPTY(), "dev")
        self.addCleanup(s.shutdown, False)
        host = Host(s, dict(hostname="fixture"), "persistent")
        s.observer = Observer()
        s.observer.ready.set()
        s.observer.last_event -= 31
        s.state = "running"
        host.expire_view()
        self.assertTrue(s.observed)
        s.state = "idle"
        host.expire_view()
        self.assertFalse(s.observed)
        self.assertEqual(s.run("echo online")["exit_code"], 0)
        self.assertFalse(host.done.is_set())

    def test_shutdown_policies(self):
        for policy, running, closes in [("auto", False, True), ("auto", True, False),
                                        ("persistent", False, False), ("ephemeral", True, True)]:
            with self.subTest(policy=policy, running=running):
                s = Session(EchoPTY(), "dev")
                self.addCleanup(s.shutdown, False)
                host = Host(s, {}, policy)
                s.state = "running" if running else "idle"
                host.shutdown()
                self.assertEqual(host.done.is_set(), closes)

    def test_auth_gate(self):
        def start(sid, name, policy, handoff):
            publish(sid, profile="ssh:dev", status="waiting_auth", policy=policy, target="dev")

        with patch("ssh_link.launch", start):
            s = self.clients.open("dev")
        sid = s["session_id"]
        for op in ("run", "write", "observe", "set_policy", "disconnect"):
            with self.assertRaises(SSHError):
                self.clients.call(sid, op)
        self.assertEqual(self.clients.call(sid, "status")["status"], "waiting_auth")
        self.clients.call(sid, "close")
        self.assertTrue(path_for(sid).with_suffix(".cancel").exists())

    def test_ssh_frames_with_cursor_sequences_and_split_reads(self):
        pty = Mock(printable_frames=True)
        stop = threading.Event()
        def read():
            stop.wait()
            raise EOFError
        pty.read.side_effect = read
        session = Session(pty, "fixture")
        self.addCleanup(stop.set)
        key = "a1b2c3d4" * 3
        frame = f"@RK_B{key}@payload@RK_E{key}:0@"
        with session.cv:
            for index in range(len(frame)):
                for step in (1, 3, 17, 256):
                    session._expect(key)
                    data = frame[:index] + "\x1b[?25l\x1b[?25h" + frame[index:]
                    for offset in range(0, len(data), step):
                        if session.state == "running":
                            session._feed(data[offset:offset + step])
                    self.assertEqual(session.state, "idle", (index, step))
                    self.assertEqual(session.buffer, "payload")
                    session.buffer = ""

    def test_probe_diagnostics_stop_without_retry_or_terminal_text(self):
        for reply, echo, reason in [(False, False, "no terminal response"),
                                    (True, True, "input echoed"),
                                    (True, False, "terminal responded")]:
            s = Mock(begin="pending", saw_reply=reply, saw_echo=echo)
            s.ssh_check.return_value = dict(output="private", exit_code=None, status="running")
            with self.assertRaisesRegex(ProbeError, reason) as caught:
                verify(s, Target("fixture"))
            self.assertNotIn("private", str(caught.exception))
            s.pty.send.assert_not_called()
            s.ssh_check.assert_called_once_with("OK")
            s.run.assert_not_called()

    def test_mismatch(self):
        s = Mock()
        s.ssh_check.return_value = dict(output="OK", exit_code=0)
        s.run.return_value = dict(output="host\nwrong\n/tmp\n/dev/pts/0\n", exit_code=0)
        with self.assertRaises(RuntimeError):
            verify(s, Target("host", expected_user="right"))

    def test_probe_line_endings_and_safe_failures(self):
        s = Mock()
        s.ssh_check.return_value = dict(output="OK", exit_code=0)
        s.run.return_value = dict(output="\r\nhost\r\r\nuser\r\r\n/tmp\r\r\n/dev/pts/0\r\r\n", exit_code=0)
        self.assertEqual(verify(s, Target("host", "host", "user"))["cwd"], "/tmp")
        for code in (None, 41, 42, 43, 1, 0):
            s.run.return_value = dict(output="private-login-text", exit_code=code)
            with self.assertRaises(ProbeError) as caught:
                verify(s, Target("host"))
            self.assertNotIn("private-login-text", str(caught.exception))

    def test_retry_keeps_original_pty(self):
        remote = Queue()
        process = Mock()
        def read(_):
            data = remote.get()
            if data is None:
                raise EOFError
            return data
        process.read.side_effect = read
        self.addCleanup(remote.put, None)
        pty = LocalPTY(process)
        first = Session(pty, "fixture")
        pty.return_to_human(first)
        self.assertTrue(first.stop.is_set())
        process.close.assert_not_called()
        remote.put("human input prompt")
        self.assertEqual(pty.buffer.get(timeout=2), "human input prompt")
        second = Session(pty, "fixture", replay_key="second")
        remote.put("@RK_Esecond:0@")
        self.assertTrue(second.replay_verified())
        pty.return_to_human(second)

    @unittest.skipUnless(sys.platform == "win32", "Windows IPC")
    def test_ipc(self):
        import win32crypt
        key = secrets.token_bytes(32)
        sealed = win32crypt.CryptProtectData(key, None, None, None, None, 1).hex()
        s = Session(EchoPTY(), "dev")
        self.addCleanup(s.shutdown, False)
        host = Host(s, dict(hostname="fixture"), "persistent")
        sid = self.sid

        def update(policy):
            publish(sid, profile="ssh:dev", status="ready", target="dev", policy=policy, auth=sealed)

        with Listener(pipe(sid), family="AF_PIPE", authkey=key) as listener:
            update("persistent")
            t = threading.Thread(target=host.serve, args=(listener, update), daemon=True)
            t.start()
            info = self.clients.open(sid=sid)
            self.assertEqual(info["hostname"], "fixture")
            self.assertNotIn("auth", self.clients.listing()[0])
            with self.assertRaises(Timeout):
                SSHClients().open(sid=sid)
            with self.assertRaises(SSHError):
                self.clients.call(sid, "run", "other")
            r = self.clients.call(sid, "run", "ssh:dev", text="echo hi", wait=2000, limit=5000)
            self.assertEqual(r["exit_code"], 0)
            self.clients.call(sid, "disconnect")
            self.clients.open(sid=sid)
            self.clients.shutdown()
            self.assertFalse(host.done.is_set())
            self.clients.open(sid=sid)
            self.clients.call(sid, "close")
            t.join(2)
            self.assertTrue(host.done.is_set())
