"""Exercise the human CLI's config operations without touching the user's home."""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import xterm


class ProfileStorage(unittest.TestCase):
    def test_cli_writes_and_switches_in_home(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            path = Path(folder) / ".vtrainrc.json"
            self.assertEqual(xterm.config_path(), path)
            first = dict(url="https://lab.invalid", token="test-only")
            second = dict(url="https://dev.invalid", token="test-only")
            with patch.object(xterm, "prompt_profile", side_effect=[first, second]), redirect_stderr(StringIO()):
                xterm.configure("add", "lab")
                xterm.configure("add", "dev")
                self.assertEqual(xterm.load_config()["active"], "lab")
                xterm.configure("use", "dev")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             dict(active="dev", profiles=dict(lab=first, dev=second)))
            self.assertEqual(xterm.credentials(None, "lab")[0], first["url"])
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_legacy_single_profile_at_new_path(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            old = dict(url="https://lab.invalid", token="test-only")
            (Path(folder) / ".vtrainrc.json").write_text(json.dumps(old), encoding="utf-8")
            self.assertEqual(xterm.load_config(), dict(active="default", profiles={"default": old}))
