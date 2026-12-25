"""Streaming VT output for the sole human ttyd pane, never the observer."""
import re


# Cursor movement, deletion, erasure, scrolling, colors and basic terminal modes.
# Do not forward window operations, queries, Win32 input mode, OSC (clipboard,
# titles and hyperlinks), device control strings or requests for terminal replies.
_DISPLAY = re.compile(r"\x1b\[[0-9;:]*[@A-MPSTXZ`abdefgmrsu]")
_MODE = re.compile(r"\x1b\[\?(?:1|7|12|25|1049|2004)[hl]")
RESET = "\x1b[?1049l\x1b[?2004l\x1b[?1l\x1b[?7h\x1b[?25h\x1b[0m"


class TerminalOutput:
    """Keep escape sequences intact even when split across WebSocket frames."""

    def __init__(self):
        self.state = "text"
        self.pending = ""

    def feed(self, block):
        out = []
        for ch in block:
            if self.state in ("string", "terminator"):
                if ch in "\a\x9c\x18\x1a" or (self.state == "terminator" and ch == "\\"):
                    self.state = "text"
                else:
                    self.state = "terminator" if ch == "\x1b" else "string"
                continue
            if ch == "\x1b":
                self.state = "escape"
            elif self.state == "escape":
                self.state = "text"
                if ch == "[":
                    self.state = "csi"
                    self.pending = "\x1b["
                elif ch in "]P^_X":
                    self.state = "string"
                elif ch in "78DEM":
                    out.append("\x1b" + ch)
                elif " " <= ch <= "/":
                    self.state = "intermediate"
            elif self.state == "intermediate":
                if not " " <= ch <= "/":
                    self.state = "text"
            elif self.state == "csi":
                self.pending += ch
                if "@" <= ch <= "~":
                    if _DISPLAY.fullmatch(self.pending) or _MODE.fullmatch(self.pending):
                        out.append(self.pending)
                    self.state = "text"
                elif len(self.pending) > 128 or not " " <= ch <= "?":
                    self.state = "text"
            elif ch in "\x90\x98\x9d\x9e\x9f":
                self.state = "string"
            elif ch in "\b\t\r\n" or (ch >= " " and not "\x7f" <= ch <= "\x9f"):
                out.append(ch)
        return "".join(out)
