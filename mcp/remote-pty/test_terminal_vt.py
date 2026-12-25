import json
from unittest import TestCase
from unittest.mock import Mock

from terminal_vt import TerminalOutput
from ttyd_transport import TtydPTY
from viewer import clean


class TerminalTests(TestCase):
    def test_vt_across_frames(self):
        vt = "中文ab\b\x1b[K\rprogress\r\n\x1b[2J\x1b[H\x1b[24;6H\x1b[?25h\x1b[31m"
        for size in (1, 2, 5, 100):
            screen = TerminalOutput()
            rendered = "".join(screen.feed(vt[i:i+size]) for i in range(0, len(vt), size))
            self.assertEqual(rendered, vt)
        self.assertNotIn("\x1b", clean(vt))

    def test_block_unsafe_controls_and_host_mode_switches(self):
        screen = TerminalOutput()
        raw = ("A\x1b]52;c;clipboard\x07B\x1b]0;title\x1b\\C\x1b[8;40;100t"
               "\x1b[6n\x1b[?9001h\x1b[?1004h\x1bPstuff\x1b\\D")
        self.assertEqual("".join(screen.feed(c) for c in raw), "ABCD")

    def test_resize_uses_ttyd_control_channel(self):
        pty = TtydPTY.__new__(TtydPTY)
        pty.ws = Mock()
        pty.size = (160, 40)
        for cols, rows in [(160, 40), (0, 0), (76, 28), (76, 28)]:
            pty.resize(cols, rows)
        pty.ws.send_binary.assert_called_once()
        data = pty.ws.send_binary.call_args.args[0]
        self.assertEqual(data[:1], b"1")
        self.assertEqual(json.loads(data[1:]), {"columns": 76, "rows": 28})
