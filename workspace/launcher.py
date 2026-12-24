#!/usr/bin/env python3
"""Exec native CLIs unchanged, publishing only verified local Rex ownership."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from worker import AGENTS, atomic_json, digest, locked, private_directory

MODULE = Path(__file__).resolve().parent
UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
MANAGED_ENV = (
    "REX_SESSION", "REX_WORKSPACE_OMP", "REX_WORKSPACE_SCAN_DIR", "REX_WORKSPACE_STATE_DIR",
    "REX_WORKSPACE_PYTHON", "REX_WORKSPACE_REX", "REX_SIDEBAR_AGY_ROOT",
    "REX_SIDEBAR_AGY_PID", "REX_SIDEBAR_AGY_TOKEN",
)
NONINTERACTIVE = {
    "omp": {"__complete", "acp", "agents", "anonymize", "auth", "auth-broker", "auth-gateway", "bash", "bench",
            "browser-relay", "cleanse", "clip", "collab", "commit", "completions", "compress", "config",
            "dry-balance", "find", "help", "if-bench", "images", "img", "install", "login", "models", "play",
            "plugin", "plugins", "predict", "ps", "q", "read", "render", "rex-view", "say", "search", "session",
            "setup", "sh", "share", "shell", "skill", "skills", "ssh", "stats", "stream", "tiny-models", "token",
            "toks", "ttsr", "update", "usage", "web-search", "worktree", "wt", "zsh"},
    "codex": {"a", "apply", "app", "app-server", "archive", "cloud", "completion", "debug", "delete",
              "doctor", "e", "exec", "exec-server", "features", "help", "login", "logout", "mcp",
              "migrate-nfs-db", "migrate-rollouts", "plugin", "queue", "remote-control", "review", "sandbox",
              "unarchive", "update"},
    "agy": {"acp", "agent", "agents", "changelog", "help", "install", "mcp", "mic-serve", "models",
            "plugin", "plugins", "remote-control", "update"},
    "pi": {"install", "remove", "uninstall", "update", "list", "config", "auth", "mcp", "help"},
    "claude": {"agents", "attach", "auth", "auto-mode", "doctor", "gateway", "help", "import", "install",
               "kill", "logs", "mcp", "plugin", "plugins", "purge", "respawn", "rm", "setup-token", "stop",
               "ultrareview", "update", "upgrade"},
    "opencode": {"acp", "agent", "attach", "auth", "completion", "db", "debug", "export", "github", "help",
                 "import", "mcp", "models", "plug", "plugin", "pr", "providers", "run", "serve", "session",
                 "stats", "uninstall", "upgrade", "web"},
}
# Only interpretation for sidebar metadata/eligibility; native argv is never rewritten.
VALUE_FLAGS = {
    "omp": {"--cwd", "--config", "--add-dir", "--mode", "--fork", "--provider", "--model", "--models",
            "--api-key", "--thinking", "--session", "--session-dir", "--profile", "--alias", "--system-prompt",
            "--append-system-prompt", "--extension", "--skill", "--tools", "--export", "--goal", "--restore",
            "--plan", "--theme", "--rules", "--prompt-template", "-m", "-e"},
    "codex": {"--config", "-c", "--enable", "--disable", "--remote", "--remote-auth-token-env", "--image",
              "-i", "--model", "-m", "--local-provider", "--profile", "-p", "--sandbox", "-s", "--cd", "-C",
              "--add-dir", "--ask-for-approval", "-a"},
    "agy": {"--add-dir", "--agent", "--conversation", "-r", "--resume", "--effort", "--input-format",
            "--json-schema", "--log-file", "--mode", "--model", "--output-format", "--print-timeout",
            "--project", "--settings", "--prompt-interactive", "-i"},
    "pi": {"--provider", "--model", "--api-key", "--system-prompt", "--append-system-prompt", "--mode",
           "--session", "--session-id", "--fork", "--session-dir", "--name", "-n", "--models", "--tools", "-t",
           "--exclude-tools", "-xt", "--thinking", "--export", "--extension", "-e", "--skill",
           "--prompt-template", "--theme", "--use-theme", "--tui-mode"},
    "claude": {"--agent", "--agents", "--append-system-prompt", "--append-system-prompt-file", "--autocompact",
               "--debug-file", "--effort", "--fallback-model", "--input-format", "--json-schema",
               "--max-budget-usd", "--model", "--name", "-n", "--output-format", "--permission-mode",
               "--permission-prompts", "--plugin-dir", "--plugin-url", "--remote-control-session-name-prefix",
               "--session-id", "--setting-sources", "--settings", "--system-prompt", "--system-prompt-file",
               "--system-prompt-snapshot"},
    "opencode": {"--agent", "--hostname", "--log-level", "--mdns-domain", "--model", "-m", "--port",
                 "--prompt", "--replay-limit", "--session", "-s"},
}
CLAUDE_OPTIONAL_VALUES = {"-d", "--debug", "--from-pr", "--prompt-suggestions", "--remote-control", "-r", "--resume"}
CLAUDE_LIST_VALUES = {"--add-dir", "--allowed-tools", "--allowedTools", "--betas", "--disallowed-tools",
                      "--disallowedTools", "--file", "--mcp-config", "--tools"}
CLAUDE_OTHER_WORKSPACE = {"--bg", "--background", "--cloud", "--desktop", "--environment", "--teleport",
                          "--tmux", "-w", "--worktree"}


def clean_environment(environment):
    result = dict(environment)
    for key in MANAGED_ENV:
        result.pop(key, None)
    return result


def rex_environment(environment):
    result = dict(environment)
    for key in ("REX_SESSION", "REX_CLIENT"):
        result.pop(key, None)
    return result


def _safe_getcwd(environment=None):
    try:
        return os.getcwd()
    except OSError:
        env = os.environ if environment is None else environment
        pwd = env.get("PWD", "") if hasattr(env, "get") else ""
        if isinstance(pwd, str) and os.path.isabs(pwd) and "\0" not in pwd:
            return os.path.normpath(pwd)
        home = str(Path.home())
        return home if os.path.isabs(home) and "\0" not in home else "/"


def _resolve_arg_path(value, base_cwd):
    expanded = os.path.expanduser(value)
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    try:
        return os.path.abspath(expanded)
    except OSError:
        return os.path.normpath(os.path.join(base_cwd, expanded))


def _subprocess_safe_cwd():
    try:
        os.getcwd()
        return None
    except OSError:
        home = str(Path.home())
        return home if os.path.isdir(home) else "/"


def own_rex(rex, environment):
    """An inherited session is never evidence that this terminal owns a pane."""
    anchor = environment.get("REX_BLOCK", "")
    if not re.fullmatch("block:" + UUID, anchor) or any(environment.get(k) for k in ("TMUX", "STY", "ZELLIJ")):
        return None
    server = environment.get("REX_SERVER")
    if server and not server.startswith("unix:///"):
        return None  # Do not connect to a remote or ambiguous endpoint.
    safe_cwd = _subprocess_safe_cwd()
    extra = {"cwd": safe_cwd} if safe_cwd else {}
    result = subprocess.run([rex, "--autostart=false", "--timeout", "2s", "whoami", "--json"],
                            env=rex_environment(environment), capture_output=True, text=True, timeout=3, check=True,
                            **extra)
    identity = json.loads(result.stdout)
    if not isinstance(identity, dict):
        return None
    session = identity.get("session_id", "")
    endpoint = identity.get("endpoint", "")
    if (identity.get("block_id") != anchor or not isinstance(endpoint, str) or not endpoint.startswith("unix://")
            or not isinstance(session, str) or not re.fullmatch("session:" + UUID, session)):
        return None
    return session, anchor


def invocation(provider, arguments, *, observed_cwd=None, environment=None):
    """Return interactive eligibility and the CLI's declared initial cwd."""
    cwd = observed_cwd or _safe_getcwd(environment)
    interactive = True
    first_positional = True
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            if provider == "opencode" and first_positional and index + 1 < len(arguments):
                return False, cwd  # Do not guess a path from opaque arguments.
            break
        key, equal, value = argument.partition("=")
        if key in ("-h", "--help", "-V", "--version") or (provider in ("omp", "pi", "claude", "opencode") and key == "-v"):
            interactive = False
        if provider in ("omp", "agy", "pi") and (key in ("--print", "-p", "--export", "--no-ui")
                                              or provider == "agy" and key == "--prompt"):
            interactive = False
        if provider == "omp" and key == "--mode":
            interactive = False
        if provider == "pi" and key == "--list-models":
            interactive = False
        if provider == "claude":
            if (key in CLAUDE_OTHER_WORKSPACE or key == "--print" or re.match(r"^-[cdvh]*[pw]", key)):
                return False, cwd
            if key in CLAUDE_OPTIONAL_VALUES or key in CLAUDE_LIST_VALUES:
                while not equal and index + 1 < len(arguments) and not arguments[index + 1].startswith("-"):
                    index += 1
                    if key in CLAUDE_OPTIONAL_VALUES:
                        break
        if provider == "opencode" and key == "--cors":
            while not equal and index + 1 < len(arguments) and not arguments[index + 1].startswith("-"):
                index += 1
        elif key in VALUE_FLAGS[provider]:
            if not equal:
                index += 1
                value = arguments[index] if index < len(arguments) else ""
            if provider == "pi" and (not value or key == "--mode" and value != "text"):
                interactive = False
            if (provider == "omp" and key == "--cwd") or (provider == "codex" and key in ("-C", "--cd")):
                cwd = _resolve_arg_path(value, cwd)
        elif provider == "codex" and argument.startswith("-C") and len(argument) > 2:
            cwd = _resolve_arg_path(argument[2:], cwd)
        elif provider in ("omp", "agy", "pi") and argument.startswith("-p") and not argument.startswith("--"):
            interactive = False
        elif not argument.startswith("-") and first_positional:
            interactive = interactive and argument not in NONINTERACTIVE[provider]
            if provider == "opencode" and interactive and observed_cwd is None:
                cwd = _resolve_arg_path(argument, cwd)
                interactive = os.path.isdir(cwd)
            first_positional = False
        index += 1
    return interactive, cwd


def wrapper(path):
    resolved = path.resolve()
    if path.name == "rex-sidebar" or resolved.name == "rex-sidebar" or resolved == Path(__file__).resolve():
        return True
    with path.open("rb") as stream:
        header = stream.read(8192)
    if not header.startswith(b"#!"):
        return path.name in ("rex-omp", "rex-codex") or resolved.name in ("rex-omp", "rex-codex")
    if any(marker in header for marker in (b"launcher.py", b"codex_bridge.py", b"rex-sidebar")):
        return True
    # A retained native OMP runtime's launcher is its supported rex-view entry,
    # not a recursive sidebar wrapper. Keep using its pinned native lifecycle.
    if b"# Managed by rex-omp fork\n" in header and b"/scripts/rex.py __entry " in header:
        return False
    # Skip the older generic PATH `omp` shim, which chooses another workspace.
    return (path.name in ("rex-omp", "rex-codex") or resolved.name in ("rex-omp", "rex-codex")
            or b"rex-omp" in header)


def native_binary(provider, explicit=None):
    candidates = [explicit] if explicit else [str(Path(item) / provider) for item in os.get_exec_path()]
    for candidate in candidates:
        expanded = Path(candidate).expanduser()
        if expanded.is_absolute():
            path = expanded
        else:
            try:
                path = expanded.absolute()
            except OSError:
                if explicit:
                    raise FileNotFoundError("native " + provider + " executable is unavailable: " + explicit) from None
                continue
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        if wrapper(path):
            if explicit:
                raise ValueError("native executable must not be a Rex wrapper: " + str(path))
            continue
        return str(path)
    raise FileNotFoundError("native " + provider + " executable is unavailable" + (": " + explicit if explicit else " on PATH"))


def native_omp(binary, environment):
    try:
        result = subprocess.run([binary, "rex-view", "--help"], env=clean_environment(environment),
                                capture_output=True, text=True, timeout=5, check=False)
        return result.returncode == 0 and "--root" in result.stdout and "--module" in result.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def publish(provider, binary, scan_dir, ownership, cwd, environment):
    width = environment.get("REX_WORKSPACE_WIDTH") or "20"
    if not re.fullmatch(r"[0-9]+", width) or not 15 <= int(width) <= 35:
        raise ValueError("REX_WORKSPACE_WIDTH must be an integer from 15 to 35")
    scan_dir = private_directory(scan_dir, create=True)
    session, anchor = ownership
    pid = os.getpid()
    identity = str(uuid.uuid4())
    root = private_directory(scan_dir / f"rsv-{os.getuid()}-{pid}-{digest(anchor)[:10]}", create=True)
    config_home = Path(environment.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config_home.is_absolute():
        config_home = Path.home() / ".config"
    source = {"v": 3, "provider": "omp-cli" if provider == "omp" else provider, "pid": pid,
              "session": session, "anchor": anchor, "sessionId": identity, "taskId": identity,
              "main": {"cwd": cwd}, "nativeExecutable": binary, "configHome": str(config_home.resolve()),
              "commandPath": os.pathsep.join(item for item in os.get_exec_path(environment) if os.path.isabs(item)),
              "agents": [], "closed": False, "display": {"action": "show", "seq": 0, "width": int(width)}}
    atomic_json(root, "root.json", source)
    return root, identity


def has_option(arguments, option):
    return any(argument == option or argument.startswith(option + "=") for argument in arguments)


def forward_request(options, arguments):
    from worker import main as worker_main
    forwarded = list(arguments)
    if not has_option(forwarded, "--root"):
        session, anchor = has_option(forwarded, "--session"), has_option(forwarded, "--anchor")
        if session != anchor:
            raise ValueError("explicit requests require both --session and --anchor")
        if not session:
            ownership = own_rex(options.rex, os.environ)
            if ownership is None:
                raise ValueError("request requires an owned local Rex pane or explicit --root/--session and --anchor")
            forwarded += ["--session", ownership[0], "--anchor", ownership[1]]
    if not has_option(forwarded, "--view"):
        forwarded += ["--view", "panel"]
    return worker_main(["request", "--module", str(MODULE), "--state-dir", str(options.state_dir), *forwarded])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="rex-sidebar", description=__doc__)
    parser.add_argument("--rex", required=True)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--scan-dir", required=True, type=Path)
    for provider in AGENTS:
        parser.add_argument("--" + provider + "-bin")
    parser.add_argument("command", choices=(*AGENTS, "scripts", "request", "settings", "open-link"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    arguments = options.arguments[1:] if options.arguments[:1] == ["--"] else options.arguments
    try:
        if not os.path.isabs(options.rex) or not options.state_dir.is_absolute() or not options.scan_dir.is_absolute():
            raise ValueError("Rex, state and source paths must be absolute")
        if options.command == "scripts":
            from worker import main as worker_main
            return worker_main(["scripts", *arguments])
        if options.command == "request":
            return forward_request(options, arguments)
        if options.command == "settings":
            from worker import main as worker_main
            return worker_main(["settings", "--module", str(MODULE), "--state-dir", str(options.state_dir), *arguments])
        if options.command == "open-link":
            if len(arguments) != 1:
                raise ValueError("usage: rex-sidebar open-link URL")
            from path_links import main as links_main
            return links_main(["--rex", options.rex, "--module", str(MODULE), "--url", arguments[0]])
        provider = options.command
        binary = native_binary(provider, getattr(options, provider + "_bin"))
        environment = clean_environment(os.environ)
        try:
            interactive, cwd = invocation(provider, arguments, environment=environment)
            if interactive and sys.stdin.isatty() and sys.stdout.isatty():
                ownership = own_rex(options.rex, environment)
                if ownership:
                    environment.update(REX_SESSION=ownership[0], REX_WORKSPACE_SCAN_DIR=str(options.scan_dir),
                                       REX_WORKSPACE_STATE_DIR=str(options.state_dir), REX_WORKSPACE_REX=options.rex,
                                       REX_WORKSPACE_PYTHON=sys.executable)
                    if provider == "omp" and native_omp(binary, environment):
                        environment["REX_WORKSPACE_OMP"] = binary
                    else:
                        root, identity = publish(provider, binary, options.scan_dir, ownership, cwd, environment)
                        if provider == "agy":
                            environment.update(REX_SIDEBAR_AGY_ROOT=str(root), REX_SIDEBAR_AGY_PID=str(os.getpid()),
                                               REX_SIDEBAR_AGY_TOKEN=identity)
                        try:
                            if not locked(options.state_dir):
                                safe_cwd = _subprocess_safe_cwd()
                                popen_extra = {"cwd": safe_cwd} if safe_cwd else {}
                                subprocess.Popen(
                                    [sys.executable, "-B", str(MODULE / "worker.py"), "start",
                                     "--module", str(MODULE), "--rex", options.rex, "--python", sys.executable,
                                     "--state-dir", str(options.state_dir), "--scan-dir", str(options.scan_dir)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True, close_fds=True, **popen_extra,
                                )
                        except (OSError, ValueError):
                            pass
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print("rex-sidebar: sidebar unavailable: " + str(error), file=sys.stderr)
            environment = clean_environment(environment)
        # No child process, shell, extra PTY, model/auth/profile/permission settings, or cwd mutation.
        os.execve(binary, [binary, *arguments], environment)
    except FileNotFoundError as error:
        print("rex-sidebar: " + str(error), file=sys.stderr)
        return 127
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("rex-sidebar: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
