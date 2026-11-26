#!/usr/bin/env python3
"""Enroll only the exact, already-running agent foreground of a Rex pane."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

from worker import LEGACY_SOURCE_PARENT, ROOT_PATTERN, digest, private_directory, read_json

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
NO_WORKSPACE = "no unique workspace matches this session/block"


def absolute(value):
    return isinstance(value, str) and os.path.isabs(value) and "\0" not in value


def local_directory(path, create=False):
    if not Path(path).is_absolute():
        raise ValueError("directory must be absolute: " + str(path))
    return private_directory(path, create=create)

def rex_call(binary, environment, *arguments):
    clean = dict(environment)
    clean.pop("REX_SESSION", None)
    clean.pop("REX_CLIENT", None)
    result = subprocess.run([binary, "--autostart=false", "--timeout", "2s", *arguments],
                            env=clean, capture_output=True, text=True, timeout=3)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Rex inspection failed")
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("invalid Rex inspection response")
    return value


def foreground(binary, session, anchor, environment):
    info = rex_call(binary, environment, "block", "inspect", "-s", session, anchor, "--json")
    block = info.get("block", {})
    if (info.get("session_id") != session or block.get("block_id") != anchor
            or block.get("creator_name") != "com.superlogical.terminal"
            or not re.fullmatch("window:" + UUID, block.get("window_id", ""))
            or block.get("placement") != "placed"):
        raise ValueError("pane session/anchor ownership changed or is not a placed terminal")
    process = rex_call(binary, environment, "block", "call", "-s", session, "-b", anchor, "process")
    owner = process.get("foreground")
    if (not isinstance(owner, dict) or type(owner.get("pid")) is not int or owner["pid"] <= 0
            or owner.get("user_id") != os.getuid() or process.get("last_exit") is not None):
        raise ValueError("pane has no running foreground owned by this account")
    path = owner.get("path")
    if not absolute(path) or not Path(path).is_file() or not os.access(path, os.X_OK):
        raise ValueError("foreground executable is not an available absolute path")
    name = Path(path).name.lower()
    provider = {"codex": "codex", "agy": "agy", "antigravity": "agy", "omp": "omp-cli"}.get(name)
    script = owner.get("script")
    if script is not None:
        # A script named like a CLI is not evidence when a shell is running it.
        provider = None
        if absolute(script):
            script_path = Path(script)
            home = Path.home()
            if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", name) and script in {
                    str(home / ".local/bin/agy"), str(home / ".gemini/antigravity-cli/omp-theme.py")}:
                # Rex reports the already-executed script path, even after a wrapper cutover.
                provider = "agy"
            elif name in {"node", "nodejs", "bun"}:
                provider = {"codex": "codex", "codex.js": "codex", "agy": "agy", "agy.js": "agy",
                            "omp": "omp-cli", "omp.js": "omp-cli"}.get(script_path.name)
                if str(script_path).endswith("/packages/coding-agent/src/cli.ts"):
                    provider = "omp-cli"
    if provider is None:
        raise ValueError("foreground is not a recognized native Codex, AGY or OMP agent; ordinary terminals are not enrolled")
    cwd = owner.get("cwd")
    if not absolute(cwd) or not Path(cwd).is_dir() or not os.access(cwd, os.R_OK | os.X_OK):
        raise ValueError("foreground cwd is unavailable; no workspace was created")
    return block["window_id"], owner, provider


def same_owner(first, second):
    return (first[0], first[2], {key: first[1].get(key) for key in ("pid", "user_id", "path", "script", "cwd")}) == (
        second[0], second[2], {key: second[1].get(key) for key in ("pid", "user_id", "path", "script", "cwd")})


def matching_sources(scan, session, anchor):
    matches = []
    for root in scan.glob("rsv-*"):
        if not ROOT_PATTERN.fullmatch(root.name):
            continue
        try:
            source = read_json(private_directory(root) / "root.json")
            if (source.get("session") == session and source.get("anchor") == anchor
                    and not source.get("closed") and type(source.get("pid")) is int and source["pid"] > 0):
                os.kill(source["pid"], 0)
                matches.append(root)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return matches


def publish(scan, session, anchor, owner, provider, environment):
    name = f"rsv-{os.getuid()}-{owner['pid']}-{digest(anchor)[:10]}"
    root = scan / name
    # A native launcher may have created its directory but not yet root.json.
    # Never replace that publication, including native OMP's external /tmp root.
    if os.path.lexists(root) or os.path.lexists(LEGACY_SOURCE_PARENT / name):
        return None
    identity = str(uuid.uuid4())
    config = environment.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    if not absolute(config):
        config = str(Path.home() / ".config")
    command_path = os.pathsep.join(item for item in os.get_exec_path(environment) if absolute(item))
    if not command_path:
        raise ValueError("no absolute command PATH is available")
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        return None
    source = {"v": 3, "provider": provider, "pid": owner["pid"], "session": session, "anchor": anchor,
              "sessionId": identity, "taskId": identity, "main": {"cwd": owner["cwd"]},
              "nativeExecutable": owner.get("script") or owner["path"], "configHome": config,
              "commandPath": command_path, "agents": [], "closed": False,
              "display": {"action": "show", "seq": 0, "width": 20}}
    fd, temporary = tempfile.mkstemp(prefix=".publish-", dir=root)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(source, stream, ensure_ascii=False)
            stream.write("\n")
        # Exclusive, atomic publication even if a native source arrived meanwhile.
        os.link(temporary, root / "root.json", follow_symlinks=False)
    except FileExistsError:
        return None
    finally:
        os.unlink(temporary)
    return root


def show(module, state, session, anchor, environment):
    result = subprocess.run([sys.executable, "-B", str(module / "worker.py"), "request", "--module", str(module),
                             "--state-dir", str(state), "--session", session, "--anchor", anchor, "--view", "panel"],
                            input='{"type":"show"}\n', env=environment, capture_output=True, text=True, timeout=4)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Workspace request failed")


def enroll(module, binary, state, scan, session, anchor, environment):
    if not re.fullmatch("session:" + UUID, session) or not re.fullmatch("block:" + UUID, anchor):
        raise ValueError("exact Rex session and anchor IDs are required")
    if environment.get("REX_SERVER") and not environment["REX_SERVER"].startswith("unix:///"):
        raise ValueError("enrollment requires the local Unix Rex server")
    state = local_directory(state)
    scan = local_directory(scan, create=True)
    first = foreground(binary, session, anchor, environment)
    sources = matching_sources(scan, session, anchor)
    if len(sources) > 1:
        raise ValueError("multiple workspace sources already own this session/block; no source was created")
    # Reinspect immediately before publishing: never choose an ancestor or guessed PID.
    current = foreground(binary, session, anchor, environment)
    if not same_owner(first, current):
        raise ValueError("foreground owner changed during enrollment; retry Show Sidebar")
    if not sources:
        publish(scan, session, anchor, current[1], current[2], environment)
    deadline = time.monotonic() + 6
    while True:
        if len(matching_sources(scan, session, anchor)) > 1:
            raise ValueError("multiple workspace sources own this session/block; Show Sidebar was not retried")
        try:
            show(module, state, session, anchor, environment)
            return
        except ValueError as error:
            if str(error) != NO_WORKSPACE:
                raise
            if time.monotonic() >= deadline:
                raise ValueError("workspace enrollment is pending watcher discovery; retry Show Sidebar (" + str(error) + ")") from error
            time.sleep(0.15)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("module", "rex", "state-dir", "scan-dir", "session", "anchor"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    try:
        if not absolute(args.module) or not args.rex or "\0" in args.rex:
            raise ValueError("module must be absolute and Rex command must be nonempty")
        enroll(Path(args.module), args.rex, Path(args.state_dir), Path(args.scan_dir), args.session, args.anchor, dict(os.environ))
        return 0
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
