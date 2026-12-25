"""Offline stdio contract checks. Never call a remote service."""
from pathlib import Path
import json
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class MCPContract(unittest.IsolatedAsyncioTestCase):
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
                self.assertTrue({"ttyd_connect", "ttyd_status", "ttyd_resume", "ttyd_list",
                                 "ttyd_watch", "ttyd_takeover"} <= tools.keys())
                denied = await client.call_tool("ttyd_connect", {"target": "-bad"})
                self.assertTrue(denied.isError)
                profiles = await client.call_tool("list_profiles", {})
                self.assertEqual(profiles.structuredContent, {"profiles": [], "default": None})
                config = Path(temp) / ".vtrainrc.json"
                config.write_text(json.dumps({"active": "lab", "profiles": {"lab": {}, "dev": {}}}))
                profiles = await client.call_tool("list_profiles", {})
                self.assertEqual(profiles.structuredContent,
                                 {"profiles": ["dev", "lab"], "default": "lab"})
                missing = await client.call_tool("list_sessions", {"profile": "missing"})
                self.assertTrue(missing.isError)
