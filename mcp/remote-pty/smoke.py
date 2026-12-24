"""Opt-in live MCP integration test: uv run smoke.py WORKER_NAME [PROFILE]."""
import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def test(worker, profile=None):
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(Path(__file__).with_name("server.py"))])
    async with stdio_client(params) as streams, ClientSession(*streams) as c:
        await c.initialize()
        print([t.name for t in (await c.list_tools()).tools], flush=True)

        profiles = (await c.call_tool("list_profiles", {})).structuredContent
        selected = profile if profile is not None else profiles["default"]
        assert (await c.call_tool("list_jobs", {"profile": ""})).isError

        async def call(name, **args):
            r = await c.call_tool(name, dict(args, profile=selected))
            assert not r.isError, r.content
            if name == "list_sessions":
                assert all(s["profile"] == selected for s in r.structuredContent["result"])
            else:
                assert r.structuredContent["profile"] == selected
            return r.structuredContent

        job = worker.rsplit("-worker-", 1)[0]
        assert job in (await call("list_jobs"))["output"]
        assert worker in (await call("list_containers", job=job))["output"]
        info = await call("connect", container=worker)
        sid = info["session_id"]
        print(info, flush=True)

        async def run(cmd):
            return await call("exec_command", session_id=sid, command=cmd, yield_time_ms=3000)

        try:
            await call("list_sessions")
            mismatch = await c.call_tool("exec_command", dict(session_id=sid,
                                         profile="__wrong_profile__", command="true"))
            assert mismatch.isError
            assert (await run("cd /tmp && export MCP_TEST=42"))["exit_code"] == 0
            second = await call("connect", container=worker)
            try:
                other = await call("exec_command", session_id=second["session_id"],
                                   command="test -z \"$MCP_TEST\" && tty", yield_time_ms=3000)
                assert other["exit_code"] == 0 and other["output"].strip() != info["tty"]
            finally:
                await call("close", session_id=second["session_id"])
            r = await call("exec_command", session_id=sid, command="printf 'abc123'", max_chars=3)
            assert r["more"] and r["output"] == "abc", r
            assert (await call("write_stdin", session_id=sid))["output"] == "123"
            assert (await run("printf '%s' \"it's 中文\""))["output"] == "it's 中文"
            r = await run("pwd; echo $MCP_TEST; cat <<'EOF'\nhello '$'\nEOF\nfalse")
            assert r["exit_code"] == 1 and r["output"].splitlines() == ["/tmp","42","hello '$'"], r
            assert (await run("#" + "z"*6000 + "\necho test"))["output"].strip() == "test"
            for command, chars, code in [('read -r x; echo "got $x"', 'hello\r', 0),
                                         ('sleep 30', '\x03', 130)]:
                r = await call("exec_command", session_id=sid, command=command, yield_time_ms=500)
                assert r["status"] == "running", r
                r = await call("write_stdin", session_id=sid, chars=chars, yield_time_ms=3000)
                assert r["exit_code"] == code and (code or "got hello" in r["output"]), r
            await call("disconnect", session_id=sid)
            sid = None
            info = await call("attach", container=worker, terminal_id=info["terminal_id"])
            sid = info["session_id"]
            assert info["cwd"] == "/tmp" and (await run("echo $MCP_TEST"))["output"].strip() == "42"
        finally:
            if sid:
                await call("close", session_id=sid)
        print("PASS", flush=True)


if __name__ == "__main__":
    asyncio.run(test(*sys.argv[1:]))
