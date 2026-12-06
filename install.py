#!/usr/bin/env python3
"""Install only the standalone Rex Sidebar payload; never restart Rex."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
OWNER = "rex-sidebar"
TASKS_HOOK = "rex-sidebar-tasks"
MARKER = ".rex-sidebar-install.json"
BEGIN = b"-- BEGIN rex-sidebar (managed)\n"
END = b"-- END rex-sidebar (managed)\n"
PYTHON_PAYLOAD = (
    "worker.py", "project.py", "path_links.py", "path_opener.py",
    "launcher.py", "enroll.py", "agy_title.py", "agy_tasks.py",
)
LUA_PAYLOAD = ("init.lua", "controller.lua", "watcher.lua", "ui.lua", "unicode.lua", "open-path.lua")
NOTICE_PAYLOAD = ("LICENSE", "NOTICE.md", "LICENSES/Unicode-3.0.txt")
AGENTS = ("claude", "codex", "opencode", "pi", "omp", "agy")


class InstallError(RuntimeError):
    pass


def safe_path(value):
    path = Path(os.path.abspath(os.path.expanduser(str(value))))
    if any(ord(char) < 32 or ord(char) == 127 for char in str(path)):
        raise InstallError("Paths must not contain control characters")
    for part in (path, *path.parents):
        if part.is_symlink() and str(part) not in ("/tmp", "/var", "/etc"):
            raise InstallError("Refusing symlink path: " + str(part))
    return path.resolve()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path):
    safe_path(path)
    if not path.exists():
        return None
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise InstallError("Not a user-owned regular file: " + str(path))
    return path.read_bytes()


def write_new(path, data, mode=0o600):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def read_json(path):
    data = read_file(path)
    if data is None:
        return {}
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise InstallError("Invalid JSON: " + str(path)) from error
    if not isinstance(value, dict):
        raise InstallError("Expected JSON object: " + str(path))
    return value


def load_install(prefix):
    value = read_json(prefix / MARKER)
    if not value:
        return None
    if value.get("owner") != OWNER or value.get("schema") != 1 or value.get("prefix") != str(prefix):
        raise InstallError("Invalid installation ownership marker: " + str(prefix / MARKER))
    for name in ("workspace", "files", "paths", "config_block"):
        if name not in value:
            raise InstallError("Incomplete installation ownership marker")
    return value


@contextmanager
def locks(paths):
    with ExitStack() as stack:
        for path in sorted(set(paths)):
            path = safe_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stream = stack.enter_context(os.fdopen(descriptor, "a+b"))
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise InstallError("Unsafe installation lock: " + str(path))
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield


class Transaction:
    """Keep sibling backups until all replacements and reload have succeeded."""

    def __init__(self):
        self.entries = []

    def apply(self, target, staged):
        target = safe_path(target)
        backup = target.parent / ("." + target.name + ".backup-" + uuid.uuid4().hex)
        entry = {"target": target, "backup": backup, "saved": False, "active": False}
        self.entries.append(entry)
        if target.exists():
            if target.is_file() and staged is not None:
                shutil.copy2(target, backup)
            else:
                os.replace(target, backup)
            entry["saved"] = True
        if staged is not None:
            os.replace(staged, target)
            entry["active"] = True

    def rollback(self):
        errors = []
        for entry in reversed(self.entries):
            try:
                if entry["saved"] and entry["backup"].is_file():
                    os.replace(entry["backup"], entry["target"])
                else:
                    if entry["active"]:
                        remove(entry["target"])
                    if entry["saved"]:
                        os.replace(entry["backup"], entry["target"])
            except OSError as error:
                errors.append(str(error))
        if errors:
            raise InstallError("Rollback failed; backups retained: " + "; ".join(errors))

    def finish(self):
        for entry in self.entries:
            remove(entry["backup"])


def run(argv, cwd=None, timeout=60):
    try:
        result = subprocess.run([str(item) for item in argv], cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(shlex.join(map(str, argv)) + ": " + str(error)) from error
    if result.returncode:
        output = (result.stdout + result.stderr).decode("utf-8", "replace").strip()
        raise InstallError(shlex.join(map(str, argv)) + " failed (" + str(result.returncode) + ")\n" + output)
    return result.stdout


def executable(value, name, required=True):
    candidate = value or shutil.which(name)
    if not candidate:
        if required:
            raise InstallError("Executable not found: " + name + "; supply --" + name + ("" if name == "rex" else "-bin"))
        return None
    path = Path(os.path.abspath(os.path.expanduser(str(candidate))))
    if not path.is_file() or not os.access(path, os.X_OK):
        raise InstallError("Executable not found or not executable: " + str(path))
    return str(path)


def build_panel(destination):
    source = ROOT / "workspace/native-panel"
    if not (source / "Cargo.lock").is_file():
        raise InstallError("Missing locked Cargo payload")
    cargo = shutil.which("cargo")
    if not cargo:
        fallback = Path.home() / ".cargo/bin/cargo"
        cargo = str(fallback) if fallback.is_file() else None
    if not cargo:
        raise InstallError("Cargo is required to build the native panel")
    with tempfile.TemporaryDirectory(prefix="rex-sidebar-build-") as directory:
        target = Path(directory)
        run([cargo, "build", "--release", "--locked", "--manifest-path", source / "Cargo.toml",
             "--target-dir", target / "target"], cwd=target, timeout=1800)
        built = target / "target/release/rex-workspace-panel"
        if not built.is_file() or not os.access(built, os.X_OK):
            raise InstallError("Cargo did not produce rex-workspace-panel")
        shutil.copyfile(built, destination)
        destination.chmod(0o700)


def payload(stage, module):
    for name in PYTHON_PAYLOAD:
        source = safe_path(ROOT / "workspace" / name)
        if not source.is_file():
            raise InstallError("Missing runtime payload: " + str(source))
        shutil.copyfile(source, stage / name)
        (stage / name).chmod(0o600)
    (stage / "lua").mkdir(mode=0o700)
    for name in LUA_PAYLOAD:
        shutil.copyfile(safe_path(ROOT / "workspace/lua" / name), stage / "lua" / name)
        (stage / "lua" / name).chmod(0o600)
    (stage / "LICENSES").mkdir(mode=0o700)
    for name in NOTICE_PAYLOAD:
        shutil.copyfile(safe_path(ROOT / name), stage / name)
        (stage / name).chmod(0o600)
    build_panel(stage / "rex-workspace-panel")
    script = '#!/bin/sh\n# Managed by rex-sidebar\nexec ' + shlex.quote(str(module / "rex-workspace-panel")) + ' "$@"\n'
    write_new(stage / "tui-entry", script.encode(), 0o700)


def tree_hashes(directory):
    result = {}
    for path in sorted(directory.rglob("*")):
        safe_path(path)
        if path.is_file():
            result[str(path.relative_to(directory))] = digest(path.read_bytes())
        elif not path.is_dir():
            raise InstallError("Unsupported runtime file: " + str(path))
    return result


def verify_workspace(prefix, current):
    module = prefix / "workspace"
    if not module.exists():
        if current:
            raise InstallError("Installed workspace is missing; restore it before updating")
        return
    if not current or tree_hashes(module) != current["workspace"]:
        raise InstallError("Refusing to replace an unmanaged or modified workspace: " + str(module))


def config_block(prefix, python, rex):
    module = prefix / "workspace"
    values = {"module": str(module), "python": python, "rex": rex,
              "scan_dir": str(prefix / "sources"), "state_dir": str(prefix / "state")}
    options = ", ".join(key + " = " + json.dumps(value, ensure_ascii=False) for key, value in values.items())
    return BEGIN + ("dofile(" + json.dumps(str(module / "lua/init.lua"), ensure_ascii=False) + ")({ " + options + " })\n").encode() + END


def merge_block(original, block, expected=None):
    starts, ends = original.count(BEGIN), original.count(END)
    if starts != ends or starts > 1:
        raise InstallError("Malformed or duplicate rex-sidebar config block")
    if starts:
        start, end = original.index(BEGIN), original.index(END) + len(END)
        if end <= start or expected is None or original[start:end] != expected:
            raise InstallError("Rex Sidebar config block is unowned or modified")
        return original[:start] + block + original[end:]
    if expected is not None:
        raise InstallError("Installed Rex Sidebar config block is missing")
    return original + (b"\n" if original and not original.endswith(b"\n") else b"") + block


def shim(prefix, paths):
    command = [paths["python"], "-B", str(prefix / "workspace/launcher.py"), "--rex", paths["rex"],
               "--state-dir", str(prefix / "state"), "--scan-dir", str(prefix / "sources")]
    for name in AGENTS:
        if paths.get(name):
            command += ["--" + name + "-bin", paths[name]]
    return ('#!/bin/sh\n# Managed by rex-sidebar: ' + str(prefix) + '\nexec ' + shlex.join(command) + ' "$@"\n').encode()


def hook_node(prefix, paths):
    base = [paths["python"], "-B", str(prefix / "workspace/agy_title.py")]
    options = ["--state-dir", str(prefix / "state"), "--scan-dir", str(prefix / "sources"), "--rex", paths["rex"]]
    return {event: [{"type": "command", "command": shlex.join(base + [action] + options), "timeout": 5}]
            for event, action in (("SessionStart", "start"), ("PreInvocation", "prompt"))}


def tasks_hook_node(prefix, paths):
    base = [paths["python"], "-B", str(prefix / "workspace/agy_tasks.py")]
    options = ["--state-dir", str(prefix / "state")]
    matcher = "run_command|schedule|manage_task|invoke_subagent|manage_subagents|run_workflow"
    return {
        "SessionStart": [{"type": "command", "command": shlex.join(base + ["SessionStart"] + options), "timeout": 5}],
        "PreToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": shlex.join(base + ["PreToolUse"] + options), "timeout": 5}]}],
        "PostToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": shlex.join(base + ["PostToolUse"] + options), "timeout": 5}]}],
        "PreInvocation": [{"type": "command", "command": shlex.join(base + ["PreInvocation"] + options), "timeout": 5}],
        "PostInvocation": [{"type": "command", "command": shlex.join(base + ["PostInvocation"] + options), "timeout": 5}],
        "Stop": [{"type": "command", "command": shlex.join(base + ["Stop"] + options), "timeout": 5}],
    }


def owns_hook(actual, expected):
    if isinstance(actual, dict) and type(actual.get("enabled")) is bool:
        actual = {key: value for key, value in actual.items() if key != "enabled"}
    return actual == expected


def check_owned_file(path, expected):
    data = read_file(path)
    if data is not None and (expected is None or digest(data) != expected):
        raise InstallError("Refusing to replace an unrelated or modified file: " + str(path))
    if expected is not None and data is None:
        raise InstallError("Managed file is missing: " + str(path))


def default_config():
    return os.environ.get("REX_CONFIG") or str(Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "rex/init.lua")


def locations(args, current):
    previous = current["paths"] if current else {}
    paths = {
        "bin": str(safe_path(args.bin_dir or previous.get("bin") or Path.home() / ".local/bin")),
        "config": str(safe_path(args.rex_config or previous.get("config") or default_config())),
        "python": str(Path(sys.executable).absolute()),
    }
    for name in ("rex", *AGENTS):
        value = getattr(args, "rex" if name == "rex" else name + "_bin") or previous.get(name)
        if args.action == "install":
            paths[name] = executable(value, name) if name == "rex" or value not in (None, "auto") else None
        else:
            paths[name] = value
    value = getattr(args, "agy_hooks", None)
    paths["agy_hooks"] = str(safe_path(value)) if value else previous.get("agy_hooks")
    skills = getattr(args, "skills", None)
    paths["skills"] = sorted(set(previous.get("skills", []) + [str(safe_path(value)) for value in skills or []]))
    if current and (any(paths[key] != previous[key] for key in ("bin", "config")) or
                    (previous.get("agy_hooks") and paths["agy_hooks"] != previous["agy_hooks"])):
        raise InstallError("Installation paths changed; uninstall the existing installation first")
    prefix = safe_path(args.prefix)
    bin_dir, config = Path(paths["bin"]), Path(paths["config"])
    if prefix == bin_dir or prefix in bin_dir.parents or bin_dir in prefix.parents or prefix == config or prefix in config.parents:
        raise InstallError("Prefix, command directory and Rex configuration must not overlap")
    owned_targets = [config, bin_dir / "rex-sidebar"]
    if paths["agy_hooks"]:
        owned_targets.append(Path(paths["agy_hooks"]))
    owned_targets += [Path(value) / "SKILL.md" for value in paths["skills"]]
    if len(set(owned_targets)) != len(owned_targets) or any(prefix == target or prefix in target.parents for target in owned_targets):
        raise InstallError("Installation file targets must be distinct and outside the prefix")
    return paths


def reload_rex(paths):
    run([paths["rex"], "config", "reload", "--autostart=false"], timeout=30)


def install(args, prefix, current, paths):
    if platform.system() != "Darwin":
        raise InstallError("This installer supports macOS only")
    owner_path = prefix / ".rex-sidebar-owner"
    owner_data = json_bytes({"owner": OWNER, "prefix": str(prefix)})
    if current and read_file(owner_path) != owner_data:
        raise InstallError("Installation owner marker is missing or modified: " + str(owner_path))
    if prefix.exists() and not current and any(prefix.iterdir()):
        if read_file(owner_path) != owner_data or any(item.name not in (".rex-sidebar-owner", "state", "sources") for item in prefix.iterdir()):
            raise InstallError("Refusing a nonempty prefix without ownership marker: " + str(prefix))
    prefix.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = prefix.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise InstallError("Unsafe prefix ownership or permissions: " + str(prefix))
    verify_workspace(prefix, current)
    files = current["files"] if current else {}
    command = Path(paths["bin"]) / "rex-sidebar"
    check_owned_file(command, files.get(str(command)))
    config = Path(paths["config"])
    original = read_file(config) or b""
    block = config_block(prefix, paths["python"], paths["rex"])
    updated = merge_block(original, block, current["config_block"].encode() if current else None)
    edits = {command: (shim(prefix, paths), 0o700), config: (updated, None)}
    edits[owner_path] = (owner_data, 0o600)
    new_files = {str(command): digest(edits[command][0])}
    hooks = None
    if paths["agy_hooks"]:
        hook_path = Path(paths["agy_hooks"])
        hooks = read_json(hook_path)
        expected = current.get("hook_node") if current else None
        actual = hooks.get(OWNER)
        if not owns_hook(actual, expected):
            raise InstallError("Refusing an unowned or modified rex-sidebar AGY hook node")
        hooks[OWNER] = hook_node(prefix, paths)
        if actual is not None and "enabled" in actual:
            hooks[OWNER]["enabled"] = actual["enabled"]
        expected_tasks = current.get("tasks_hook_node") if current else None
        actual_tasks = hooks.get(TASKS_HOOK)
        if not owns_hook(actual_tasks, expected_tasks):
            raise InstallError("Refusing an unowned or modified rex-sidebar-tasks AGY hook node")
        hooks[TASKS_HOOK] = tasks_hook_node(prefix, paths)
        if actual_tasks is not None and "enabled" in actual_tasks:
            hooks[TASKS_HOOK]["enabled"] = actual_tasks["enabled"]
        edits[hook_path] = (json_bytes(hooks), None)
    for skill_dir in paths["skills"]:
        skill = Path(skill_dir) / "SKILL.md"
        check_owned_file(skill, files.get(str(skill)))
        source = read_file(ROOT / "integrations/skills/rex-sidebar/SKILL.md")
        if source is None:
            raise InstallError("Missing Rex Sidebar skill payload")
        content = source.replace(b"@REX_SIDEBAR_CLI@", shlex.quote(str(command)).encode()).replace(
            b"@REX_SIDEBAR_WORKER@", shlex.quote(str(prefix / "workspace/worker.py")).encode())
        edits[skill] = (content, 0o600)
        new_files[str(skill)] = digest(content)
    with tempfile.TemporaryDirectory(prefix=".rex-sidebar-stage-", dir=prefix.parent) as directory:
        stage = Path(directory) / "workspace"
        stage.mkdir(mode=0o700)
        payload(stage, prefix / "workspace")
        manifest = {"owner": OWNER, "schema": 1, "prefix": str(prefix), "paths": paths,
                    "workspace": tree_hashes(stage), "files": new_files,
                    "config_block": block.decode(), "hook_node": hook_node(prefix, paths) if hooks else None,
                    "tasks_hook_node": tasks_hook_node(prefix, paths) if hooks else None,
                    "config_created": current.get("config_created", False) if current else not config.exists(),
                    "config_separator": current.get("config_separator", False) if current else bool(original and not original.endswith(b"\n"))}
        edits[prefix / MARKER] = (json_bytes(manifest), 0o600)
        for name in ("state", "sources"):
            target = safe_path(prefix / name)
            target.mkdir(mode=0o700, exist_ok=True)
            if not target.is_dir() or target.stat().st_uid != os.getuid() or target.stat().st_mode & 0o077:
                raise InstallError("Unsafe private runtime directory: " + str(target))
        try:
            apply_changes(edits, paths, args.no_reload, (prefix / "workspace", stage),
                          before=(lambda: stop_watcher(prefix, current["paths"])) if current else None,
                          on_failure=lambda: stop_watcher(prefix, paths))
        except BaseException:
            if not current and not owner_path.exists():
                for name in ("state", "sources"):
                    target = prefix / name
                    if target.is_dir() and not any(target.iterdir()):
                        target.rmdir()
            raise
    return {"installed": True, "command": str(command), "prefix": str(prefix), "reloaded": not args.no_reload}


def apply_changes(edits, paths, no_reload, workspace=None, before=None, on_failure=None):
    transaction = Transaction()
    staged = []
    try:
        # Stage everything before changing any live file.
        plans = []
        if workspace:
            plans.append(workspace)
        for target, (data, mode) in edits.items():
            safe_path(target)
            if read_file(target) == data:
                continue
            if data is None:
                plans.append((target, None))
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.parent / ("." + target.name + ".stage-" + uuid.uuid4().hex)
            actual_mode = mode if mode is not None else stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
            write_new(temporary, data, actual_mode)
            staged.append(temporary)
            plans.append((target, temporary))
        if before:
            before()
        for target, temporary in plans:
            transaction.apply(target, temporary)
        if not no_reload:
            reload_rex(paths)
    except BaseException as error:
        cleanup_error = None
        if transaction.entries and not no_reload and on_failure:
            try:
                on_failure()
            except InstallError as watcher_error:
                cleanup_error = watcher_error
        try:
            transaction.rollback()
        except InstallError as rollback_error:
            raise InstallError(str(error) + "; " + str(rollback_error)) from error
        # The failed reload may have loaded part of the new configuration.
        if transaction.entries and not no_reload:
            try:
                reload_rex(paths)
            except InstallError as restore_error:
                raise InstallError(str(error) + "; files restored, but Rex reload of restored config also failed: " + str(restore_error)) from error
        if cleanup_error:
            raise InstallError(str(error) + "; watcher cleanup failed: " + str(cleanup_error)) from error
        raise
    else:
        transaction.finish()
    finally:
        for temporary in staged:
            remove(temporary)


def uninstall(args, prefix, current, paths):
    if not current:
        return {"installed": False, "prefix": str(prefix)}
    verify_workspace(prefix, current)
    edits = {}
    for name, expected in current["files"].items():
        target = safe_path(name)
        check_owned_file(target, expected)
        edits[target] = (None, None)
    config = Path(paths["config"])
    original = read_file(config) or b""
    updated = merge_block(original, b"", current["config_block"].encode())
    if current.get("config_separator"):
        position = original.index(BEGIN)
        if position and original[position - 1:position] == b"\n":
            updated = updated[:position - 1] + updated[position:]
    edits[config] = (None if not updated and current.get("config_created") else updated, None)
    if paths["agy_hooks"]:
        hook_path = Path(paths["agy_hooks"])
        hooks = read_json(hook_path)
        if not owns_hook(hooks.get(OWNER), current.get("hook_node")):
            raise InstallError("Refusing to remove a modified AGY hook node")
        del hooks[OWNER]
        if current.get("tasks_hook_node") is not None:
            if not owns_hook(hooks.get(TASKS_HOOK), current.get("tasks_hook_node")):
                raise InstallError("Refusing to remove a modified AGY tasks hook node")
            del hooks[TASKS_HOOK]
        edits[hook_path] = (json_bytes(hooks), None)
    edits[prefix / MARKER] = (None, None)
    apply_changes(edits, paths, args.no_reload, (prefix / "workspace", None),
                  before=lambda: stop_watcher(prefix, paths))
    return {"installed": False, "prefix": str(prefix), "retained": [str(prefix / "state"), str(prefix / "sources")]}


def stop_watcher(prefix, paths):
    run([paths["python"], "-B", str(prefix / "workspace/worker.py"), "stop",
         "--module", prefix / "workspace", "--state-dir", prefix / "state"], timeout=30)


def status(prefix, current):
    if not current:
        return {"installed": False, "prefix": str(prefix)}
    problems = []
    try:
        verify_workspace(prefix, current)
        for name, expected in current["files"].items():
            check_owned_file(safe_path(name), expected)
        config = read_file(Path(current["paths"]["config"])) or b""
        merge_block(config, current["config_block"].encode(), current["config_block"].encode())
        if current["paths"]["agy_hooks"] and not owns_hook(
                read_json(Path(current["paths"]["agy_hooks"])).get(OWNER), current["hook_node"]):
            raise InstallError("AGY hook node is missing or modified")
        if current["paths"]["agy_hooks"] and current.get("tasks_hook_node") is not None and not owns_hook(
                read_json(Path(current["paths"]["agy_hooks"])).get(TASKS_HOOK), current["tasks_hook_node"]):
            raise InstallError("AGY tasks hook node is missing or modified")
    except InstallError as error:
        problems.append(str(error))
    return {"installed": True, "healthy": not problems, "prefix": str(prefix),
            "command": str(Path(current["paths"]["bin"]) / "rex-sidebar"), "problems": problems}


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="action", required=True)
    for action in ("install", "uninstall", "status"):
        command = commands.add_parser(action)
        command.add_argument("--prefix", default=str(Path.home() / ".local/share/rex-sidebar"))
        command.add_argument("--bin-dir")
        command.add_argument("--rex-config", help="Rex init.lua file (default: REX_CONFIG or XDG_CONFIG_HOME/rex/init.lua)")
        command.add_argument("--rex", help="Rex executable")
        for name in AGENTS:
            command.add_argument("--" + name + "-bin", help="Native " + name + " executable, or 'auto' to use PATH")
        command.add_argument("--no-reload", action="store_true", help="Do not contact a Rex server")
        if action == "install":
            command.add_argument("--agy-hooks", nargs="?", const=str(Path.home() / ".gemini/config/hooks.json"),
                                 help="Opt in to native AGY hooks; optional hooks.json path")
            command.add_argument("--skills", nargs="?", action="append", const=str(Path.home() / ".agents/skills/rex-sidebar"),
                                 help="Opt in to skill installation; repeat with optional destination skill directories")
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        prefix = safe_path(args.prefix)
        current = load_install(prefix)
        if args.action == "status":
            result = status(prefix, current)
        else:
            paths = locations(args, current)
            lock_paths = [prefix.parent / ("." + prefix.name + ".install.lock"),
                          Path(paths["bin"]) / ".rex-sidebar.lock", Path(paths["config"]).parent / ".rex-sidebar.lock"]
            if paths["agy_hooks"]:
                lock_paths.append(Path(paths["agy_hooks"]).parent / ".rex-sidebar.lock")
            for skill_dir in paths["skills"]:
                lock_paths.append(Path(skill_dir).parent / ".rex-sidebar.lock")
            with locks(lock_paths):
                current = load_install(prefix)
                paths = locations(args, current)
                result = install(args, prefix, current, paths) if args.action == "install" else uninstall(args, prefix, current, paths)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("problems") else 0
    except (InstallError, OSError) as error:
        print("rex-sidebar: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
