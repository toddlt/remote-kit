"""Persistent worker PTYs over MCP stdio."""
import asyncio
from contextlib import asynccontextmanager, suppress
from functools import wraps
import secrets
import threading

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from session import Session
from observer import Observer
from transport import checked, open_pty, profile_info

sessions = {}
controls = {}
discovery_lock = threading.Lock()
registry = threading.RLock()


@asynccontextmanager
async def lifetime(app):
    try:
        yield {}
    finally:
        for session in list(sessions.values()):
            with suppress(Exception):
                session.shutdown(False)
        for control in controls.values():
            with suppress(Exception):
                control.shutdown(True)


mcp = FastMCP("remote-pty", lifespan=lifetime)


def tool(fn):
    @wraps(fn)
    async def call(*args, **kwargs):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            # Raw WebSocket errors may contain credentials.
            raise ToolError(f"{fn.__name__} failed ({type(exc).__name__}). "
                            "Check target and session state before retrying.") from None
    mcp.tool()(call)
    return fn


@tool
def list_profiles() -> dict[str, object]:
    """List saved Jupyter profile names and the effective default. No credentials."""
    return profile_info()


def resolve(profile):
    info = profile_info()
    if profile is None:
        profile = info["default"]
    if not profile or (profile not in info["profiles"] and
                       not (profile == "<environment>" == info["default"])):
        raise ToolError("Unknown or missing Jupyter profile. Use list_profiles. No fallback.")
    return profile


def discover(command, profile):
    profile = resolve(profile)
    with discovery_lock:
        control = controls.get(profile)
        if control is None or control.state != "idle":
            if control:
                with suppress(Exception):
                    control.shutdown(True)
            with open_pty(profile) as pty:
                control = controls[profile] = Session(pty, "control")
        result = control.run(command, 20000, 131072)
        if result["status"] != "idle" or result["more"]:
            control.shutdown(True)
            controls.pop(profile, None)
            raise ToolError("Discovery timed out or exceeded the output limit")
        return dict(result, profile=control.pty.profile)


@tool
def list_jobs(profile: str | None = None) -> dict[str, object]:
    """Show queued and running VTraining jobs for a named Jupyter profile. Omit only for default."""
    return discover("vtraining list", profile)


@tool
def list_containers(job: str, profile: str | None = None) -> dict[str, object]:
    """Show exact worker names, resources and status. Pass the same profile as list_jobs."""
    return discover("vtraining show " + checked(job), profile)


def create(container, profile, terminal_id=None):
    checked(container)
    with open_pty(profile, container, terminal_id) as pty:
        s = Session(pty, container)
        tag = (f'test "$__mcp_worker" = {container}' if terminal_id
               else f"__mcp_worker={container}")
        result = s.run(f'{tag} && test -n "$BASH_VERSION" && test -t 0 && '
                       'hostname && pwd && whoami && tty && echo "$CONDA_DEFAULT_ENV"',
                       10000)
        info = result["output"].splitlines()
        if (result["exit_code"] != 0 or len(info) < 5 or "virtual-exec-node" in info[0]
                or "vritual-exec-node" in info[0]):
            raise ToolError("Worker verification failed. Check target and idle Bash prompt.")
        sid = secrets.token_hex(6)
        s.hostname = info[0]
        with registry:
            sessions[sid] = s
        return dict(profile=pty.profile, session_id=sid, terminal_id=pty.name, container=container,
                    hostname=info[0], cwd=info[1], user=info[2], tty=info[3],
                    conda_env=info[4], status=s.state)


@tool
def connect(container: str, profile: str | None = None) -> dict[str, object]:
    """Open a persistent Bash PTY in an exact running worker. Pass the discovery profile. Reuse session_id."""
    return create(container, resolve(profile))


@tool
def attach(container: str, terminal_id: str, profile: str | None = None) -> dict[str, object]:
    """Reattach a detached MCP worker ONLY at an idle Bash prompt. Sends a verification command."""
    profile = resolve(profile)
    checked(terminal_id)
    with registry:
        if any(s.pty.profile == profile and s.pty.name == terminal_id and not s.stop.is_set()
               for s in sessions.values()):
            raise ToolError("Terminal already attached")
        return create(container, profile, terminal_id)


def lookup(sid, profile):
    with registry:
        if sid not in sessions:
            raise ToolError("Unknown session_id. Use list_sessions.")
        if profile is not None and sessions[sid].pty.profile != profile:
            raise ToolError("Profile mismatch. Use list_sessions to verify the target.")
        return sessions[sid]


@tool
def list_sessions(profile: str | None = None) -> list[dict[str, object]]:
    """List worker PTYs managed by this MCP process."""
    if profile is not None:
        resolve(profile)
    with registry:
        return [dict(profile=s.pty.profile, session_id=k, terminal_id=s.pty.name, container=s.target,
                     status=s.state, observing=s.observed, unread_chars=len(s.buffer)) for k, s in sessions.items()
                if profile is None or s.pty.profile == profile]


@tool
def observe(session_id: str, profile: str | None = None,
            enabled: bool = True) -> dict[str, object]:
    """Open a read-only Windows Terminal split for live commands and output. Disable to stop.
    Targets the most recently active window. No replay. Requires local Windows Terminal.
    """
    s = lookup(session_id, profile)
    with s.observer_lock:
        if not enabled:
            if s.observer:
                s.observer.stop()
        elif not s.observed:
            if s.stop.is_set():
                raise ToolError("Session disconnected")
            stream = Observer()
            try:
                stream.start({"Profile": s.pty.profile, "Worker": s.target,
                              "Host": s.hostname, "Terminal": s.pty.name})
            except Exception:
                raise ToolError("Could not open the local Windows Terminal observer. "
                                "The remote session is unchanged.") from None
            with s.cv:
                if s.stop.is_set():
                    stream.stop()
                    raise ToolError("Session disconnected during observer startup")
                s.observer = stream
                if s.state == "running":
                    s.emit("status", "Joined a running command")
        return dict(profile=s.pty.profile, session_id=session_id, observing=s.observed)


@tool
def exec_command(session_id: str, command: str, yield_time_ms: int = 1000,
                 max_chars: int = 32000, profile: str | None = None) -> dict[str, object]:
    """Run Bash in the same PTY. State persists. Poll write_stdin while running or more=true.
    Up to 64 KiB UTF-8. Wait capped at 30s. Keep PROMPT_COMMAND and __mcp_* reserved.
    """
    s = lookup(session_id, profile)
    return dict(s.run(command, yield_time_ms, max_chars), profile=s.pty.profile)


@tool
def write_stdin(session_id: str, chars: str = "", yield_time_ms: int = 1000,
                max_chars: int = 32000, profile: str | None = None) -> dict[str, object]:
    """Poll with empty chars or send raw input to running work. CR enters, Ctrl+C interrupts."""
    s = lookup(session_id, profile)
    return dict(s.write(chars, yield_time_ms, max_chars), profile=s.pty.profile)


def remove(sid, terminate, profile):
    s = lookup(sid, profile)
    with s.lock, registry:
        if sessions.get(sid) is not s:
            raise ToolError("Session already removed")
        if terminate and s.stop.is_set():
            raise ToolError("Cannot safely delete a disconnected terminal. Use disconnect.")
        s.shutdown(terminate)
        del sessions[sid]
        return dict(profile=s.pty.profile, terminal_id=s.pty.name, container=s.target,
                    status="closed" if terminate else "detached")


@tool
def disconnect(session_id: str, profile: str | None = None) -> dict[str, object]:
    """Detach without killing the remote PTY. Save terminal_id. MCP attach requires idle Bash."""
    return remove(session_id, False, profile)


@tool
def close(session_id: str, profile: str | None = None) -> dict[str, object]:
    """Terminate this remote PTY and its foreground work. Use disconnect to preserve it."""
    return remove(session_id, True, profile)


if __name__ == "__main__":
    mcp.run(transport="stdio")
