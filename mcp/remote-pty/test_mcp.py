"""Offline stdio contract checks. Never call a remote service."""
from pathlib import Path
import json
from multiprocessing.connection import Listener
import secrets
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class MCPContract(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows named pipes")
    async def test_ssh_across_mcp_restart(self):
        import win32crypt
        from session import Session
        from ssh_host import Host
        from ssh_link import pipe, publish
        from test_observer import EchoPTY

        sid = "ssh-" + secrets.token_hex(16)
        key = secrets.token_bytes(32)
        sealed = win32crypt.CryptProtectData(key, None, None, None, None, 1).hex()
        s = Session(EchoPTY(), "test")
        self.addCleanup(s.shutdown, False)
        host = Host(s, dict(hostname="fixture"), "persistent")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / ".remote-kit/ssh"
            root.mkdir(parents=True)
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve().with_name("server.py"))],
                env={"USERPROFILE": temp, "HOME": temp})
            with patch("ssh_link.folder", return_value=root), Listener(
                    pipe(sid), family="AF_PIPE", authkey=key) as listener:
                publish(sid, profile="ssh:test", target="test", policy="persistent",
                        status="ready", auth=sealed)
                thread = threading.Thread(target=host.serve, args=(listener, None), daemon=True)
                thread.start()
                for i in range(2):
                    async with stdio_client(params) as streams, ClientSession(*streams) as c:
                        await c.initialize()
                        info = await c.call_tool("ssh_resume", {"session_id": sid})
                        self.assertFalse(info.isError, info.content)
                        self.assertEqual(info.structuredContent["hostname"], "fixture")
                        args = dict(session_id=sid, profile="ssh:test")
                        output = await c.call_tool("exec_command", dict(args, command="echo hi"))
                        self.assertEqual(output.structuredContent["exit_code"], 0)
                        if i:
                            self.assertFalse((await c.call_tool("close", args)).isError)
                thread.join(2)
                self.assertTrue(host.done.is_set())

    async def test_stdio(self):
        with tempfile.TemporaryDirectory() as temp:
            env = dict.fromkeys(("LOCALAPPDATA", "HOME", "XDG_CONFIG_HOME", "USERPROFILE"), temp)
            env.update(JUPYTER_URL="", JUPYTER_TOKEN="", PYTHONUTF8="1")
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve().with_name("server.py"))], env=env)
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                tools = {t.name: t.inputSchema for t in (await client.list_tools()).tools}
                required = {"list_jobs", "list_containers", "connect", "attach",
                            "list_sessions", "exec_command", "write_stdin",
                            "disconnect", "close", "observe", "set_policy",
                            "list_saved", "resume", "forget_saved"}
                for name in required:
                    self.assertIn("profile", tools[name]["properties"])
                self.assertEqual(set(tools["ssh_connect"]["properties"]), {"target", "policy", "handoff", "wait_ms"})
                self.assertTrue({"ssh_list", "ssh_status", "ssh_resume"} <= tools.keys())
                denied = await client.call_tool("ssh_connect", {"target": "-invalid"})
                self.assertTrue(denied.isError)
                hosts = await client.call_tool("ssh_list", {})
                self.assertEqual(hosts.structuredContent["result"], [])
                profiles = await client.call_tool("list_profiles", {})
                self.assertEqual(profiles.structuredContent, {"profiles": [], "default": None})
                config = Path(temp) / ".vtrainrc.json"
                config.write_text(json.dumps({"active": "lab", "profiles": {"lab": {}, "dev": {}}}))
                profiles = await client.call_tool("list_profiles", {})
                self.assertEqual(profiles.structuredContent,
                                 {"profiles": ["dev", "lab"], "default": "lab"})
                missing = await client.call_tool("list_sessions", {"profile": "missing"})
                self.assertTrue(missing.isError)
