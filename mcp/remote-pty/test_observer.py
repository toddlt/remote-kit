import queue
import re
import socket
import subprocess
import sys
import unittest
from pathlib import Path

from observer import Observer
from session import Session
from viewer import clean


class EchoPTY:
    def __init__(self):
        self.output = queue.Queue()

    def send(self, line):
        key = re.search(r"036B%s\\037' (\w+)", line)[1]
        self.output.put(line + "\x1eB" + key + "\x1f中文\n\x1eE")
        self.output.put(key + ":0\x1f")

    def read(self):
        return self.output.get()

    def detach(self):
        self.output.put("")
        self.output.put(None)


class TestObserver(unittest.TestCase):
    def test_output(self):
        def launch(port, ticket):
            with socket.create_connection(("127.0.0.1", port)) as bad:
                bad.sendall(b"!" * 64)
            self.child = subprocess.Popen([sys.executable, "-I", "-X", "utf8", "-u",
                                           str(Path(__file__).with_name("viewer.py")),
                                           str(port), ticket], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE)

        obs = Observer()
        s = Session(EchoPTY(), "worker")
        try:
            obs.start({"Profile": "example"}, launch)
            s.observer = obs
            result = s.run("echo 中文")
            self.assertEqual(result["output"], "中文\n")
            obs.stop()
            content = self.child.communicate(timeout=4)[0].decode("utf-8")
            self.assertIn("echo 中文", content)
            self.assertIn("exit 0", content)
            self.assertNotIn("__mcp", content)
            self.assertFalse(s.observed)
            self.assertEqual(s.run("pwd")["exit_code"], 0)
        finally:
            s.shutdown(False)

    def test_filter(self):
        self.assertEqual(clean("a\033]52;c;secret\a\033[2Jb\x07"), "ab")

    def test_bound(self):
        obs = Observer()
        obs.ready.set()
        for _ in range(300):
            obs.publish("output", "abc")
        self.assertGreater(obs.skipped, 0)
        self.assertEqual(obs.events.qsize(), 256)
