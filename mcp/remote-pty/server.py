"""Persistent worker PTYs over MCP stdio."""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from functools import wraps
from hashlib import sha256
import secrets
import threading
import time

from filelock import Timeout
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from lifecycle import Policy, Record, saved, should_close
from observer import Observer
from session import Session
from broker_link import Handoff, Brokers, BrokerError
from transport import checked, open_pty, profile_info

sessions = {}
controls = {}
discovery_lock = threading.Lock()
registry = threading.RLock()
brokers = Brokers()


@asynccontextmanager
async def lifetime(app):
    try:
        yield {}
    finally:
        # Stdio clients grant a short grace period after EOF.
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(finish, s, None) for s in list(sessions.values())]
            futures.append(pool.submit(brokers.shutdown))
            futures.extend(pool.submit(c.shutdown, True) for c in controls.values())
            for future in futures:
                if future.exception():
                    logging.warning("Terminal cleanup incomplete. Check saved sessions.")
        sessions.clear()
        controls.clear()


mcp = FastMCP("remote-pty", lifespan=lifetime)


def tool(fn):
    @wraps(fn)
    async def call(*args, **kwargs):
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except BrokerError as exc:
            raise ToolError(str(exc)) from None
        except Timeout:
            raise ToolError("Terminal in use by another local session.") from None
        except ToolError:
            raise
        except Exception as exc:
            # Raw WebSocket errors may contain credentials.
            raise ToolError(f"{fn.__name__} failed ({type(exc).__name__}). "
                            "Check target and session state before retrying.") from None
    mcp.tool()(call)
    return fn


@tool
def ttyd_connect(target: str, policy: Policy = "auto", handoff: Handoff | None = None,
                wait_ms: int = 30000) -> dict[str, object]:
    """Start one local ttyd for an OpenSSH alias or trusted CLI profile.
    User handles login in the pane. Auto for simple SSH, manual for menu commands.
    Never send credentials. Wait up to 30s. Only use exec_command after idle.
    """
    result = brokers.open(name=target, policy=policy, handoff=handoff)
    if wait_ms > 0 and result["status"] in STARTING:
        return ttyd_status(result["session_id"], wait_ms)
    return result


STARTING = ("waiting_auth", "authenticated", "verifying")


@tool
def ttyd_status(session_id: str, wait_ms: int = 0) -> dict[str, object]:
    """waiting_auth: pane owns input. authenticated: awaiting Bash. human: user in control.
    Use wait_ms=30000 while starting. Only issue commands after verified idle.
    handoff_required, paused or failed: stop polling, report reason once.
    Never request login output, repeated hotkeys or automatic reconnection.
    """
    deadline = time.monotonic() + min(30000, max(0, wait_ms)) / 1000
    while True:
        result = brokers.call(session_id, "status")
        left = deadline - time.monotonic()
        if result["status"] not in STARTING or left <= 0:
            return result
        time.sleep(min(left, 0.25))


@tool
def ttyd_list() -> list[dict[str, object]]:
    """List local ttyd brokers. Only detached ready brokers can be resumed."""
    return brokers.listing()


@tool
def ttyd_resume(session_id: str) -> dict[str, object]:
    """Acquire a detached ttyd broker on this machine. No login input is sent."""
    return brokers.open(sid=session_id)


@tool
def ttyd_takeover(session_id: str, profile: str) -> dict[str, object]:
    """Give the local user exclusive input at idle. The user releases with Ctrl+] in the pane."""
    return brokers.call(session_id, "takeover", profile)


@tool
def ttyd_watch(session_id: str, profile: str) -> dict[str, object]:
    """Add an extra read-only Windows pane. Never opens another upstream connection."""
    return brokers.call(session_id, "observe", profile, enabled=True, extra=True)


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


def finish(s, terminate):
    """Explicit close/disconnect override the policy used for normal MCP exit."""
    record = s.record
    try:
        with s.cv:
            state, background = s.state, s.background
            if terminate is None:
                terminate = should_close(s.policy, state, background)
        if not terminate:
            record.save(last_state=state, background=background)
        s.shutdown(terminate)
        if terminate:
            record.forget()
    finally:
        record.release()


def register(s, record, policy, host):
    sid = secrets.token_hex(6)
    s.hostname, s.record, s.policy = host, record, policy
    record.save(container=s.target, policy=policy, key=s.key, host=host,
                endpoint=sha256(s.pty.server.base.encode()).hexdigest(),
                last_state="unknown", background=s.background)
    s.checkpoint = lambda key: record.save(key=key, last_state="unknown")
    with registry:
        sessions[sid] = s
    return dict(profile=s.pty.profile, session_id=sid, terminal_id=s.pty.name,
                record_id=record.data["record_id"], policy=policy, container=s.target,
                hostname=host, status=s.state, unread_chars=len(s.buffer))


def create(container, profile, terminal_id=None, policy=None, resume_id=None):
    checked(container)
    record = None
    try:
        if terminal_id:
            checked(terminal_id)
            record = Record(profile, terminal_id)
            if resume_id or record.path.exists():
                record.load(resume_id)
                if record.data["container"] != container:
                    raise ToolError("Saved container mismatch.")
        with open_pty(profile, container, terminal_id) as pty:
            if record is None:
                record = Record(profile, pty.name)
            old = record.data
            if "endpoint" in old and old["endpoint"] != sha256(pty.server.base.encode()).hexdigest():
                raise ToolError("Profile endpoint changed. Check the saved terminal.")
            policy = policy or old.get("policy", "persistent" if terminal_id else "auto")
            if resume_id:
                s = Session(pty, container, replay_key=old["key"])
                if not s.replay_verified():
                    raise ToolError("No matching replay marker. Nothing sent. Check the original "
                                    "terminal before considering idle-only attach.")
                return register(s, record, policy, old["host"])

            s = Session(pty, container)
            identity = record.data["record_id"]
            if terminal_id:
                tag = f'test "$__mcp_worker" = {container}'
                if "key" in old:
                    tag += f' && test "$__mcp_identity" = {identity}'
                else:
                    tag += f' && __mcp_identity={identity}'
            else:
                tag = f"__mcp_worker={container}; __mcp_identity={identity}"
            result = s.run(f'{tag} && test -n "$BASH_VERSION" && test -t 0 && '
                           'hostname && pwd && whoami && tty && echo "$CONDA_DEFAULT_ENV"',
                           10000)
            info = result["output"].splitlines()
            if (result["exit_code"] != 0 or len(info) < 5 or "virtual-exec-node" in info[0]
                    or "vritual-exec-node" in info[0]):
                raise ToolError("Worker verification failed. Check target and idle Bash prompt.")
            return dict(register(s, record, policy, info[0]), cwd=info[1], user=info[2],
                        tty=info[3], conda_env=info[4])
    except Exception:
        if record:
            record.release()
        raise


@tool
def connect(container: str, profile: str | None = None, policy: Policy = "auto") -> dict[str, object]:
    """Open a worker. On clean shutdown auto closes idle PTYs, persistent keeps, ephemeral kills."""
    return create(container, resolve(profile), policy=policy)


@tool
def attach(container: str, terminal_id: str, profile: str | None = None,
           policy: Policy | None = None) -> dict[str, object]:
    """ONLY for known idle MCP Bash. Sends a probe. Prefer resume for saved sessions."""
    return create(container, resolve(profile), checked(terminal_id), policy)


@tool
def list_saved(profile: str | None = None) -> list[dict[str, object]]:
    """List local recovery records without connecting. Last known state may be stale."""
    return saved(resolve(profile))


@tool
def resume(container: str, terminal_id: str, record_id: str,
           profile: str | None = None, policy: Policy | None = None) -> dict[str, object]:
    """Rejoin via a saved replay marker without sending input. Drain any replay with write_stdin."""
    if not record_id:
        raise ToolError("Supply record_id from list_saved.")
    return create(container, resolve(profile), checked(terminal_id), policy, record_id)


@tool
def forget_saved(terminal_id: str, record_id: str, profile: str | None = None) -> dict[str, object]:
    """Forget a stale local record only. Never closes a remote terminal."""
    profile = resolve(profile)
    record = Record(profile, checked(terminal_id))
    try:
        record.load(record_id)
        record.forget()
        return dict(profile=profile, terminal_id=terminal_id, status="forgotten")
    finally:
        record.release()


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
                     policy=s.policy, background=s.background, record_id=s.record.data["record_id"],
                     status=s.state, observing=s.observed, unread_chars=len(s.buffer)) for k, s in sessions.items()
                if profile is None or s.pty.profile == profile]


@tool
def set_policy(session_id: str, policy: Policy, profile: str | None = None) -> dict[str, object]:
    """Change the shutdown policy of an attached session without restarting it."""
    if session_id.startswith("ttyd-"):
        return brokers.call(session_id, "set_policy", profile, policy=policy)
    s = lookup(session_id, profile)
    with s.lock:
        if s.stop.is_set():
            raise ToolError("Session disconnected")
        s.record.save(policy=policy)
        s.policy = policy
        return dict(profile=s.pty.profile, session_id=session_id, policy=policy)


@tool
def observe(session_id: str, profile: str | None = None,
            enabled: bool = True) -> dict[str, object]:
    """Open a read-only Windows Terminal split for live commands and output. Disable to stop.
    Targets the most recently active window. For ttyd, reopen or stop viewing without ending the terminal.
    """
    if session_id.startswith("ttyd-"):
        return brokers.call(session_id, "observe", profile, enabled=enabled)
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
    if session_id.startswith("ttyd-"):
        return brokers.call(session_id, "run", profile, text=command, wait=yield_time_ms, limit=max_chars)
    s = lookup(session_id, profile)
    return dict(s.run(command, yield_time_ms, max_chars), profile=s.pty.profile)


@tool
def write_stdin(session_id: str, chars: str = "", yield_time_ms: int = 1000,
                max_chars: int = 32000, profile: str | None = None) -> dict[str, object]:
    """Poll with empty chars or send raw input to running work. CR enters, Ctrl+C interrupts."""
    if session_id.startswith("ttyd-"):
        return brokers.call(session_id, "write", profile, text=chars, wait=yield_time_ms, limit=max_chars)
    s = lookup(session_id, profile)
    return dict(s.write(chars, yield_time_ms, max_chars), profile=s.pty.profile)


def remove(sid, terminate, profile):
    if sid.startswith("ttyd-"):
        return brokers.call(sid, "close" if terminate else "disconnect", profile)
    s = lookup(sid, profile)
    with s.lock, registry:
        if sessions.get(sid) is not s:
            raise ToolError("Session already removed")
        if terminate and s.stop.is_set():
            raise ToolError("Cannot safely delete a disconnected terminal. Use disconnect.")
        del sessions[sid]
        finish(s, terminate)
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
