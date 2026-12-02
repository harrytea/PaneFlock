"""Read-only Router identity attestation when Herdr SessionStart data is absent.

Verify a dialogue against the exact foreground process in the requested pane.
"""

import os
from pathlib import Path
import stat
import uuid


class IdentityError(ValueError):
    pass


def _gate(herdr):
    try:
        herdr.ensure_context()
    except (ValueError, RuntimeError) as error:
        raise IdentityError("Herdr context gate denied: " + str(error)) from error


def _session(agent):
    raw = agent.get("agent_session")
    if raw is None or raw == {}:
        return None
    if (not isinstance(raw, dict) or raw.get("agent") != "codex" or
            raw.get("kind") != "id"):
        raise IdentityError("Invalid/conflicting Herdr Session metadata; native fallback refused")
    try:
        return str(uuid.UUID(raw.get("value", "")))
    except (ValueError, TypeError, AttributeError):
        raise IdentityError("Invalid Herdr Session UUID; native fallback refused") from None


def verify_native_router(herdr, agent, thread_id, origin):
    # Lazy import avoids an import-time CLI/runtime/activation cycle and I/O.
    from super_agent.activate import _read_origin
    from super_agent.foreground import fresh_tui, resumed_uuid

    _gate(herdr)
    thread_id = str(uuid.UUID(thread_id))
    if agent.get("agent") != "codex":
        raise IdentityError("Router is not a live Codex Agent")
    session = _session(agent)
    if session is not None and session != thread_id:
        raise IdentityError("Herdr Session conflicts with native UUID; fallback refused")
    if (not isinstance(origin, dict) or type(origin.get("pid")) is not int or
            origin["pid"] <= 0 or not isinstance(origin.get("start_time"), str) or
            not origin["start_time"] or not isinstance(origin.get("context"), dict)):
        raise IdentityError("Missing native process identity proof")
    path = Path("/proc") / str(origin["pid"])
    try:
        fresh = _read_origin(path, thread_id)
    except (OSError, ValueError, IndexError):
        fresh = None
    if fresh != origin:
        raise IdentityError("Native Router process changed or is unavailable")
    context = origin["context"]
    if context.get("HERDR_ENV") != "1":
        raise IdentityError("Native context is not Herdr-managed")
    env = getattr(herdr, "env", {})
    socket_path = context.get("HERDR_SOCKET_PATH")
    if (not isinstance(socket_path, str) or not socket_path or
            env.get("HERDR_SOCKET_PATH") != socket_path):
        raise IdentityError("Native Router belongs to a different Herdr endpoint")
    endpoint = Path(socket_path)
    try:
        safe_endpoint = (endpoint.is_absolute() and not endpoint.is_symlink() and
                         stat.S_ISSOCK(endpoint.stat().st_mode) and endpoint.stat().st_uid == os.getuid())
    except OSError as error:
        raise IdentityError("Native Herdr endpoint is unavailable: " + str(error)) from error
    if not safe_endpoint:
        raise IdentityError("Native Herdr endpoint ownership/type is unconfirmed")
    for field, key in (("pane_id", "HERDR_PANE_ID"), ("tab_id", "HERDR_TAB_ID"),
                       ("workspace_id", "HERDR_WORKSPACE_ID")):
        if not context.get(key) or agent.get(field) != context[key]:
            raise IdentityError("Native Router Pane/Tab/workspace changed")
    info = herdr.process_info(agent["pane_id"])
    if (info.get("pane_id") != agent["pane_id"] or
            info.get("foreground_process_group_id") != origin["pid"] or
            info.get("shell_pid") == origin["pid"]):
        raise IdentityError("Native Codex is not the confirmed foreground process group leader")
    processes = info.get("foreground_processes", [])
    proof = origin.get("proof", {}).get("kind")
    matching = [p for p in processes if p.get("pid") == origin["pid"] and
                (fresh_tui(p.get("argv", [])) if proof else resumed_uuid(p.get("argv", [])) == thread_id)]
    if len(matching) != 1:
        raise IdentityError("Live Pane process does not uniquely match the verified native frontend")
    try:
        after = _read_origin(path, thread_id)
    except (OSError, ValueError, IndexError):
        after = None
    if after != origin:
        raise IdentityError("Native Router changed during identity verification")
    return {"identity_source": "native_foreground_" + (proof or "resume"), "native_origin": origin}


def locate_router(herdr, thread_id, native_origin=None):
    _gate(herdr)
    thread_id = str(uuid.UUID(thread_id))
    agents = herdr.agents()
    matches = []
    for agent in agents:
        if agent.get("agent") != "codex":
            continue
        try:
            sid = _session(agent)
        except IdentityError:
            # Metadata of unrelated agents must not deny this Router. The
            # selected native Pane, if any, is checked strictly below.
            continue
        if sid == thread_id:
            matches.append(agent)
    if native_origin is not None:
        if not isinstance(native_origin, dict) or not isinstance(native_origin.get("context"), dict):
            raise IdentityError("Invalid native Router proof")
        pane = native_origin.get("context", {}).get("HERDR_PANE_ID")
        candidates = [a for a in agents if a.get("pane_id") == pane]
        if len(candidates) != 1:
            raise IdentityError("Native Router is missing, moved, or ambiguous")
        agent = candidates[0]
        # A shared app-server can leave this UUID in a foreign Pane's hook
        # record. Such records do not identify the current foreground native
        # process and cannot redirect an explicitly pinned, verified proof.
        # Conflicting metadata ON the target Pane still fails below.
        return agent, verify_native_router(herdr, agent, thread_id, native_origin)
    caller_pane = getattr(herdr, "env", {}).get("HERDR_PANE_ID")
    caller = [a for a in agents if a.get("pane_id") == caller_pane and a.get("agent") == "codex"]
    if len(caller) == 1 and _session(caller[0]) is None and matches:
        from super_agent.activate import discover_origin
        origin = discover_origin(thread_id)
        if origin["context"].get("HERDR_PANE_ID") != caller_pane:
            raise IdentityError("Native proof does not belong to the calling Pane")
        return locate_router(herdr, thread_id, origin)
    if len(matches) > 1:
        raise IdentityError("Router UUID matches multiple Herdr Agents")
    if matches:
        if sum(a.get("pane_id") == matches[0].get("pane_id") for a in agents) != 1:
            raise IdentityError("Router Pane has duplicate/conflicting Agent records")
        return matches[0], {"identity_source": "herdr_session"}
    # Discovery is allowed only inside genuine context, never by UI focus/cwd.
    if not getattr(herdr, "env", {}).get("HERDR_SOCKET_PATH"):
        raise IdentityError("Router has no Session metadata or native endpoint context")
    caller_pane = herdr.env.get("HERDR_PANE_ID")
    for candidate in agents:
        if candidate.get("pane_id") == caller_pane and candidate.get("agent") == "codex":
            sid = _session(candidate)
            if sid is not None and sid != thread_id:
                raise IdentityError("Caller Pane has a conflicting Herdr Session; fallback refused")
    from super_agent.activate import discover_origin
    try:
        origin = discover_origin(thread_id)
    except (ValueError, OSError) as error:
        raise IdentityError("No independently verifiable native Router: " + str(error)) from error
    return locate_router(herdr, thread_id, origin)
