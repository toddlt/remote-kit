"""Opt-in live test using fresh PTYs across two MCP processes. Pass WORKER PROFILE."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@asynccontextmanager
async def client(profile):
    params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).with_name("server.py"))])
    async with stdio_client(params) as streams, ClientSession(*streams) as c:
        await c.initialize()

        async def call(name, **kw):
            response = await c.call_tool(name, dict(profile=profile, **kw))
            assert not response.isError, response.content
            return response.structuredContent

        yield call


async def test(worker, profile):
    created = {}
    async with client(profile) as call:
        job = worker.rsplit("-worker-", 1)[0]
        assert worker in (await call("list_containers", job=job))["output"]
        for case in ("idle", "ephemeral", "persistent", "running"):
            s = await call("connect", container=worker,
                           policy="ephemeral" if case == "ephemeral" else "auto")
            print(case, s["terminal_id"], flush=True)
            created[case] = s
            sid = s["session_id"]
            if case == "persistent":
                await call("set_policy", session_id=sid, policy="persistent")
                assert (await call("exec_command", session_id=sid, command="cd /tmp"))["exit_code"] == 0
            if case in ("ephemeral", "running"):
                res = await call("exec_command", session_id=sid, command="sleep 45", yield_time_ms=500)
                assert res["status"] == "running"
        assert not ({s["record_id"] for s in created.values()} &
                    {s["record_id"] for s in (await call("list_saved"))["result"]})

    async with client(profile) as call:
        saved = {s["record_id"]: s for s in (await call("list_saved"))["result"]}
        retained = {k for k, s in created.items() if s["record_id"] in saved}
        print("Retained:", retained, flush=True)
        for case in ("persistent", "running"):
            entry = saved[created[case]["record_id"]]
            live = await call("resume", container=worker, terminal_id=entry["terminal_id"],
                              record_id=entry["record_id"])
            sid = live["session_id"]
            try:
                if case == "running":
                    assert live["status"] == "running"
                    result = await call("write_stdin", session_id=sid, chars="\x03", yield_time_ms=3000)
                    assert result["exit_code"] == 130, result
                else:
                    await call("write_stdin", session_id=sid)
                    result = await call("exec_command", session_id=sid, command="pwd")
                    assert result["output"].strip() == "/tmp"
            finally:
                await call("close", session_id=sid)
        assert retained == {"persistent", "running"}
    print("PASS")


if __name__ == "__main__":
    asyncio.run(test(*sys.argv[1:]))
