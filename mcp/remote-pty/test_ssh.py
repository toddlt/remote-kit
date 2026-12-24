from multiprocessing.connection import Listener
from pathlib import Path
import os
from queue import Queue
import secrets
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from filelock import Timeout
from session import Session
from ssh_host import Host, human, verify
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

    def test_input(self):
        pty = Mock(buffer=Queue())
        pty.buffer.put("prompt")
        seen = []
        keys = iter(["synthetic\r", "\x1d"])
        self.assertTrue(human(pty, lambda: next(keys), lambda: False, seen.append))
        pty.send.assert_called_once_with("synthetic\r")
        self.assertEqual(seen, ["prompt"])
        self.assertFalse(human(pty, lambda: "\x1c", lambda: False, seen.append))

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
        def start(sid, name, policy):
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

    def test_mismatch(self):
        s = Mock()
        s.run.return_value = dict(output="host\nwrong\n/tmp\n/dev/pts/0\n", exit_code=0)
        with self.assertRaises(RuntimeError):
            verify(s, Target("host", expected_user="right"))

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
