#!/usr/bin/env python3
"""Enroll only the verified coding-agent foreground of a Rex pane."""

import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
import uuid

from worker import (LEGACY_SOURCE_PARENT, ROOT_PATTERN, adopt, adoption_path, alive, digest,
                    locked, private_directory, read_json, read_preferences, register_pending_native,
                    start as start_watcher, validate_adopted_source, validate_source)
from launcher import invocation

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
NO_WORKSPACE = "no unique workspace matches this session/block"
PI_PACKAGES = {"@earendil-works/pi-coding-agent", "@mariozechner/pi-coding-agent"}
OMP_PACKAGES = {"@oh-my-pi/pi-coding-agent"}
CODEX_PACKAGES = {"@openai/codex"}
PI_SCRIPTS = ("dist/cli.js", "dist/bundle/cli.js", "dist/bun/cli.js")
BREW_PREFIXES = (Path("/opt/homebrew"), Path("/usr/local"))
OMP_CLI = "source/packages/coding-agent/src/cli.ts"


def _under_brew(path, *families):
    for prefix in BREW_PREFIXES:
        resolved_prefix = prefix.resolve() if prefix.exists() else prefix
        if path.parent == resolved_prefix / "bin" or path.parent == prefix / "bin":
            return True
        for family in families:
            if path.is_relative_to(resolved_prefix / family) or path.is_relative_to(prefix / family):
                return True
    return False


def is_rex_omp_runtime(owner):
    script = owner.get("script")
    if not absolute(script):
        return False
    path = Path(owner["path"]).resolve()
    if path.name != "bun":
        return False
    runtimes = Path.home() / ".local/share/rex-omp/runtimes"
    resolved_runtimes = runtimes.resolve() if runtimes.exists() else runtimes
    resolved_script = Path(script).resolve()
    for base in (runtimes, resolved_runtimes):
        if resolved_script.is_relative_to(base) and resolved_script.relative_to(base).parts[1:] == Path(OMP_CLI).parts:
            return True
    return False


def omp_package_entry(path):
    """Recognize installed official @oh-my-pi/pi-coding-agent JS/TS scripts."""
    try:
        resolved = Path(path).resolve()
        if not resolved.is_file():
            return False
    except OSError:
        return False
    for ancestor in resolved.parents:
        metadata = ancestor / "package.json"
        if not metadata.is_file():
            continue
        try:
            if metadata.stat().st_size > 1024 * 1024:
                return False
            package = json.loads(metadata.read_text())
            if isinstance(package, dict) and package.get("name") in OMP_PACKAGES:
                return True
        except (OSError, ValueError, TypeError):
            return False
        return False
    return False


def codex_package_entry(path):
    """Recognize installed official @openai/codex JS/TS scripts."""
    try:
        resolved = Path(path).resolve()
        if not resolved.is_file():
            return False
    except OSError:
        return False
    for ancestor in list(resolved.parents)[:6]:
        metadata = ancestor / "package.json"
        if not metadata.is_file():
            continue
        try:
            if metadata.stat().st_size > 1024 * 1024:
                return False
            package = json.loads(metadata.read_text())
            if not isinstance(package, dict):
                return False
            pkg_name = package.get("name")
            if pkg_name in CODEX_PACKAGES:
                return True
            if pkg_name:
                return False
        except (OSError, ValueError, TypeError):
            return False
    return False


def automatic_provider(owner):
    """Recognize release families without depending on their version directory."""
    path = Path(owner["path"]).resolve()
    home = Path.home()
    resolved_home = home.resolve() if home.exists() else home
    script = owner.get("script")
    if is_rex_omp_runtime(owner):
        return "omp-cli"
    if script is not None:
        if not absolute(script):
            return None
        resolved_script = Path(script).resolve()
        name = path.name.lower()
        if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", name):
            allowed = {base / rel for base in (home, resolved_home)
                       for rel in (".local/bin/agy", ".gemini/antigravity-cli/omp-theme.py")}
            if Path(script) in allowed or resolved_script in {item.resolve() for item in allowed}:
                return "agy"
        if name in {"node", "nodejs", "bun"}:
            if pi_entry(script):
                return "pi"
            if omp_package_entry(script):
                return "omp-cli"
            if codex_package_entry(script):
                return "codex"
        return None
    if path.name == "codex":
        if (any(path.is_relative_to(base / ".codex/packages/standalone")
                or path.is_relative_to(base / ".local/share/codex")
                or path.parent in (base / ".local/bin", base / ".bun/bin", base / ".cargo/bin")
                for base in (home, resolved_home))
                or _under_brew(path, "Cellar/codex", "Caskroom/codex")
                or re.search(r"/node_modules/@openai/codex(?:-[^/]+)?/", str(path))
                or str(path).startswith(("/Applications/Codex.app/", "/Applications/ChatGPT.app/"))):
            return "codex"
    if path.name in ("agy", "antigravity"):
        if (_under_brew(path, "Cellar/antigravity-cli", "Caskroom/antigravity-cli", "Caskroom/agy")
                or any(path.parent == base / ".local/bin"
                       or path.is_relative_to(base / ".antigravity")
                       or path.is_relative_to(base / ".gemini/antigravity-cli")
                       for base in (home, resolved_home))):
            return "agy"
    if path.name in ("claude", "claude.exe"):
        if (_under_brew(path, "Cellar/claude", "Cellar/claude-code", "Caskroom/claude", "Caskroom/claude-code")
                or any(path.parent == base / ".local/bin"
                       or path.is_relative_to(base / ".claude")
                       or path.is_relative_to(base / ".local/share/claude")
                       for base in (home, resolved_home))
                or "/node_modules/@anthropic-ai/claude-code/" in str(path)):
            return "claude"
    if re.fullmatch(r"\d+\.\d+\.\d+", path.name) and any(
            path.parent == base / ".local/share/claude/versions" for base in (home, resolved_home)):
        return "claude"
    if path.name == "opencode":
        if (_under_brew(path, "Cellar/opencode", "Caskroom/opencode")
                or any(path.parent in (base / ".opencode/bin", base / ".local/bin", base / ".bun/bin")
                       or path.is_relative_to(base / ".opencode")
                       for base in (home, resolved_home))
                or re.search(r"/node_modules/opencode(?:-[^/]+)?/", str(path))):
            return "opencode"
    if path.name == "omp":
        if (_under_brew(path, "Cellar/omp", "Caskroom/omp", "Cellar/oh-my-pi", "Caskroom/oh-my-pi")
                or any(path.parent in (base / ".local/bin", base / ".bun/bin")
                       or path.is_relative_to(base / ".omp")
                       for base in (home, resolved_home))
                or "/node_modules/@oh-my-pi/pi-coding-agent/" in str(path)):
            return "omp-cli"
    if pi_entry(path, compiled=True):
        return "pi"
    if path.name.lower() in {"node", "nodejs", "bun"} and owner.get("argv0") == "pi":
        return "pi"
    return None


def _same_agent_executable(executable, owner_path, provider):
    if not absolute(executable):
        return False
    try:
        if os.path.samefile(executable, owner_path):
            return True
    except OSError:
        pass
    if provider is None:
        return False
    if automatic_provider({"path": str(owner_path)}) != provider:
        return False
    return os.path.exists(executable) and automatic_provider({"path": str(executable)}) == provider


def verified_interactive(owner, provider):
    executable, argv = process_arguments(owner["pid"])
    if not _same_agent_executable(executable, owner["path"], provider) or not argv or not argv[0]:
        raise ValueError("Agent foreground arguments changed during inspection")
    if owner.get("script") is not None:
        if len(argv) < 2 or not argv[1]:
            raise ValueError("Agent foreground script arguments cannot be verified")
        script = Path(argv[1])
        if not script.is_absolute():
            if not absolute(owner.get("cwd")):
                raise ValueError("Agent foreground cwd is unavailable")
            script = Path(owner["cwd"]) / script
        if not os.path.samefile(script, owner["script"]):
            raise ValueError("Agent foreground script changed during inspection")
        arguments = argv[2:]
    else:
        arguments = argv[1:]
    cli_provider = "omp" if provider == "omp-cli" else provider
    if cli_provider == "codex" and any(arg.partition("=")[0] in ("--remote", "--worktree", "-w") for arg in arguments):
        raise ValueError("Codex invocation does not own a verified local checkout")
    if not invocation(cli_provider, arguments, observed_cwd=owner.get("cwd"))[0]:
        raise ValueError("This invocation is not interactive")
    return dict(owner, _arguments=digest(json.dumps(argv, ensure_ascii=True)))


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


def process_arguments(pid):
    """Read only the exact PID's argv; never parse ps's ambiguous shell text."""
    if sys.platform != "darwin":
        raise ValueError("Enrollment requires readable native macOS process arguments")
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    buffer = ctypes.create_string_buffer(1024 * 1024)
    size = ctypes.c_size_t(len(buffer))
    if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
        raise ValueError("Foreground arguments are unavailable")
    data = buffer.raw[:size.value]
    if len(data) < 5:
        raise ValueError("Foreground arguments are incomplete")
    count = struct.unpack_from("=i", data)[0]
    end = data.find(b"\0", 4)
    if not 0 < count <= 65536 or end < 0:
        raise ValueError("Foreground arguments are invalid")
    executable = os.fsdecode(data[4:end])
    start = end + 1
    while start < len(data) and data[start] == 0:
        start += 1
    fields = data[start:].split(b"\0", count)
    if len(fields) <= count:
        raise ValueError("Foreground arguments are incomplete")
    return executable, [os.fsdecode(value) for value in fields[:count]]


def pi_entry(path, compiled=False):
    """Recognize official installed layouts, not arbitrary files named cli.js."""
    path = Path(path).resolve()
    if not path.is_file():
        return False
    if compiled:
        if path.name != "pi":
            return False
        with path.open("rb") as stream:
            magic = stream.read(4)
        if magic not in {b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                         b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce", b"\xca\xfe\xba\xbe",
                         b"\xbe\xba\xfe\xca"}:
            return False
        roots = [(path.parent, None)]
    else:
        roots = [(path.parents[len(Path(relative).parts) - 1], relative)
                 for relative in PI_SCRIPTS if path.as_posix().endswith("/" + relative)]
    for root, relative in roots:
        try:
            metadata = root / "package.json"
            if metadata.stat().st_size > 1024 * 1024:
                continue
            package = json.loads(metadata.read_text())
            if not isinstance(package, dict) or package.get("name") not in PI_PACKAGES:
                continue
            binary = package.get("bin")
            entry = binary.get("pi") if isinstance(binary, dict) else binary
            if entry not in PI_SCRIPTS:
                continue
            if relative is None or path == (root / relative).resolve():
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def pi_foreground(owner):
    path = owner["path"]
    name = Path(path).name.lower()
    interpreted = name in {"node", "nodejs", "bun"}
    if not interpreted and not pi_entry(path, compiled=True):
        return None
    if interpreted and not (
            absolute(owner.get("script")) and pi_entry(owner["script"])
            or owner.get("script") is None and owner.get("argv0") == "pi"):
        return None
    executable, arguments = process_arguments(owner["pid"])
    if not absolute(executable) or not os.path.samefile(executable, path):
        raise ValueError("Pi foreground executable changed during inspection")
    if interpreted:
        if len(arguments) < 2 or not arguments[1] or arguments[1].startswith("-"):
            raise ValueError("Pi erased its executable arguments; start this session with rex-sidebar pi")
        script = Path(arguments[1])
        if not script.is_absolute():
            if not absolute(owner.get("cwd")):
                raise ValueError("Pi foreground cwd is unavailable")
            script = Path(owner["cwd"]) / script
        if not pi_entry(script):
            return None
        if owner.get("script") is not None and (
                not absolute(owner["script"]) or not os.path.samefile(owner["script"], script)):
            raise ValueError("Pi foreground script changed during inspection")
        arguments = arguments[2:]
        owner = dict(owner, script=str(script.resolve()))
    else:
        arguments = arguments[1:]
        if any(not argument for argument in arguments):
            raise ValueError("Pi foreground arguments cannot be verified; start this session with rex-sidebar pi")
    if not invocation("pi", arguments)[0]:
        raise ValueError("noninteractive Pi commands are not enrolled")
    return dict(owner, _arguments=digest(json.dumps(arguments, ensure_ascii=True)))



def native_agent_foreground(owner):
    # Recognize native executables, not a shell with a matching script or argv0.
    if owner.get("script") is not None:
        return None
    path = Path(owner["path"])
    provider = {"claude": "claude", "claude.exe": "claude", "opencode": "opencode"}.get(path.name)
    if (provider is None and path.parent == Path.home() / ".local/share/claude/versions"
            and re.fullmatch(r"\d+\.\d+\.\d+", path.name)):
        provider = "claude"
    if provider is None:
        return None
    executable, arguments = process_arguments(owner["pid"])
    if not _same_agent_executable(executable, path, provider):
        raise ValueError("Agent foreground executable changed during inspection")
    if not arguments or not arguments[0]:
        raise ValueError("Agent foreground arguments cannot be verified")
    # OpenCode already chdir'd into its project, including for relative paths.
    if not invocation(provider, arguments[1:], observed_cwd=owner.get("cwd"))[0]:
        raise ValueError("This " + provider + " invocation does not own a local interactive workspace")
    return dict(owner, _arguments=digest(json.dumps(arguments, ensure_ascii=True))), provider

def native_source(session, anchor, owner, provider, *, allow_incomplete=False):
    # The exact Rex foreground determines the sole legacy candidate. Never scan
    # /private/tmp or infer ownership from an ancestor, argv0 or a process title.
    root = LEGACY_SOURCE_PARENT / f"rsv-{os.getuid()}-{owner['pid']}-{digest(anchor)[:10]}"
    if not os.path.lexists(root):
        return None
    try:
        canonical_root = adoption_path(root)
        if allow_incomplete and not os.path.lexists(canonical_root / "root.json"):
            return None
        root, source = validate_adopted_source(canonical_root)
    except FileNotFoundError:
        if allow_incomplete:
            return None
        raise ValueError("native workspace candidate is unsafe or incomplete: root.json is missing") from None
    except (OSError, ValueError, RuntimeError) as error:
        raise ValueError("native workspace candidate is unsafe or incomplete: " + str(error)) from error
    native_provider = source.get("provider", "omp")
    if (source["session"] != session or source["anchor"] != anchor or source["pid"] != owner["pid"]):
        raise ValueError("native workspace candidate conflicts with the exact Rex foreground ownership")
    if native_provider == "omp":
        # Native compiled Bun builds and retained rex-omp launchers need not
        # expose the same filename as ompExecutable. The private native source
        # and exact foreground PID are required before accepting these forms.
        name = Path(owner["path"]).name.lower()
        native_form = owner.get("script") is None and name in {"rex-omp", "omp-cli", "bun", "node", "nodejs"}
        if provider != "omp-cli" and not (provider is None and native_form):
            raise ValueError("native workspace provider conflicts with the Rex foreground")
    elif provider != native_provider:
        raise ValueError("native workspace provider conflicts with the Rex foreground")
    identity = (source["session"], source["anchor"], source["pid"], native_provider,
                source["sessionId"], source.get("ompExecutable"))
    return dict(owner, _native_root=root, _native_identity=identity), native_provider


def foreground(binary, session, anchor, environment, *, auto=False):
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
    candidates = {"codex": "codex", "agy": "agy", "antigravity": "agy", "omp": "omp-cli"}
    provider = automatic_provider(owner) if auto else candidates.get(name)
    if auto and provider is None:
        raise ValueError("foreground is not an installed coding agent")
    script = owner.get("script")
    if not auto and script is not None:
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
    native = native_source(session, anchor, owner, provider, allow_incomplete=auto and is_rex_omp_runtime(owner))
    if native is not None:
        owner, provider = native
    elif auto:
        if provider == "pi":
            pi_owner = pi_foreground(owner)
            if pi_owner is None:
                raise ValueError("foreground is not an installed coding agent")
            owner = pi_owner
        else:
            owner = verified_interactive(owner, provider)
    if provider is None:
        native = native_agent_foreground(owner)
        if native is not None:
            owner, provider = native
    if provider is None:
        pi_owner = pi_foreground(owner)
        if pi_owner is not None:
            owner, provider = pi_owner, "pi"
    if provider is None:
        raise ValueError("foreground is not a recognized coding agent; ordinary terminals are not enrolled")
    cwd = owner.get("cwd")
    if not absolute(cwd) or not Path(cwd).is_dir() or not os.access(cwd, os.R_OK | os.X_OK):
        raise ValueError("foreground cwd is unavailable; no workspace was created")
    return block["window_id"], owner, provider


def same_owner(first, second, *, allow_session_switch=False):
    def identity(item):
        window, owner, provider = item
        native_id = owner.get("_native_identity")
        if allow_session_switch and isinstance(native_id, tuple) and len(native_id) == 6:
            # Native OMP may switch sessionId during startup (-c / -r) for the same PID.
            native_id = (*native_id[:4], native_id[5])
        return window, provider, tuple(owner.get(key) for key in (
            "pid", "user_id", "path", "script", "cwd", "_arguments", "_native_root")), native_id

    return identity(first) == identity(second)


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
    # Never replace an external /tmp native OMP root.
    if os.path.lexists(LEGACY_SOURCE_PARENT / name):
        return None
    if os.path.lexists(root):
        # If the same live agent block moved to a different Rex session, re-home
        # its root.json to the new session so the watcher can reopen the sidebar.
        try:
            existing = read_json(private_directory(root) / "root.json")
        except (OSError, ValueError, TypeError):
            return None
        if (existing.get("pid") == owner["pid"]
                and existing.get("anchor") == anchor
                and not existing.get("closed")
                and existing.get("session") != session):
            updated = dict(existing, session=session)
            updated_main = dict(existing.get("main") or {}, cwd=owner["cwd"])
            updated["main"] = updated_main
            fd, temporary = tempfile.mkstemp(prefix=".rehome-", dir=root)
            try:
                with os.fdopen(fd, "w") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(updated, stream, ensure_ascii=False)
                    stream.write("\n")
                os.replace(temporary, root / "root.json")
            except OSError:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                return None
            return root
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
                            input='{"type":"show","keepWindow":true}\n', env=environment, capture_output=True, text=True, timeout=4)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Workspace request failed")


def enroll(module, binary, state, scan, session, anchor, environment, *, auto_pid=None):
    if not re.fullmatch("session:" + UUID, session) or not re.fullmatch("block:" + UUID, anchor):
        raise ValueError("exact Rex session and anchor IDs are required")
    if environment.get("REX_SERVER") and not environment["REX_SERVER"].startswith("unix:///"):
        raise ValueError("enrollment requires the local Unix Rex server")
    state = local_directory(state)
    scan = local_directory(scan, create=True)
    if auto_pid is not None:
        first = foreground(binary, session, anchor, environment, auto=True)
        if first[1]["pid"] != auto_pid or matching_sources(scan, session, anchor):
            return
        if first[2].removesuffix("-cli") not in read_preferences(state)["autoShow"]:
            return
        if first[2] == "omp-cli" and is_rex_omp_runtime(first[1]):
            # A native bridge initializes after the foreground event (and may
            # wait arbitrarily long in an interactive session picker like -r).
            # Never create a competing OMP source; verify ownership and either
            # adopt immediately or hand off to the persistent watcher.
            name = f"rsv-{os.getuid()}-{auto_pid}-{digest(anchor)[:10]}"
            if (scan / name).exists() or not alive(auto_pid):
                return
            current = foreground(binary, session, anchor, environment, auto=True)
            if current[1]["pid"] != auto_pid or current[0] != first[0] or matching_sources(scan, session, anchor):
                return
            if native_root := current[1].get("_native_root"):
                adopt(module, state, scan, [native_root])
            elif same_owner(first, current) and not (scan / name).exists():
                register_pending_native(module, state, scan, session, anchor, auto_pid)
            return
        current = foreground(binary, session, anchor, environment, auto=True)
        allow_switch = bool(first[1].get("_native_root"))
        if not same_owner(first, current, allow_session_switch=allow_switch) or matching_sources(scan, session, anchor):
            return
        if native_root := current[1].get("_native_root"):
            adopt(module, state, scan, [native_root])
        else:
            publish(scan, session, anchor, current[1], current[2], environment)
        try:
            if not locked(state) and (os.path.isfile(binary) or (os.sep not in binary)):
                start_watcher(module, binary, state, scan, sys.executable)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return
    first = foreground(binary, session, anchor, environment)
    sources = matching_sources(scan, session, anchor)
    if len(sources) > 1:
        raise ValueError("multiple workspace sources already own this session/block; no source was created")
    # Reinspect immediately before publishing: never choose an ancestor or guessed PID.
    current = foreground(binary, session, anchor, environment)
    if not same_owner(first, current):
        raise ValueError("foreground owner changed during enrollment; retry Show Sidebar")
    native_root = current[1].get("_native_root")
    if native_root is not None:
        if sources:
            raise ValueError("multiple workspace sources already own this session/block; native source was not adopted")
        # Record opt-in only. worker.adopt does not modify the source or acquire
        # workspace.lock; discovery must wait for any old observer to release it.
        adopt(module, state, scan, [native_root])
    elif sources:
        _, source = validate_source(sources[0])
        provider = source.get("provider", "omp")
        if (source["pid"] != current[1]["pid"]
                or provider != current[2] and not (provider == "omp" and current[2] == "omp-cli")):
            raise ValueError("existing workspace source conflicts with the exact Rex foreground ownership")
    else:
        publish(scan, session, anchor, current[1], current[2], environment)
    started_watcher = False
    deadline = time.monotonic() + 6
    while True:
        if len(matching_sources(scan, session, anchor)) > 1:
            raise ValueError("multiple workspace sources own this session/block; Show Sidebar was not retried")
        try:
            show(module, state, session, anchor, environment)
            return
        except ValueError as error:
            msg = str(error)
            if not started_watcher and ("No such file or directory" in msg or "Connection refused" in msg) and not locked(state):
                started_watcher = True
                start_watcher(module, binary, state, scan, sys.executable)
                continue
            if msg != NO_WORKSPACE:
                raise
            if time.monotonic() >= deadline:
                raise ValueError("workspace enrollment is pending watcher discovery; retry Show Sidebar (" + msg + ")") from error
            time.sleep(0.15)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("module", "rex", "state-dir", "scan-dir", "session", "anchor"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--auto-pid", type=int)
    args = parser.parse_args(argv)
    try:
        if not absolute(args.module) or not args.rex or "\0" in args.rex:
            raise ValueError("module must be absolute and Rex command must be nonempty")
        enroll(Path(args.module), args.rex, Path(args.state_dir), Path(args.scan_dir), args.session, args.anchor,
               dict(os.environ), auto_pid=args.auto_pid)
        return 0
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        if args.auto_pid is not None:
            return 0  # A foreground change or unsupported invocation is not a user action.
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
