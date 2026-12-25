"""No network, credentials, or live terminal required."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ttyd_transport import executable
from broker import Broker, ShellGate, Views, VerificationError, verify
from broker_link import BrokerError, Brokers, Target, publish, target


class BrokerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(Path, "home", return_value=self.root))

    def test_ttyd_requires_path(self):
        with patch.dict(os.environ, PATH=str(self.root)):
            with self.assertRaisesRegex(FileNotFoundError, "PATH"):
                executable()
            tool = self.root / "ttyd.exe"
            tool.touch(mode=0o755)
            self.assertEqual(Path(executable()), tool)

    def test_target_only_local_config_supplies_argv(self):
        self.assertEqual(target("dev").command, ("ssh", "dev"))
        self.assertEqual(target("dev").handoff, "auto")
        for invalid in ("a;whoami", "ssh dev", "-ProxyCommand=foo", "../dev", "x\n"):
            with self.assertRaises(BrokerError):
                target(invalid)
        config = self.root / ".remote-kit/config.toml"
        config.parent.mkdir()
        config.write_text('[connections.lab]\ntype="ttyd"\ncommand=["relay","lab"]\n')
        self.assertEqual(target("lab").handoff, "manual")
        for invalid in ('handoff="auto"', 'password="invalid"'):
            with self.assertRaises(BrokerError):
                Brokers().open("lab", handoff="auto")
            original = config.read_text()
            config.write_text(original + invalid)
            with self.assertRaises(BrokerError):
                target("lab")
            config.write_text(original)

    def test_login_gate_filters_pre_auth_text(self):
        gate = ShellGate(target("dev"))
        seen = Mock()
        gate.feed("root@host:~# \nFirst prompt: \n" + gate.marker[:4], seen)
        self.assertFalse(gate.tail)
        seen.assert_not_called()
        gate.feed(gate.marker[4:] + "\nChoose asset: ", seen)
        seen.assert_called_once()
        self.assertIsNone(gate.match_at)
        gate.feed("\n(env) root@host:~# ", seen)
        self.assertIsNotNone(gate.match_at)
        gate.typed()
        self.assertIsNone(gate.match_at)

    def test_human_output_private_and_no_agent_writes(self):
        host = Broker("lab",target("lab"),"auto",lambda:False)
        host.s = Mock()
        stream = Mock(active=True)
        host.views.streams = [stream]
        host.idle("private")
        self.assertEqual(host.raw.get_nowait(),"private")
        stream.publish.assert_not_called()
        for state in ("human","verifying","paused"):
            host.owner = state
            for op in ("run","write","observe"):
                self.assertIn("error",host.dispatch(dict(op=op)))
        host.s.run.assert_not_called()
        host.s.write.assert_not_called()

    def test_pre_auth_cannot_resume_or_run(self):
        def start(sid,name,policy,handoff):
            publish(sid,profile="ttyd:dev",target="dev",status="waiting_auth",policy=policy)
        clients = Brokers()
        self.addCleanup(clients.shutdown)
        with patch("broker_link.launch",start):
            sid = clients.open("dev")["session_id"]
        for op in ("write","run","observe","disconnect","takeover"):
            with self.assertRaises(BrokerError):
                clients.call(sid,op)
        with self.assertRaises(BrokerError):
            clients.open(sid=sid)
        with self.assertRaises(BrokerError):
            clients.call(sid,"status",profile="ttyd:other")

    def test_observer_fanout(self):
        views = Views()
        views.streams = [Mock(),Mock()]
        views.publish("output","line")
        for v in views.streams:
            v.publish.assert_called_once_with("output","line")

    @staticmethod
    def fixture():
        s = Mock()
        s.probe.side_effect = [dict(output=x, exit_code=0, more=False)
                               for x in ("OK", "5.1", "/dev/pts/0", "/bin/base64",
                                         "private-host", "private-user", "/private")]
        s.run.return_value = dict(output="", exit_code=0, more=False)
        return s

    def test_verify_rejects_mismatch_and_suppresses_raw_output(self):
        s = self.fixture()
        with self.assertRaisesRegex(VerificationError, "expected_host") as exc:
            verify(s, Target(("ssh", "lab"), expected_host="expected"))
        self.assertNotIn("private", str(exc.exception))
        s.run.assert_not_called()

    def test_diagnose_channel_without_disclosing_output(self):
        for begin, echo, data, code, reason in (
                ("pending", False, False, None, "no terminal response"),
                ("pending", True, True, None, "input echo"),
                ("pending", False, True, None, "terminal traffic"),
                (None, True, True, None, "completion missing"),
                (None, True, True, 1, "exit code 1")):
            s = self.fixture()
            s.begin, s.got_echo, s.got_bytes = begin, echo, data
            s.run.return_value = dict(output="private", exit_code=code, more=False)
            with self.assertRaisesRegex(VerificationError, reason) as exc:
                verify(s, target("lab"))
            self.assertIn("command channel", str(exc.exception))
            self.assertNotIn("private", str(exc.exception))
            s.run.assert_called_once()

    def test_missing_bash_stops_before_command(self):
        s = self.fixture()
        s.probe.side_effect = [dict(output=x, exit_code=0, more=False) for x in ("OK", "")]
        with self.assertRaisesRegex(VerificationError, "Bash version"):
            verify(s, target("lab"))
        s.run.assert_not_called()
