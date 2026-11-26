"""Publish project workspace metadata, then exec the unmodified Codex TUI."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from worker import atomic_json, digest, private_directory


def publish(rex, omp, agent_dir):
    anchor = os.environ.get("REX_BLOCK", "")
    if not re.fullmatch(r"block:[0-9a-fA-F-]{36}", anchor) or not sys.stdin.isatty() or not sys.stdout.isatty():
        return
    env = dict(os.environ)
    env.pop("REX_SESSION", None)
    identity = json.loads(subprocess.run([rex, "--autostart=false", "--timeout", "2s", "whoami", "--json"],
                                         env=env, capture_output=True, timeout=3, check=True).stdout)
    session = identity.get("session_id") or ""
    if (identity.get("block_id") != anchor or not identity.get("endpoint", "").startswith("unix://")
            or not re.fullmatch(r"session:[0-9a-fA-F-]{36}", session)):
        return  # A normal SSH shell does not own the inherited pane.
    default_width = os.environ.get("REX_WORKSPACE_WIDTH") or "20"
    if not re.fullmatch(r"[0-9]{2}", default_width) or not 15 <= int(default_width) <= 35:
        raise ValueError("REX_WORKSPACE_WIDTH must be an integer from 15 to 35")
    source_dir = Path(os.environ.get("REX_WORKSPACE_SCAN_DIR") or "/tmp")
    if not source_dir.is_absolute():
        raise ValueError("REX_WORKSPACE_SCAN_DIR must be absolute")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or "")
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    pid = os.getpid()
    identity = str(uuid.uuid4())
    root = private_directory(source_dir / f"rsv-{os.getuid()}-{pid}-{digest(anchor)[:10]}", create=True)
    atomic_json(root, "root.json", {
        "v": 3, "provider": "codex", "pid": pid, "session": session, "anchor": anchor,
        "sessionId": identity, "taskId": identity, "main": {"cwd": os.getcwd()},
        "ompExecutable": omp, "agentDir": agent_dir, "configHome": str(config_home.resolve()),
        "commandPath": os.pathsep.join(part for part in os.get_exec_path() if os.path.isabs(part)),
        "agents": [], "closed": False, "display": {"action": "show", "seq": 0, "width": int(default_width)},
    })


def main(rex, omp, agent_dir, args):
    parser = argparse.ArgumentParser(prog="rex-codex", description="Open Codex with the Rex workspace sidebar.")
    parser.add_argument("-C", "--cd", metavar="DIRECTORY", help="open an existing project or worktree")
    parser.add_argument("prompt", nargs="?", help="optional initial Codex prompt")
    options = parser.parse_args(args)
    codex = shutil.which("codex")
    if not codex:
        parser.exit(127, "rex-codex: codex is not on PATH.\n")
    try:
        if options.cd:
            os.chdir(os.path.expanduser(options.cd))
    except OSError as error:
        parser.exit(1, f"rex-codex: {error}\n")
    try:
        publish(rex, omp, agent_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"rex-codex: workspace not started: {error}", file=sys.stderr)
    native_args = [] if options.prompt is None else ["--", options.prompt]
    os.execv(codex, [codex, *native_args])


if __name__ == "__main__":
    main(*sys.argv[1:4], sys.argv[4:])
