from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from filelock import Timeout

from lifecycle import Record, saved, should_close
from session import Session
from test_observer import EchoPTY


class TestLifecycle(TestCase):
    def test_policy(self):
        for state in ["idle", "running"]:
            for background in [False, True]:
                self.assertEqual(should_close("auto", state, background),
                                 state == "idle" and not background)
                self.assertTrue(should_close("ephemeral", state, background))
                self.assertFalse(should_close("persistent", state, background))
        for policy in ("auto", "ephemeral", "persistent"):
            self.assertFalse(should_close(policy, "disconnected", False))

    def test_records(self):
        with TemporaryDirectory() as temp, patch.object(Path, "home", return_value=Path(temp)):
            record = Record("lab", "1")
            record.save(container="worker", policy="persistent", key="internal",
                        last_state="idle", background=False)
            try:
                self.assertEqual(saved("lab"), [])
                with self.assertRaises(Timeout):
                    Record("lab", "1")
            finally:
                record.release()
            self.assertEqual(saved("dev"), [])
            entry, = saved("lab")
            self.assertNotIn("key", entry)
            restored = Record("lab", "1")
            try:
                with self.assertRaises(ValueError):
                    restored.load("outdated")
                restored.load(entry["record_id"])
                restored.forget()
            finally:
                restored.release()
            self.assertEqual(saved("lab"), [])

    def test_replay(self):
        pty = EchoPTY()
        with patch.object(pty, "send") as send:
            s = Session(pty, "worker", replay_key="known")
            try:
                pty.output.put("\x1eBwrong\x1f")
                self.assertFalse(s.replay_verified(0.05))
                pty.output.put("\x1eEknown:0:jo")
                pty.output.put("bs\x1f")
                self.assertTrue(s.replay_verified())
                self.assertEqual(s.state, "idle")
                self.assertTrue(s.background)
                send.assert_not_called()
            finally:
                s.shutdown(False)
