#!/usr/bin/env python3
"""Private JSON transport and asynchronous OS/project work for Rex Lua.

Only ``start`` invokes Rex. No worker command owns panes or selects an agent.
"""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse
import uuid

from project import (ACTIVE_PROJECT_REFRESH_INTERVAL, PROJECT_EVENT_DELAY,
                     PROJECT_REFRESH_INTERVAL, PathEvents, ProjectError, ProjectState)

FRAME_LIMIT = 1024 * 1024
MAX_STDOUT_BUFFER = 16 * 1024 * 1024
PREFERENCES_NAME = "preferences.json"
PUBLISH_NAMES = frozenset(("root.json", "view.json", "workspace.json", "preview.json", "task.json",
                           "pr.json", "curation-request.json", PREFERENCES_NAME))
ROOT_PATTERN = re.compile(r"rsv-(\d+)-(\d+)-([a-f0-9]{10})\Z")
SOURCE_REFRESH_INTERVAL = 4
STALE_SOURCE_PRUNE_INTERVAL = 300
STALE_SOURCE_MAX_AGE = 600
PR_HOOK_DEBOUNCE = 1.0
PR_MIN_AUTO_INTERVAL = 3.0
LEGACY_SOURCE_PARENT = Path("/private/tmp")
ADOPTED_ROOTS_NAME = "adopted-roots.json"
PENDING_NATIVE_NAME = "pending-native.json"
MANAGED_PANES_NAME = "managed-panes.json"
MANAGED_STRING_FIELDS = ("panel", "detail", "preview", "previewLayer", "settingsPane", "settingsLayer",
                         "terminal", "windowLabel")
MANAGED_LIMIT = 256
AGENTS = ("claude", "codex", "opencode", "pi", "omp", "agy")
ADDED_IN_PREFERENCES_V2 = ("claude", "opencode")
EDITORS = ("auto", *(spec[0] for spec in ProjectState.EDITOR_SPECS))
EDITOR_LABELS = {"auto": "Automatic", **{spec[0]: spec[1] for spec in ProjectState.EDITOR_SPECS}}
ENTRIES = ("editor", "terminal", "changes", "commit", "history", "pr", "subagents", "scripts", "servers", "tasks")
ADDED_ENTRIES_IN_PREFERENCES_V3 = ("pr",)
ADDED_ENTRIES_IN_PREFERENCES_V4 = ("history",)
HISTORY_LIMITS = ("15", "30", "60", "100")
EXPANDABLE_GROUPS = ("pr", "history", "agents", "scripts", "servers", "views")
DEFAULT_EXPANDED = ("pr", "agents", "scripts", "servers", "views")
UI_MODES = ("native", "tui")
DEFAULT_UI_MODE = "native"
DEFAULT_PREFERENCES = {
    "v": 7,
    "autoShow": list(AGENTS),
    "editor": "auto",
    "entries": list(ENTRIES),
    "historyLimit": "30",
    "defaultExpanded": list(DEFAULT_EXPANDED),
    "uiMode": DEFAULT_UI_MODE,
    "showMergedPrs": False,
}


def is_valid_editor_preference(value):
    return isinstance(value, str) and (value in EDITORS or ProjectState.is_valid_custom_editor(value))


def editor_label_for(value):
    if value in EDITOR_LABELS:
        return EDITOR_LABELS[value]
    return ProjectState.custom_editor_label(value) or str(value)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def private_directory(path, create=False):
    path = Path(path).absolute()
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("directory must be a private owned 0700 directory: " + str(path))
    # /tmp itself is a system symlink on macOS. Resolve parents, never the leaf.
    return path.parent.resolve() / path.name


def open_private(path, flags=os.O_RDONLY):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("file must be a private owned 0600 regular file: " + str(path))
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_json(path):
    fd = open_private(path)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(FRAME_LIMIT + 1)
    if len(raw) > FRAME_LIMIT:
        raise ValueError("JSON exceeds 1MiB")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("JSON must be an object")
    return value


def encode(value):
    data = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "backslashreplace")
    if len(data) > FRAME_LIMIT:
        raise ValueError("protocol frame exceeds 1MiB")
    return data


def atomic_json(root, name, data):
    if name not in PUBLISH_NAMES or not isinstance(data, dict):
        raise ValueError("invalid publish name or data")
    root = private_directory(root)
    raw = encode(data)
    fd, temporary = tempfile.mkstemp(prefix=".publish-", dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
        if name == "curation-request.json":
            # Atomic exclusive publication: concurrent clicks cannot replace the
            # mailbox, including an existing symlink or unsafe file.
            os.link(temporary, root / name, follow_symlinks=False)
        else:
            os.replace(temporary, root / name)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def text(value, limit=2000):
    # Keep responses within framing limits, without presenting a prefix as complete.
    value = str(value)
    return value if len(value) <= limit else value[:limit] + "\n[显示已截断]"


def validate_source(root, live=True):
    root = private_directory(root)
    match = ROOT_PATTERN.fullmatch(root.name)
    if not match or int(match[1]) != os.getuid():
        raise ValueError("invalid root identity")
    if live and not alive(int(match[2])):
        raise ValueError("source has ended")
    source = read_json(root / "root.json")
    pid = source.get("pid")
    # Synced legacy extensions publish v2, but their OMP cannot run rex-view.
    if source.get("v") != 3 or type(pid) is not int or pid <= 0 or pid != int(match[2]):
        raise ValueError("not a v3 source or invalid pid")
    for field in ("session", "anchor", "sessionId"):
        if not isinstance(source.get(field), str) or not source[field] or len(source[field]) > 1024:
            raise ValueError("invalid source " + field)
    if digest(source["anchor"])[:10] != match[3]:
        raise ValueError("root anchor identity mismatch")
    provider = source.get("provider", "omp")
    if provider not in (*AGENTS, "omp-cli"):
        raise ValueError("unknown workspace provider")
    if provider != "omp" and (source.get("agents") != [] or source.get("capabilities")):
        raise ValueError("Only native OMP may publish subagents or capabilities")
    if provider == "omp":
        executable = source.get("ompExecutable")
        if not isinstance(executable, str) or not os.path.isabs(executable) or "\0" in executable:
            raise ValueError("source ompExecutable must be absolute")
        session_file = source.get("sessionFile")
        if session_file is not None and (not isinstance(session_file, str) or not os.path.isabs(session_file) or "\0" in session_file):
            raise ValueError("source sessionFile must be absolute when present")
        executable = Path(executable)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("source OMP executable is no longer available")
    if not isinstance(source.get("taskId"), str) or not source["taskId"]:
        raise ValueError("missing current task identity")
    command_path = source.get("commandPath")
    if command_path is not None and (not isinstance(command_path, str) or "\0" in command_path
            or any(not os.path.isabs(item) for item in command_path.split(os.pathsep))):
        raise ValueError("command PATH must contain only absolute directories")
    config_home = source.get("configHome")
    if config_home is not None and (not isinstance(config_home, str) or not os.path.isabs(config_home) or "\0" in config_home):
        raise ValueError("source configHome must be absolute")
    main = source.get("main")
    if not isinstance(main, dict) or not isinstance(main.get("cwd"), str) or not os.path.isabs(main["cwd"]) or "\0" in main["cwd"]:
        raise ValueError("source cwd must be absolute")
    display = source.get("display")
    if (not isinstance(display, dict) or display.get("action") not in ("show", "hide")
            or type(display.get("seq")) is not int or display["seq"] < 0
            or type(display.get("width")) is not int or not 15 <= display["width"] <= 35):
        raise ValueError("invalid display request")
    if not isinstance(source.get("agents"), list) or type(source.get("closed")) is not bool:
        raise ValueError("invalid source snapshot")
    keys = set()
    agents = []
    for agent in source["agents"]:
        if (not isinstance(agent, dict) or not isinstance(agent.get("id"), str)
                or type(agent.get("generation")) is not int or agent["generation"] < 0
                or agent.get("key") != "%s:%s" % (agent["id"], agent["generation"])
                or agent["key"] in keys):
            raise ValueError("invalid agent identity")
        keys.add(agent["key"])
        session_file = agent.get("sessionFile")
        if session_file is not None and (not isinstance(session_file, str)
                or not os.path.isabs(session_file) or "\0" in session_file):
            raise ValueError("agent sessionFile must be absolute")
        if agent.get("taskId") != source["taskId"]:
            raise ValueError("agent task ownership does not match current task")
        call_id = agent.get("parentToolCallId")
        if call_id is not None and (not isinstance(call_id, str) or not call_id):
            raise ValueError("invalid agent task-call ownership")
        item = dict(agent)
        agents.append(item)
    source["agents"] = agents
    if live and (source["closed"] or not alive(pid)):
        raise ValueError("source has ended")
    return root, source


def adoption_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("adopted root must be absolute")
    root = private_directory(path)
    if path != root or path.resolve(strict=True) != root or root.parent != LEGACY_SOURCE_PARENT:
        raise ValueError("adopted root must be canonical and directly inside " + str(LEGACY_SOURCE_PARENT))
    return root


def validate_adopted_source(value):
    root, source = validate_source(adoption_path(value))
    provider = source.get("provider", "omp")
    if provider not in ("omp", "codex") or "nativeExecutable" in source:
        raise ValueError("only native legacy OMP or Codex roots may be adopted")
    if provider == "codex":
        for field in ("ompExecutable", "agentDir"):
            value = source.get(field)
            if not isinstance(value, str) or not os.path.isabs(value) or "\0" in value:
                raise ValueError("legacy Codex " + field + " must be absolute")
    return root, source


def read_adopted_roots(state):
    try:
        value = read_json(state / ADOPTED_ROOTS_NAME)
    except FileNotFoundError:
        return set()
    if value.get("v") != 1 or not isinstance(value.get("roots"), list):
        raise ValueError("invalid adopted root allowlist")
    roots = set()
    for value in value["roots"]:
        try:
            if isinstance(value, str):
                roots.add(adoption_path(value))
        except (OSError, ValueError, RuntimeError):
            continue  # One removed or unsafe root never hides other sessions.
    return roots


def expected_legacy_root(pid, anchor):
    return LEGACY_SOURCE_PARENT / f"rsv-{os.getuid()}-{pid}-{digest(anchor)[:10]}"


def read_pending_native(state):
    try:
        value = read_json(state / PENDING_NATIVE_NAME)
    except FileNotFoundError:
        return {}
    if value.get("v") != 1 or not isinstance(value.get("entries"), list):
        raise ValueError("invalid pending native allowlist")
    entries = {}
    for item in value["entries"]:
        if not isinstance(item, dict):
            continue
        session, anchor, pid = item.get("session"), item.get("anchor"), item.get("pid")
        raw_root = item.get("root")
        if (not isinstance(session, str) or not session or len(session) > 1024
                or not isinstance(anchor, str) or not anchor or len(anchor) > 1024
                or type(pid) is not int or pid <= 0 or not alive(pid)):
            continue
        expected = expected_legacy_root(pid, anchor)
        if raw_root != str(expected):
            continue
        entries[expected] = {"root": str(expected), "session": session, "anchor": anchor, "pid": pid}
    return entries


def _write_state_manifest(state, name, prefix, payload):
    raw = encode(payload)
    output, temporary = tempfile.mkstemp(prefix=prefix, dir=state)
    try:
        with os.fdopen(output, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
        os.replace(temporary, state / name)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def sanitize_managed_entries(entries):
    if not isinstance(entries, list):
        raise ValueError("managed entries must be a list")
    cleaned = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        session, anchor = item.get("session"), item.get("anchor")
        if (not isinstance(session, str) or not session or len(session) > 1024
                or not isinstance(anchor, str) or not anchor or len(anchor) > 1024):
            continue
        record = {"session": session, "anchor": anchor}
        pid = item.get("pid")
        if type(pid) is int and pid > 0:
            record["pid"] = pid
        has_state = False
        for field in MANAGED_STRING_FIELDS:
            value = item.get(field)
            if isinstance(value, str) and value and len(value) <= 1024:
                record[field] = value
                has_state = True
        width = item.get("widthOverride")
        if type(width) is int and 15 <= width <= 35:
            record["widthOverride"] = width
            has_state = True
        if item.get("customLabel") is True:
            record["customLabel"] = True
            has_state = True
        if has_state:
            cleaned[(session, anchor)] = record
    ordered = [cleaned[key] for key in sorted(cleaned)]
    return ordered[:MANAGED_LIMIT]


def read_managed_panes(state):
    try:
        value = read_json(state / MANAGED_PANES_NAME)
    except FileNotFoundError:
        return []
    if value.get("v") != 1 or not isinstance(value.get("entries"), list):
        raise ValueError("invalid managed panes state")
    return sanitize_managed_entries(value["entries"])


def write_managed_panes(state, entries):
    cleaned = sanitize_managed_entries(entries)
    _write_state_manifest(state, MANAGED_PANES_NAME, ".managed-", {"v": 1, "entries": cleaned})
    return cleaned


def register_pending_native(module, state_dir, scan_dir, session, anchor, pid):
    for value in (module, state_dir, scan_dir):
        if not Path(value).is_absolute():
            raise ValueError("module, state and scan directories must be absolute")
    private_directory(scan_dir)
    if (not isinstance(session, str) or not session or len(session) > 1024
            or not isinstance(anchor, str) or not anchor or len(anchor) > 1024
            or type(pid) is not int or pid <= 0 or not alive(pid)):
        raise ValueError("invalid pending native workspace identity")
    root = expected_legacy_root(pid, anchor)
    state = state_directory(module, override=state_dir)
    fd = lock_file(state, "adopt.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            entries = read_pending_native(state)
        except (OSError, ValueError, UnicodeError, RecursionError):
            entries = {}
        entries[root] = {"root": str(root), "session": session, "anchor": anchor, "pid": pid}
        ordered = [entries[key] for key in sorted(entries, key=str)]
        _write_state_manifest(state, PENDING_NATIVE_NAME, ".pending-", {"v": 1, "entries": ordered})
    finally:
        os.close(fd)
    return root


def _prune_pending_native(state, drop_roots):
    if not drop_roots:
        return
    fd = lock_file(state, "adopt.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            entries = read_pending_native(state)
        except (OSError, ValueError, UnicodeError, RecursionError):
            entries = {}
        for root in drop_roots:
            entries.pop(root, None)
        ordered = [entries[key] for key in sorted(entries, key=str)]
        _write_state_manifest(state, PENDING_NATIVE_NAME, ".pending-", {"v": 1, "entries": ordered})
    finally:
        os.close(fd)


def adopt(module, state_dir, scan_dir, roots):
    for value in (module, state_dir, scan_dir):
        if not Path(value).is_absolute():
            raise ValueError("module, state and scan directories must be absolute")
    private_directory(scan_dir)
    accepted = {validate_adopted_source(value)[0] for value in roots}
    state = state_directory(module, override=state_dir)
    fd = lock_file(state, "adopt.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for existing in read_adopted_roots(state):
            match = ROOT_PATTERN.fullmatch(existing.name)
            if match and alive(int(match[2])):
                accepted.add(existing)
        # This only records opt-in. The new watcher must acquire each existing
        # workspace.lock after its old observer exits; never steal that lock.
        _write_state_manifest(state, ADOPTED_ROOTS_NAME, ".adopt-", {"v": 1, "roots": sorted(str(root) for root in accepted)})
    finally:
        os.close(fd)
    return 0


def request_script_curation(root):
    root, source = validate_source(root)
    capabilities = source.get("capabilities")
    if source.get("provider", "omp") != "omp" or not isinstance(capabilities, dict) or capabilities.get("scriptCuration") is not True:
        raise ValueError("Start a new OMP session to add scripts")
    curation = source.get("scriptCuration")
    if isinstance(curation, dict) and curation.get("phase") in ("queued", "running"):
        raise ValueError("Script selection is already pending")
    if os.path.lexists(root / "curation-request.json"):
        raise ValueError("Script selection request already exists")
    request = {"v": 1, "type": "curate-scripts", "id": str(uuid.uuid4()),
               "pid": source["pid"], "sessionId": source["sessionId"],
               "anchor": source["anchor"], "cwd": source["main"]["cwd"], "taskId": source["taskId"]}
    atomic_json(root, "curation-request.json", request)
    return request




def state_directory(module, create=True, override=None):
    override = override or os.environ.get("REX_WORKSPACE_STATE_DIR")
    path = Path(override) if override else Path(module).resolve().parent / "state"
    if not path.is_absolute():
        raise ValueError("state directory must be absolute")
    return private_directory(path, create=create)


def lock_file(state, name="watch.lock"):
    return open_private(state / name, os.O_RDWR | os.O_CREAT)


def _selected_entries(selected, additions):
    enabled = set(selected).union(additions)
    return [entry for entry in ENTRIES if entry in enabled]


def read_preferences(state, *, ensure_file=False):
    try:
        value = read_json(state / PREFERENCES_NAME)
    except FileNotFoundError:
        value = dict(DEFAULT_PREFERENCES)
        changed = True
    else:
        version = value.get("v")
        expected = set(DEFAULT_PREFERENCES)
        if version in (1, 2, 3, 4):
            expected = expected - {"historyLimit", "defaultExpanded", "uiMode", "showMergedPrs"}
        elif version == 5:
            expected = expected - {"defaultExpanded", "uiMode", "showMergedPrs"}
        elif version == 6:
            expected = expected - {"showMergedPrs"}
        raw_editor = value.get("editor")
        migrated_editor = "app:Ghostty" if raw_editor == "ghostty" else raw_editor
        if (set(value) != expected or type(version) is not int or version not in (1, 2, 3, 4, 5, 6, 7)
                or not is_valid_editor_preference(migrated_editor)
                or (version in (5, 6, 7) and value["historyLimit"] not in HISTORY_LIMITS)
                or (version in (6, 7) and (
                    value["uiMode"] not in UI_MODES
                    or not isinstance(value["defaultExpanded"], list)
                    or any(item not in EXPANDABLE_GROUPS for item in value["defaultExpanded"])
                ))
                or (version == 7 and not isinstance(value["showMergedPrs"], bool))
                or any(not isinstance(value[key], list) or any(item not in choices for item in value[key])
                       for key, choices in (("autoShow", AGENTS), ("entries", ENTRIES)))):
            raise ValueError("Invalid sidebar settings: " + str(state / PREFERENCES_NAME))
        changed = version in (1, 2, 3, 4, 5, 6) or migrated_editor != raw_editor
        limit = DEFAULT_PREFERENCES["historyLimit"]
        expanded = list(DEFAULT_EXPANDED)
        ui_mode = DEFAULT_UI_MODE
        show_merged_prs = False
        if version == 1:
            # Enable newly supported agents and entries without resetting any existing choice.
            enabled_agents = set(value["autoShow"]).union(ADDED_IN_PREFERENCES_V2)
            value = dict(value, v=7, editor=migrated_editor, historyLimit=limit,
                         defaultExpanded=expanded, uiMode=ui_mode, showMergedPrs=show_merged_prs,
                         autoShow=[agent for agent in AGENTS if agent in enabled_agents],
                         entries=_selected_entries(value["entries"], ADDED_ENTRIES_IN_PREFERENCES_V3 + ADDED_ENTRIES_IN_PREFERENCES_V4))
        elif version == 2:
            value = dict(value, v=7, editor=migrated_editor, historyLimit=limit,
                         defaultExpanded=expanded, uiMode=ui_mode, showMergedPrs=show_merged_prs,
                         entries=_selected_entries(value["entries"], ADDED_ENTRIES_IN_PREFERENCES_V3 + ADDED_ENTRIES_IN_PREFERENCES_V4))
        elif version == 3:
            value = dict(value, v=7, editor=migrated_editor, historyLimit=limit,
                         defaultExpanded=expanded, uiMode=ui_mode, showMergedPrs=show_merged_prs,
                         entries=_selected_entries(value["entries"], ADDED_ENTRIES_IN_PREFERENCES_V4))
        elif version == 4:
            value = dict(value, v=7, editor=migrated_editor, historyLimit=limit,
                         defaultExpanded=expanded, uiMode=ui_mode, showMergedPrs=show_merged_prs)
        elif version == 5:
            value = dict(value, v=7, editor=migrated_editor,
                         defaultExpanded=expanded, uiMode=ui_mode, showMergedPrs=show_merged_prs)
        elif version == 6:
            value = dict(value, v=7, editor=migrated_editor, showMergedPrs=show_merged_prs)
        elif migrated_editor != raw_editor:
            value = dict(value, editor=migrated_editor)
    # The interactive editor also reads this file directly. Persist under its lock.
    if ensure_file and changed:
        atomic_json(state, PREFERENCES_NAME, value)
    return value


def update_preference(state, kind, item):
    lock = lock_file(state, "preferences.lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_preferences(state, ensure_file=True)
        if kind == "set-editor" and is_valid_editor_preference(item):
            current = dict(previous, editor=item)
        elif kind == "set-history-limit" and item in HISTORY_LIMITS:
            current = dict(previous, historyLimit=item)
        elif kind == "set-ui-mode" and item in UI_MODES:
            current = dict(previous, uiMode=item)
        elif kind == "toggle-show-merged-prs":
            current = dict(previous, showMergedPrs=not bool(previous.get("showMergedPrs", False)))
        elif ((kind == "toggle-auto" and item in AGENTS)
              or (kind == "toggle-entry" and item in ENTRIES)
              or (kind == "toggle-expanded" and item in EXPANDABLE_GROUPS)):
            if kind == "toggle-auto":
                field, choices = "autoShow", AGENTS
            elif kind == "toggle-entry":
                field, choices = "entries", ENTRIES
            else:
                field, choices = "defaultExpanded", EXPANDABLE_GROUPS
            chosen = set(previous[field]) ^ {item}
            current = dict(previous, **{field: [key for key in choices if key in chosen]})
        elif ((kind == "set-auto" and isinstance(item, list) and all(isinstance(x, str) and x in AGENTS for x in item))
              or (kind == "set-entries" and isinstance(item, list) and all(isinstance(x, str) and x in ENTRIES for x in item))
              or (kind == "set-expanded" and isinstance(item, list) and all(isinstance(x, str) and x in EXPANDABLE_GROUPS for x in item))):
            if kind == "set-auto":
                field, choices = "autoShow", AGENTS
            elif kind == "set-entries":
                field, choices = "entries", ENTRIES
            else:
                field, choices = "defaultExpanded", EXPANDABLE_GROUPS
            chosen = set(item)
            current = dict(previous, **{field: [key for key in choices if key in chosen]})
        else:
            raise ValueError("Unknown sidebar settings option")
        if current != previous:
            atomic_json(state, PREFERENCES_NAME, current)
        return current
    finally:
        os.close(lock)


def detect_native_ui_support(rex_binary=None):
    """Return (supported: bool, reason: str) for Rex 1.1 pure Lua custom block support."""
    binary = rex_binary or os.environ.get("REX_WORKSPACE_REX") or "rex"
    try:
        result = subprocess.run(
            [binary, "--autostart=false", "block", "types"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=2.5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "Requires Rex 1.1+ (could not query rex block types)"
    if result.returncode != 0:
        return False, "Requires Rex 1.1+ (rex block types unavailable)"
    output = result.stdout.decode("utf-8", "replace")
    if "com.hanryyu.rexsidebar.panel" in output:
        return True, ""
    return False, "Requires Rex 1.1+ with rex_sidebar_block plugin loaded"


def prefs_command(module, state_dir, update=False):
    state = state_directory(module, override=state_dir)
    if update:
        raw = sys.stdin.buffer.read(FRAME_LIMIT + 1)
        if len(raw) > FRAME_LIMIT:
            raise ValueError("preferences payload exceeds 1MiB")
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get("type"), str):
            raise ValueError("Invalid sidebar preferences action")
        kind = value["type"]
        if kind in ("set-auto", "set-entries", "set-expanded"):
            if set(value) != {"type", "ids"} or not isinstance(value.get("ids"), list):
                raise ValueError("Invalid sidebar preferences list payload")
            updated = update_preference(state, kind, value["ids"])
        else:
            if set(value) != {"type", "id"}:
                raise ValueError("Invalid sidebar preferences action")
            updated = update_preference(state, kind, value["id"])
        print(json.dumps({"preferences": updated}, ensure_ascii=False))
        return 0
    lock = lock_file(state, "preferences.lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = read_preferences(state, ensure_file=True)
    finally:
        os.close(lock)
    labels = dict(EDITOR_LABELS)
    if current.get("editor") not in labels:
        labels[current["editor"]] = editor_label_for(current["editor"])
    native_supported, native_reason = detect_native_ui_support()
    payload = {
        "preferences": current,
        "editors": ProjectState.available_editors(os.environ),
        "installedApps": ProjectState.installed_macos_apps(),
        "editorLabels": labels,
        "agents": list(AGENTS),
        "entries": list(ENTRIES),
        "expandableGroups": list(EXPANDABLE_GROUPS),
        "uiModes": list(UI_MODES),
        "nativeUiSupported": native_supported,
        "nativeUiReason": native_reason,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def inspect_workspace(module, state_dir, scan_dir, session, anchor):
    state = state_directory(module, override=state_dir)
    scan = Path(scan_dir or os.environ.get("REX_WORKSPACE_SCAN_DIR") or Path(module).resolve().parent / "sources").resolve()
    lock = lock_file(state, "preferences.lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        preferences = read_preferences(state, ensure_file=True)
    finally:
        os.close(lock)
    available_editors = ProjectState.available_editors(os.environ)
    candidates = []
    try:
        adopted = read_adopted_roots(state)
    except (OSError, ValueError, UnicodeError, RecursionError):
        adopted = set()
    roots = list(adopted)
    try:
        roots.extend(scan.iterdir())
    except OSError:
        pass
    seen = set()
    for path in roots:
        if not ROOT_PATTERN.fullmatch(path.name):
            continue
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if path in adopted:
                root, source = validate_adopted_source(path)
            else:
                root, source = validate_source(path)
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            continue
        if source.get("session") != session:
            continue
        blocks = [source["anchor"]]
        layout = None
        try:
            candidate_layout = read_json(root / "workspace.json")
            if (candidate_layout.get("v") == 2 and candidate_layout.get("controller") == "lua"
                    and candidate_layout.get("ompPid") == source["pid"]
                    and candidate_layout.get("session") == session
                    and candidate_layout.get("anchor") == source["anchor"]
                    and candidate_layout.get("sessionId") == source["sessionId"]):
                layout = candidate_layout
                blocks.extend(layout.get(name) for name in ("panel", "detail", "preview", "terminal"))
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            pass
        if anchor in blocks:
            candidates.append((root, source, layout))
    if len(candidates) != 1:
        print(json.dumps({
            "found": False,
            "multiple": len(candidates) > 1,
            "editors": available_editors,
            "preferences": preferences,
        }, ensure_ascii=False))
        return 0
    root, source, layout = candidates[0]
    view = {}
    try:
        view = read_json(root / "view.json")
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        view = {}
    project = view.get("project") if isinstance(view.get("project"), dict) else {}
    changes = project.get("changes") if isinstance(project.get("changes"), dict) else {}
    editors = project.get("editors") if isinstance(project.get("editors"), list) and project.get("editors") else available_editors
    display_width = source.get("display", {}).get("width") if isinstance(source.get("display"), dict) else None
    width = (layout.get("widthOverride") if isinstance(layout, dict) else None) or (
        layout.get("sidebarPercent") if isinstance(layout, dict) else None
    ) or display_width or 20
    panel_open = bool(isinstance(layout, dict) and layout.get("panel") and not layout.get("hidden"))
    payload = {
        "found": True,
        "root": str(root),
        "cwd": project.get("cwd") or source.get("main", {}).get("cwd") or "",
        "branch": project.get("branch") or "",
        "git": project.get("git") is True,
        "staged": int(changes.get("staged") or 0),
        "files": int(changes.get("files") or 0),
        "width": int(width),
        "panelOpen": panel_open,
        "editor": project.get("editor") if isinstance(project.get("editor"), dict) else None,
        "editors": editors,
        "scripts": project.get("scripts") if isinstance(project.get("scripts"), list) else [],
        "scriptPanes": view.get("scriptPanes") if isinstance(view.get("scriptPanes"), list) else [],
        "preferences": preferences,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def settings(module, state, update=False):
    state = state_directory(module, override=state)
    if update:
        value = json.loads(sys.stdin.buffer.read(FRAME_LIMIT + 1))
        if not isinstance(value, dict) or set(value) != {"type", "id"}:
            raise ValueError("Invalid sidebar settings action")
        update_preference(state, value["type"], value["id"])
        return 0
    lock = lock_file(state, "preferences.lock")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        read_preferences(state, ensure_file=True)
    finally:
        os.close(lock)
    renderer = str(Path(module).resolve() / "tui-entry")
    environment = dict(os.environ)
    environment["REX_SIDEBAR_EDITORS"] = json.dumps(ProjectState.available_editors(environment), ensure_ascii=False)
    native_supported, native_reason = detect_native_ui_support(environment.get("REX_WORKSPACE_REX"))
    environment["REX_SIDEBAR_NATIVE_UI_SUPPORTED"] = "1" if native_supported else "0"
    if native_reason:
        environment["REX_SIDEBAR_NATIVE_UI_REASON"] = native_reason
    os.execve(renderer, [renderer, "settings", str(state), "request", sys.executable, "-B",
                         str(Path(__file__).resolve()), "settings", "--module", module, "--state-dir", str(state), "--update"],
              environment)


def locked(state):
    fd = lock_file(state)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def remove_socket(path, inode=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("refusing to remove unsafe socket: " + str(path))
    if inode is not None and info.st_ino != inode:
        raise ValueError("control socket ownership changed")
    path.unlink()


def connect_request(path, request):
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("unsafe control socket")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(3)
        connection.connect(str(path))
        connection.sendall(encode(request))
        raw = bytearray()
        while b"\n" not in raw:
            part = connection.recv(4096)
            if not part:
                raise ValueError("control socket closed before acknowledgment")
            raw.extend(part)
            if len(raw) > FRAME_LIMIT:
                raise ValueError("oversized acknowledgment")
        ack = json.loads(raw.partition(b"\n")[0])
        if not isinstance(ack, dict) or ack.get("ok") is not True:
            raise ValueError(ack.get("error", "request rejected") if isinstance(ack, dict) else "invalid acknowledgment")
        return ack


def source_identity(source):
    return (source["pid"], source["sessionId"], source["main"]["cwd"], source.get("configHome"),
            source.get("provider", "omp"), source.get("ompExecutable"), source.get("commandPath"), source.get("agentDir"))


class ProjectSlot:
    """One serial work stream per source; generations discard retired results."""

    def __init__(self, source, root, generation, hook_state_dir=None):
        self.identity = source_identity(source)
        directory = private_directory(root / "project", create=True)
        self.project = ProjectState(self.identity[2], self.identity[0], directory,
                                    omp_executable=source.get("ompExecutable") if source.get("provider", "omp") == "omp" else None,
                                    command_path=source.get("commandPath"), agent_dir=source.get("agentDir"),
                                    config_home=source.get("configHome"), provider=source.get("provider", "omp"),
                                    anchor=source.get("anchor"), hook_state_dir=hook_state_dir)
        self.generation = generation
        self.snapshot = {}
        self.pending = deque()
        self.future = None
        self.kind = None
        self.refresh_at = 0
        self.visible = True
        self.active = True
        self.event_woken = False
        self.watch_paths = self.project.watch_paths()
        self.retired = False
        self.task = None
        self.task_at = 0
        self.pr_future = None
        self.pr_wake_due_at = None
        self.pr_next_poll_at = None
        self.pr_last_fetch_at = 0.0
        self.pr_pending_wake = False
        self.pr_key = None
        self.pr_token = None
        self.pr_force = False
        self.pr_summary_digest = None
        self.preferences = DEFAULT_PREFERENCES

    def enqueue(self, kind, request=None):
        if kind in ("refresh", "task-tail") and (self.kind == kind or any(item[0] == kind for item in self.pending)):
            return
        if len(self.pending) >= 8:
            if kind in ("refresh", "task-tail"):
                return
            raise ValueError("project action queue is full")
        if kind not in ("refresh", "task-tail") and self.pending:
            head = []
            while self.pending and self.pending[0][0] not in ("refresh", "task-tail"):
                head.append(self.pending.popleft())
            self.pending.appendleft((kind, request))
            for item in reversed(head):
                self.pending.appendleft(item)
            return
        self.pending.append((kind, request))

    def refresh_soon(self, delay=0):
        if self.visible:
            self.refresh_at = min(self.refresh_at, time.monotonic() + delay)

    def execute(self, kind, request):
        if self.retired:
            return None
        project = self.project
        if kind == "refresh":
            prefs = self.preferences
            snapshot = project.refresh(
                prefs["editor"],
                int(prefs["historyLimit"]),
                show_merged_prs=bool(prefs.get("showMergedPrs", False)),
            )
            snapshot["entries"] = prefs["entries"]
            snapshot["defaultExpanded"] = list(prefs.get("defaultExpanded", DEFAULT_EXPANDED))
            snapshot["showMergedPrs"] = bool(prefs.get("showMergedPrs", False))
            return snapshot
        if kind == "diff":
            return project.diff()
        if kind == "show-commit":
            return project.show_commit(request.get("id"))
        if kind == "commit":
            return project.commit(request.get("message"))
        if kind == "run-script":
            return project.run_script(request.get("id"))
        if kind == "run-script-terminal":
            return project.script_launch_spec(request.get("id"))
        if kind == "stop-task":
            return project.stop_task(request.get("id"), force=bool(request.get("force")))
        if kind == "restart-task":
            run = project.restart_script_task(request.get("id"))
            snapshot = project.task_snapshot(run)
            token = request.get("taskToken") or (self.task["token"] if self.task else 1)
            self.task = {"token": token, "run": run, "snapshot": snapshot, "agent": False}
            return {"taskToken": self.task["token"], "task": snapshot}
        if kind == "open-task":
            run = project.open_task(request.get("id"))
            snapshot = project.task_snapshot(run)
            self.task = {"token": request["taskToken"], "run": run, "snapshot": snapshot, "agent": False}
            return {"taskToken": self.task["token"], "task": snapshot}
        if kind == "open-agent-task":
            run = project.open_agent_task(request.get("id"))
            snapshot = project.agent_task_snapshot(run)
            self.task = {"token": request["taskToken"], "run": run, "snapshot": snapshot, "agent": True}
            return {"taskToken": self.task["token"], "task": snapshot}
        if kind == "task-tail":
            if self.task is None:
                return None
            task = self.task
            try:
                snapshot = project.agent_task_snapshot(task["run"]) if task.get("agent") else project.task_snapshot(task["run"])
            except (OSError, ProjectError) as error:
                snapshot = dict(task["snapshot"], error=text(error))
                self.task = None
            if snapshot == task["snapshot"]:
                return None
            task["snapshot"] = snapshot
            return {"taskToken": task["token"], "task": snapshot}
        if kind == "close-task":
            if self.task and self.task["token"] == request.get("taskToken"):
                self.task = None
            return None
        if kind == "open-editor":
            editor = self.snapshot.get("editor") or {}
            editors = self.snapshot.get("editors") or []
            allowed = {row["id"] for row in editors if isinstance(row, dict) and row.get("available") and isinstance(row.get("id"), str)}
            if editor.get("available") and isinstance(editor.get("id"), str):
                allowed.add(editor["id"])
            requested = request.get("id")
            if requested is not None:
                if requested not in allowed and not ProjectState.is_valid_custom_editor(requested):
                    raise ProjectError("The default editor changed. Select it again.")
                preference = requested
            else:
                preference = editor.get("id") or self.preferences["editor"]
            return project.open_editor(preference)
        if kind == "open-url":
            server = next((row for row in self.snapshot.get("servers", []) if row.get("id") == request.get("id")), None)
            if not server:
                raise ProjectError("服务已停止，请刷新")
            parsed = urlparse(server.get("url", ""))
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port != server.get("port"):
                raise ProjectError("服务地址无效")
            program = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
            if not program:
                raise ProjectError("无法打开系统浏览器")
            argument = server["url"]
        elif kind == "open-pr-url":
            pr_ref = request.get("prKey") or self.pr_key or self.snapshot.get("branch", "")
            argument = project.resolve_pull_request_url(pr_ref, request)
            program = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
            if not program:
                raise ProjectError("无法打开系统浏览器")
        elif kind == "draft-pr":
            pr_ref = request.get("prKey") or self.pr_key or self.snapshot.get("branch", "")
            prompt = project.build_pull_request_prompt(pr_ref, request)
            return {"text": prompt, "notice": "Review PR prompt in agent, then press Enter"}
        else:
            raise ValueError("unknown project action")
        subprocess.Popen([program, argument], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=project._env, start_new_session=True, close_fds=True)
        return "已打开"


class Watcher:
    def __init__(self, module, scan_dir=None, emit=None, state_dir=None):
        self.module = Path(module).resolve()
        self.scan_dir = Path(scan_dir or os.environ.get("REX_WORKSPACE_SCAN_DIR") or self.module.parent / "sources").resolve()
        self.state = state_directory(self.module, override=state_dir)
        self.preferences = DEFAULT_PREFERENCES
        self.preferences_stamp = None
        self.selector = selectors.DefaultSelector()
        self.events = PathEvents()
        self.pending_sources = set()
        self.adopted_roots = set()
        self.pending_native = {}
        self.pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="rex-project")
        self.fast_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rex-fast")
        self.pr_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rex-pr")
        self._async_stdout = emit is None
        self.stdout_fd = None
        self.stdout_flags = None
        self.stdout_registered = False
        self.stdout_buffer = bytearray()
        self.emit = self._queue_stdout if self._async_stdout else emit
        self.roots = {}
        self.clients = {}
        self.servers = {}
        self.retired = []
        self.generation = 0
        self.stopping = False
        self.explicit_stop = False
        self.shutdown_at = None
        self.input = bytearray()
        self.discard_input = False
        self.lock_fd = None
        self.stdin_flags = None
        self.next_prune = 0.0

    @staticmethod
    def stdout(event):
        sys.stdout.buffer.write(encode(event))
        sys.stdout.buffer.flush()

    def _set_stdout_watch(self, enabled):
        if self.stdout_fd is None:
            return
        if enabled and not self.stdout_registered:
            self.selector.register(self.stdout_fd, selectors.EVENT_WRITE, ("stdout", None))
            self.stdout_registered = True
        elif not enabled and self.stdout_registered:
            try:
                self.selector.unregister(self.stdout_fd)
            except (KeyError, ValueError):
                pass
            self.stdout_registered = False

    def _flush_stdout(self):
        if self.stdout_fd is None:
            return
        while self.stdout_buffer:
            try:
                written = os.write(self.stdout_fd, memoryview(self.stdout_buffer))
            except InterruptedError:
                continue
            except BlockingIOError:
                break
            except (BrokenPipeError, OSError):
                self.stdout_buffer.clear()
                self._set_stdout_watch(False)
                self.stopping = True
                return
            if written <= 0:
                break
            del self.stdout_buffer[:written]
        self._set_stdout_watch(bool(self.stdout_buffer))

    def _queue_stdout(self, event):
        if self.stdout_fd is None:
            self.stdout(event)
            return
        payload = encode(event)
        if len(self.stdout_buffer) + len(payload) > MAX_STDOUT_BUFFER:
            self.stdout_buffer.clear()
            self._set_stdout_watch(False)
            self.stopping = True
            return
        self.stdout_buffer.extend(payload)
        self._flush_stdout()

    def listen(self, path, root=None):
        if os.path.lexists(path):
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("unsafe existing control socket")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.1)
                try:
                    probe.connect(str(path))
                except (ConnectionRefusedError, FileNotFoundError):
                    remove_socket(path, info.st_ino)
                else:
                    raise ValueError("source already has a live observer")
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            os.chmod(path, 0o600)
            server.listen(16)
            server.setblocking(False)
            self.selector.register(server, selectors.EVENT_READ, ("server", root))
            self.servers[root] = (server, path, path.lstat().st_ino)
        except BaseException:
            server.close()
            raise

    def acquire(self):
        self.lock_fd = lock_file(self.state)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            self.lock_fd = None
            return False
        self.listen(self.state / "control.sock")
        return True

    def release_server(self, root):
        item = self.servers.pop(root, None)
        if item:
            server, path, inode = item
            self.selector.unregister(server)
            server.close()
            remove_socket(path, inode)

    def retire_project(self, entry):
        slot = entry.get("project")
        if slot:
            slot.retired = True
            slot.pending.clear()
            self.retired.append(slot)
            entry["project"] = None

    def refresh_preferences(self):
        try:
            info = (self.state / PREFERENCES_NAME).lstat()
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size, info.st_mode)
        except FileNotFoundError:
            stamp = ()
        if self.preferences_stamp == stamp:
            return
        self.preferences_stamp = stamp
        try:
            value = read_preferences(self.state)
        except (OSError, ValueError, RecursionError) as error:
            print(text(error), file=sys.stderr, flush=True)
            return  # Preserve the last valid preferences if the file is edited by hand.
        if value == self.preferences:
            return
        pr_enabled = "pr" not in self.preferences["entries"] and "pr" in value["entries"]
        pr_disabled = "pr" in self.preferences["entries"] and "pr" not in value["entries"]
        show_merged_enabled = not bool(self.preferences.get("showMergedPrs")) and bool(value.get("showMergedPrs"))
        ui_mode_changed = self.preferences.get("uiMode") != value.get("uiMode")
        self.preferences = value
        if ui_mode_changed:
            self.emit({"type": "preferences", "uiMode": value.get("uiMode", DEFAULT_UI_MODE)})
        now = time.monotonic()
        for entry in self.roots.values():
            if slot := entry["project"]:
                slot.preferences = value
                if pr_disabled:
                    slot.pr_next_poll_at = None
                    slot.pr_wake_due_at = None
                    slot.pr_pending_wake = False
                elif (pr_enabled or show_merged_enabled) and slot.visible:
                    if show_merged_enabled:
                        self._schedule_pr_wake(slot, now)
                    elif slot.project.consume_pr_wake():
                        self._schedule_pr_wake(slot, now)
                    else:
                        interval = slot.project.pull_request_poll_interval(detail_open=(slot.pr_token is not None))
                        if interval is not None:
                            min_at = (slot.pr_last_fetch_at + PR_MIN_AUTO_INTERVAL) if slot.pr_last_fetch_at > 0 else 0.0
                            slot.pr_next_poll_at = max(now + 1.0, min_at)
                slot.refresh_soon()

    def _schedule_pr_wake(self, slot, now=None):
        if not slot.visible or "pr" not in slot.preferences["entries"]:
            return
        now = time.monotonic() if now is None else now
        if slot.pr_future is not None:
            slot.pr_pending_wake = True
        else:
            min_at = (slot.pr_last_fetch_at + PR_MIN_AUTO_INTERVAL) if slot.pr_last_fetch_at > 0 else 0.0
            slot.pr_wake_due_at = max(now + PR_HOOK_DEBOUNCE, min_at)

    def sync_events(self):
        paths = {self.scan_dir, self.state} | self.pending_sources | self.adopted_roots
        paths.update(root / "root.json" for root in self.adopted_roots)
        for name in (PREFERENCES_NAME, ADOPTED_ROOTS_NAME, PENDING_NATIVE_NAME):
            candidate = self.state / name
            if candidate.exists():
                paths.add(candidate)
        for root in self.pending_native:
            if root.is_dir():
                paths.add(root)
        for entry in self.roots.values():
            if not entry["active"]:
                continue
            paths.add(entry["root"] / "root.json")
            slot = entry["project"]
            if slot and slot.visible:
                paths.update(slot.watch_paths)
        self.events.sync(paths)

    def file_events(self):
        changed = self.events.drain()
        if not changed:
            return
        state_changed = bool(changed & {self.state, self.state / ADOPTED_ROOTS_NAME, self.state / PENDING_NATIVE_NAME})
        if self.state in changed or self.state / PREFERENCES_NAME in changed:
            self.refresh_preferences()
        pending_ready = changed & set(self.pending_native)
        source_paths = {path.parent for path in changed
                        if path.name == "root.json"
                        and (path.parent.parent == self.scan_dir or path.parent in self.adopted_roots)}
        source_paths.update(changed & (self.pending_sources | self.adopted_roots))
        if self.scan_dir in changed or state_changed or pending_ready:
            self.scan()
        elif source_paths:
            self.scan(source_paths)
        hook_dirs_changed = bool(changed & {self.state, self.state / "agy-tasks", self.state / "agent-tasks"})
        for entry in self.roots.values():
            slot = entry["project"]
            if slot and slot.visible:
                hits = changed & slot.watch_paths
                if not hits and hook_dirs_changed:
                    hook_path = slot.project._agy_hook_state_path()
                    if hook_path is not None and hook_path.is_file() and hook_path not in slot.watch_paths:
                        slot.watch_paths = slot.project.watch_paths()
                        hits = {hook_path}
                if hits:
                    agy_paths = slot.project.agy_watch_paths()
                    if (hits & agy_paths) and slot.project.consume_pr_wake():
                        self._schedule_pr_wake(slot)
                    slot.project.invalidate_git()
                    slot.event_woken = True
                    slot.refresh_soon(PROJECT_EVENT_DELAY)
        self.sync_events()  # Rearm files replaced by atomic rename.

    def _has_scan_conflict(self, session, anchor):
        for entry in self.roots.values():
            if entry["active"] and entry["root"].parent == self.scan_dir:
                source = entry.get("source") or {}
                if source.get("session") == session and source.get("anchor") == anchor:
                    return True
        try:
            candidates = list(self.scan_dir.iterdir())
        except OSError:
            return False
        for candidate in candidates:
            if not ROOT_PATTERN.fullmatch(candidate.name):
                continue
            try:
                source = read_json(private_directory(candidate) / "root.json")
                if (source.get("session") == session and source.get("anchor") == anchor
                        and not source.get("closed") and type(source.get("pid")) is int
                        and source["pid"] > 0 and alive(source["pid"])):
                    return True
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                continue
        return False

    def promote_pending_native(self):
        try:
            pending = read_pending_native(self.state)
        except (OSError, ValueError, UnicodeError, RecursionError):
            pending = {}
        drop = set()
        to_adopt = []
        for root, item in pending.items():
            if root in self.adopted_roots or (self.scan_dir / root.name).exists() or not alive(item["pid"]):
                drop.add(root)
                continue
            if not os.path.lexists(root / "root.json"):
                continue
            try:
                validated_root, source = validate_adopted_source(root)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                drop.add(root)
                continue
            drop.add(root)
            if (source.get("provider", "omp") == "omp"
                    and source["session"] == item["session"]
                    and source["anchor"] == item["anchor"]
                    and source["pid"] == item["pid"]
                    and "omp" in self.preferences["autoShow"]
                    and not self._has_scan_conflict(item["session"], item["anchor"])):
                to_adopt.append(validated_root)
        if to_adopt:
            try:
                adopt(self.module, self.state, self.scan_dir, to_adopt)
                self.adopted_roots.update(to_adopt)
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                pass
        if drop:
            try:
                _prune_pending_native(self.state, drop)
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                pass
            for root in drop:
                pending.pop(root, None)
        self.pending_native = pending

    def check_pending_native(self):
        if self.shutdown_at is not None or not self.pending_native:
            return
        for root, item in self.pending_native.items():
            if (not alive(item["pid"])
                    or (self.scan_dir / root.name).exists()
                    or os.path.lexists(root / "root.json")):
                self.scan()
                self.sync_events()
                return

    def scan(self, targets=None):
        self.refresh_preferences()
        found = set()
        scan_entries = ()
        if targets is None:
            self.pending_sources.clear()
            try:
                self.adopted_roots = read_adopted_roots(self.state)
            except (OSError, ValueError, UnicodeError, RecursionError):
                self.adopted_roots = set()
            self.promote_pending_native()
            paths = set(self.adopted_roots)
            try:
                scan_entries = tuple(self.scan_dir.iterdir())
                paths.update(scan_entries)
            except OSError:
                scan_entries = ()
        else:
            targets = {Path(path) for path in targets
                       if Path(path).parent == self.scan_dir or Path(path) in self.adopted_roots}
            self.pending_sources.difference_update(targets)
            paths = targets
        try:
            for path in paths:
                if not ROOT_PATTERN.fullmatch(path.name):
                    continue
                try:
                    if path in self.adopted_roots:
                        root, source = validate_adopted_source(path)
                    else:
                        root, source = validate_source(path)
                    key = str(root)
                    found.add(key)
                    entry = self.roots.get(key)
                    identity = source_identity(source)
                    if entry is None:
                        # A module-level singleton is insufficient when two Rex
                        # profiles scan the same OMP source. Claim the root first.
                        root_lock = lock_file(root, "workspace.lock")
                        try:
                            fcntl.flock(root_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            self.listen(root / "control.sock", key)
                        except BaseException:
                            os.close(root_lock)
                            raise
                        try:
                            layout = read_json(root / "workspace.json")
                        except (OSError, ValueError, UnicodeError, RecursionError):
                            layout = None
                        entry = {"root": root, "source": None, "project": None, "active": True,
                                 "identity": identity, "lock_fd": root_lock}
                        self.roots[key] = entry
                    else:
                        layout = None
                        if not entry["active"]:
                            self.listen(root / "control.sock", key)
                            try:
                                layout = read_json(root / "workspace.json")
                            except (OSError, ValueError, UnicodeError, RecursionError):
                                pass
                        if entry["identity"] != identity:
                            self.retire_project(entry)
                        entry["identity"] = identity
                    if source != entry["source"] or not entry["active"]:
                        entry["source"] = source
                        entry["active"] = True
                        provider = source.get("provider", "omp")
                        self.emit({"type": "source", "root": key, "source": source, "layout": layout,
                                   "preserve_window": path in self.adopted_roots,
                                   "auto_show": ("omp" if provider == "omp-cli" else provider) in self.preferences["autoShow"]})
                except FileNotFoundError:
                    if path.is_dir() and alive(int(ROOT_PATTERN.fullmatch(path.name)[2])):
                        self.pending_sources.add(path)
                except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                    continue  # One corrupt/private legacy source never hides other sessions.
        except OSError:
            pass
        for key, entry in list(self.roots.items()):
            if entry["active"] and key not in found and (targets is None or entry["root"] in targets):
                entry["active"] = False
                self.retire_project(entry)
                self.emit({"type": "gone", "root": key})
                self.release_server(key)
        if targets is None:
            self._close_dead_root_views(scan_entries)

    def _close_dead_root_views(self, candidates):
        """Mark view.json closed for dead sources so orphaned TUI panels exit cleanly."""
        for path in candidates:
            match = ROOT_PATTERN.fullmatch(path.name)
            if not match or int(match[1]) != os.getuid():
                continue
            key = str(path)
            if key in self.roots or alive(int(match[2])):
                continue
            view_path = path / "view.json"
            if not view_path.is_file():
                continue
            try:
                view_data = read_json(view_path)
                if view_data.get("closed") is True:
                    continue
                atomic_json(path, "view.json", dict(view_data, closed=True))
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                continue

    def root_entry(self, value, active=True):
        if not isinstance(value, str):
            raise ValueError("missing source root")
        root = private_directory(value)
        entry = self.roots.get(str(root))
        if entry is None or (active and not entry["active"]):
            raise ValueError("unknown or inactive source")
        if active:
            if root in self.adopted_roots:
                _, source = validate_adopted_source(root)
            else:
                _, source = validate_source(root)
            identity = source_identity(source)
            if identity != entry["identity"]:
                raise ValueError("source changed; wait for fresh snapshot")
        return entry

    def command(self, command):
        if not isinstance(command, dict):
            raise ValueError("command must be an object")
        kind = command.get("type")
        if kind == "stop":
            self.stopping = self.explicit_stop = True
            return
        if self.shutdown_at is not None and kind not in ("publish", "forget", "managed"):
            raise ValueError("watcher is shutting down")
        if kind == "managed":
            write_managed_panes(self.state, command.get("entries"))
            return
        if kind == "publish" and command.get("name") in ("root.json", PREFERENCES_NAME):
            raise ValueError("this snapshot is not owned by the controller")
        entry = self.root_entry(command.get("root"), active=kind not in ("publish", "forget", "suspend"))
        root = str(entry["root"])
        if kind == "publish":
            atomic_json(entry["root"], command.get("name"), command.get("data"))
        elif kind == "forget":
            self.retire_project(entry)
            if not entry["active"]:
                self.roots.pop(root, None)
                source = entry["source"]
                if source.get("provider", "omp") != "omp" and not alive(source["pid"]):
                    # Keep the project directory and any detached script logs.
                    (entry["root"] / "root.json").unlink(missing_ok=True)
                os.close(entry["lock_fd"])
        elif kind == "observe":
            if entry["project"] is None:
                self.generation += 1
                entry["project"] = ProjectSlot(entry["source"], entry["root"], self.generation, hook_state_dir=self.state)
                entry["project"].preferences = self.preferences
            slot = entry["project"]
            was_hidden = not slot.visible
            slot.visible = True
            if was_hidden:
                slot.project.invalidate_git()
                if "pr" in slot.preferences["entries"]:
                    now = time.monotonic()
                    if slot.project.consume_pr_wake():
                        self._schedule_pr_wake(slot, now)
                    else:
                        interval = slot.project.pull_request_poll_interval(detail_open=(slot.pr_token is not None))
                        if interval is not None:
                            min_at = (slot.pr_last_fetch_at + PR_MIN_AUTO_INTERVAL) if slot.pr_last_fetch_at > 0 else 0.0
                            slot.pr_next_poll_at = max(now + 1.0, min_at)
            slot.refresh_soon()
            self.sync_events()
        elif kind == "suspend":
            if slot := entry["project"]:
                slot.visible = False
                slot.pr_next_poll_at = None
                slot.pr_wake_due_at = None
                slot.pr_pending_wake = False
                slot.pending = deque(item for item in slot.pending if item[0] not in ("refresh", "task-tail"))
                self.sync_events()
        elif kind == "focus":
            if slot := entry["project"]:
                is_active = bool(command.get("active"))
                became_active = is_active and not slot.active
                slot.active = is_active
                if became_active and slot.visible:
                    slot.project.invalidate_git()
                    slot.event_woken = True
                    slot.refresh_soon(0)
        elif kind == "curate-scripts":
            request_script_curation(entry["root"])
            self.emit({"type": "response", "root": root, "event": {
                "type": "notice", "text": ""}})
        elif kind == "project":
            slot = entry.get("project")
            request = command.get("request")
            if not slot or not isinstance(request, dict):
                raise ValueError("project is not observed")
            action = request.get("type")
            if action == "set-editor":
                target_id = request.get("id")
                if not is_valid_editor_preference(target_id):
                    raise ValueError("unknown editor preference")
                updated = update_preference(self.state, "set-editor", target_id)
                self.preferences = updated
                for other in self.roots.values():
                    if other.get("project"):
                        other["project"].preferences = updated
                        other["project"].refresh_soon()
                self.emit({"type": "response", "root": root, "event": {
                    "type": "notice", "text": "默认打开方式: " + editor_label_for(target_id)}})
                return
            if action == "open-pr":
                if type(request.get("prToken")) is not int or request["prToken"] < 1:
                    raise ValueError("invalid pr view token")
                slot.pr_token = request["prToken"]
                req_id = request.get("id")
                if isinstance(req_id, str) and req_id:
                    slot.pr_key = req_id
                slot.project.reset_pull_request_backoff()
                branch = slot.snapshot.get("branch", "")
                show_merged = bool(slot.preferences.get("showMergedPrs", False))
                summaries = slot.project.cached_pull_request_summaries(include_merged=show_merged)
                lookup = slot.pr_key or (branch if branch not in ("", "detached") else None)
                cached = slot.project.cached_pull_request_detail(lookup, include_merged=show_merged)
                has_targets = slot.project.has_pr_targets()
                if cached is not None:
                    if cached.get("key"):
                        slot.pr_key = cached["key"]
                    self.emit({"type": "response", "root": root, "event": {
                        "type": "pr", "prToken": slot.pr_token, "pr": cached,
                        "prs": summaries, "activeKey": cached.get("key", "")}})
                    if slot.pr_future is None and has_targets:
                        slot.pr_wake_due_at = None
                        slot.pr_next_poll_at = None
                        slot.pr_force = False
                        slot.pr_future = self.pr_pool.submit(
                            slot.project.poll_pull_request,
                            active_key=slot.pr_key, include_details=True, force=False, include_merged=show_merged)
                else:
                    if not has_targets:
                        slot.pr_token = None
                        self.emit({"type": "response", "root": root, "event": {
                            "type": "notice", "error": True, "text": "No pull request available"}})
                    elif slot.pr_future is None:
                        slot.pr_wake_due_at = None
                        slot.pr_next_poll_at = None
                        slot.pr_force = True
                        slot.pr_future = self.pr_pool.submit(
                            slot.project.poll_pull_request,
                            active_key=slot.pr_key, include_details=True, force=True, include_merged=show_merged)
                    else:
                        slot.pr_force = True
                return
            if action == "select-pr":
                req_id = request.get("id")
                if slot.pr_token is None or not isinstance(req_id, str) or not req_id:
                    raise ValueError("invalid pr selection")
                slot.pr_key = req_id
                show_merged = bool(slot.preferences.get("showMergedPrs", False))
                summaries = slot.project.cached_pull_request_summaries(include_merged=show_merged)
                cached = slot.project.cached_pull_request_detail(slot.pr_key, include_merged=show_merged)
                if cached is not None:
                    self.emit({"type": "response", "root": root, "event": {
                        "type": "pr", "prToken": slot.pr_token, "pr": cached,
                        "prs": summaries, "activeKey": cached.get("key", "")}})
                if slot.pr_future is None and slot.project.has_pr_targets():
                    slot.pr_wake_due_at = None
                    slot.pr_next_poll_at = None
                    slot.pr_force = False
                    slot.pr_future = self.pr_pool.submit(
                        slot.project.poll_pull_request,
                        active_key=slot.pr_key, include_details=True, force=False, include_merged=show_merged)
                return
            if action == "close-pr":
                if type(request.get("prToken")) is not int or request["prToken"] < 1:
                    raise ValueError("invalid pr view token")
                if slot.pr_token == request["prToken"]:
                    slot.pr_token = None
                    interval = slot.project.pull_request_poll_interval(detail_open=False)
                    slot.pr_next_poll_at = (
                        (time.monotonic() + interval)
                        if (interval is not None and slot.visible and "pr" in slot.preferences["entries"])
                        else None
                    )
                return
            if action == "refresh-pr":
                slot.project.reset_pull_request_backoff()
                if not slot.project.has_pr_targets():
                    self.emit({"type": "response", "root": root, "event": {
                        "type": "notice", "error": True, "text": "No pull request available"}})
                    return
                if slot.pr_future is None:
                    slot.pr_wake_due_at = None
                    slot.pr_next_poll_at = None
                    slot.pr_force = True
                    slot.pr_future = self.pr_pool.submit(
                        slot.project.poll_pull_request,
                        active_key=slot.pr_key,
                        include_details=(slot.pr_token is not None), force=True,
                        include_merged=bool(slot.preferences.get("showMergedPrs", False)))
                else:
                    slot.pr_force = True
                return
            if action not in ("diff", "show-commit", "commit", "run-script", "run-script-terminal", "open-task", "open-agent-task",
                              "close-task", "stop-task", "restart-task", "open-editor", "open-url", "open-pr-url", "draft-pr"):
                raise ValueError("unknown project action")
            if action in ("run-script", "run-script-terminal", "open-task", "open-agent-task", "open-url", "stop-task", "restart-task", "show-commit"):
                if action == "open-url":
                    rows = slot.snapshot.get("servers", [])
                elif action == "stop-task":
                    rows = [*slot.snapshot.get("agentTasks", []), *slot.snapshot.get("scripts", [])]
                elif action == "open-agent-task":
                    rows = [*slot.snapshot.get("agentTasks", []), *slot.snapshot.get("subagents", [])]
                elif action == "show-commit":
                    rows = slot.snapshot.get("history") or []
                else:
                    rows = slot.snapshot.get("scripts", [])
                if not isinstance(request.get("id"), str) or not any(row.get("id") == request["id"] for row in rows):
                    raise ValueError("item is not in current project snapshot")
            if action in ("open-task", "open-agent-task", "close-task") and (type(request.get("taskToken")) is not int or request["taskToken"] < 1):
                raise ValueError("invalid task view token")
            slot.enqueue(action, dict(request))
        else:
            raise ValueError("unknown worker command")

    def project_tick(self):
        now = time.monotonic()
        for key, entry in list(self.roots.items()):
            slot = entry.get("project")
            if not slot:
                continue
            if slot.future and slot.future.done():
                future, kind = slot.future, slot.kind
                slot.future, slot.kind = None, None
                try:
                    result = future.result()
                    if kind == "refresh":
                        initial_refresh = not slot.snapshot
                        slot.snapshot = result
                        if initial_refresh and slot.project.consume_pr_wake():
                            self._schedule_pr_wake(slot, now)
                        if slot.visible:
                            self.emit({"type": "project", "root": key, "project": result})
                            slot.watch_paths = slot.project.watch_paths()
                            self.sync_events()
                    elif kind in ("open-task", "open-agent-task", "restart-task", "task-tail"):
                        if result is not None:
                            self.emit({"type": "response", "root": key, "event": dict(result, type="task")})
                    elif kind == "run-script-terminal":
                        if result is not None:
                            self.emit({"type": "response", "root": key, "event": {"type": "script-terminal", "spec": result}})
                    elif kind == "draft-pr":
                        if result is not None:
                            self.emit({"type": "response", "root": key, "event": {
                                "type": "draft-input", "text": result["text"], "notice": result["notice"]}})
                    elif kind == "show-commit":
                        self.emit({"type": "response", "root": key, "event": {
                            "type": "diff", "title": result["title"], "text": text(result["text"], 120000)}})
                    elif kind != "close-task":
                        self.emit({"type": "response", "root": key, "event": {
                            "type": "diff" if kind == "diff" else "notice", "text": text(result, 120000 if kind == "diff" else 2000)}})
                except Exception as error:
                    self.emit({"type": "response", "root": key, "event": {"type": "notice", "error": True, "text": text(error)}})
                if kind not in ("refresh", "task-tail", "close-task", "open-pr-url", "draft-pr"):
                    slot.refresh_soon()
                if kind == "stop-task" and slot.task is not None:
                    slot.enqueue("task-tail")
            if slot.pr_future and slot.pr_future.done():
                pr_future = slot.pr_future
                was_force = slot.pr_force
                slot.pr_future = None
                slot.pr_force = False
                slot.pr_last_fetch_at = now
                try:
                    detail = pr_future.result()
                    show_merged = bool(slot.preferences.get("showMergedPrs", False))
                    summaries = slot.project.cached_pull_request_summaries(include_merged=show_merged)
                    summary_digest = json.dumps(summaries, sort_keys=True, ensure_ascii=False) if summaries else None
                    if summary_digest != slot.pr_summary_digest:
                        slot.pr_summary_digest = summary_digest
                        slot.refresh_soon(0)
                    if detail is None and summaries:
                        detail = slot.project.cached_pull_request_detail(slot.pr_key, include_merged=show_merged)
                    if slot.pr_token is not None:
                        if detail is not None:
                            if detail.get("key"):
                                slot.pr_key = detail["key"]
                            self.emit({"type": "response", "root": key, "event": {
                                "type": "pr", "prToken": slot.pr_token, "pr": detail,
                                "prs": summaries, "activeKey": detail.get("key", "")}})
                        elif was_force:
                            self.emit({"type": "response", "root": key, "event": {
                                "type": "notice", "error": True, "text": "No pull request found"}})
                    elif was_force:
                        if detail is not None:
                            self.emit({"type": "response", "root": key, "event": {
                                "type": "notice", "text": "PR #%s refreshed" % detail["number"]}})
                        else:
                            self.emit({"type": "response", "root": key, "event": {
                                "type": "notice", "text": "No pull request found"}})
                except Exception as error:
                    if was_force:
                        self.emit({"type": "response", "root": key, "event": {
                            "type": "notice", "error": True, "text": text(error)}})
                if slot.pr_pending_wake:
                    slot.pr_pending_wake = False
                    if slot.visible and "pr" in slot.preferences["entries"]:
                        slot.pr_wake_due_at = now + PR_MIN_AUTO_INTERVAL
                else:
                    interval = slot.project.pull_request_poll_interval(detail_open=(slot.pr_token is not None))
                    slot.pr_next_poll_at = (
                        (now + interval)
                        if (interval is not None and slot.visible and "pr" in slot.preferences["entries"])
                        else None
                    )
            wake_due = slot.pr_wake_due_at is not None and now >= slot.pr_wake_due_at
            poll_due = slot.pr_next_poll_at is not None and now >= slot.pr_next_poll_at
            if (slot.visible and "pr" in slot.preferences["entries"]
                    and slot.pr_future is None
                    and (wake_due or poll_due)):
                slot.pr_wake_due_at = None
                slot.pr_next_poll_at = None
                if slot.project.has_pr_targets():
                    slot.pr_force = False
                    slot.pr_future = self.pr_pool.submit(
                        slot.project.poll_pull_request,
                        active_key=slot.pr_key,
                        include_details=(slot.pr_token is not None),
                        force=False,
                        include_merged=bool(slot.preferences.get("showMergedPrs", False)),
                    )
                elif slot.pr_summary_digest is not None:
                    slot.pr_summary_digest = None
                    slot.refresh_soon(0)
            if slot.visible and slot.kind != "refresh" and now >= slot.refresh_at:
                slot.enqueue("refresh")
                interval = ACTIVE_PROJECT_REFRESH_INTERVAL if slot.active else PROJECT_REFRESH_INTERVAL
                slot.refresh_at = now + interval
            if slot.visible and slot.task is not None and now - slot.task_at >= 1:
                slot.enqueue("task-tail")
                slot.task_at = now
            if slot.future is None and slot.pending:
                slot.kind, request = slot.pending.popleft()
                use_fast = slot.kind != "refresh" or slot.active or slot.event_woken
                if slot.kind == "refresh":
                    slot.event_woken = False
                executor = self.fast_pool if use_fast else self.pool
                slot.future = executor.submit(slot.execute, slot.kind, request)
        remaining = []
        for slot in self.retired:
            if (slot.future and not slot.future.done()) or (slot.pr_future and not slot.pr_future.done()):
                remaining.append(slot)
            else:
                slot.project.close()
        self.retired = remaining

    def target_request(self, message, socket_root):
        if not isinstance(message, dict):
            raise ValueError("request envelope must be an object")
        if message.get("type") == "stop" and socket_root is None:
            if self.shutdown_at is None:
                self.explicit_stop = True
                self.shutdown_at = time.monotonic() + 12
                for entry in self.roots.values():
                    self.retire_project(entry)
                self.emit({"type": "shutdown"})
            return
        if message.get("type") != "request" or message.get("view") not in ("panel", "detail", "preview") or not isinstance(message.get("request"), dict):
            raise ValueError("invalid UI request envelope")
        if socket_root is None:
            session, anchor = message.get("session"), message.get("anchor")
            if not isinstance(session, str) or not isinstance(anchor, str):
                raise ValueError("session and anchor required")
            matches = []
            for key, entry in self.roots.items():
                if not entry["active"] or entry["source"]["session"] != session:
                    continue
                provider = message.get("provider")
                source_provider = entry["source"].get("provider", "omp")
                if provider and source_provider != provider and not (provider == "omp" and source_provider == "omp-cli"):
                    continue
                try:
                    self.root_entry(key)
                except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                    continue
                blocks = [entry["source"]["anchor"]]
                try:
                    layout = read_json(entry["root"] / "workspace.json")
                    if (layout.get("v") == 2 and layout.get("controller") == "lua"
                            and layout.get("ompPid") == entry["source"]["pid"]
                            and layout.get("session") == session and layout.get("anchor") == entry["source"]["anchor"]
                            and layout.get("sessionId") == entry["source"]["sessionId"]):
                        blocks.extend(layout.get(name) for name in ("panel", "detail", "preview", "terminal"))
                except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                    pass
                if anchor in blocks:
                    matches.append(key)
            if len(matches) > 1:
                raise ValueError("multiple workspace sources match this session/block")
            if not matches:
                raise ValueError("no unique workspace matches this session/block")
            socket_root = matches[0]
        self.root_entry(socket_root)
        self.emit({"type": "request", "root": socket_root, "view": message["view"], "request": message["request"]})

    def disconnect(self, client):
        connection = client["socket"]
        self.clients.pop(connection.fileno(), None)
        self.selector.unregister(connection)
        connection.close()

    def receive(self, client, mask):
        connection = client["socket"]
        if mask & selectors.EVENT_WRITE:
            sent = connection.send(client["output"])
            del client["output"][:sent]
            if not client["output"]:
                self.disconnect(client)
            return
        data = connection.recv(65536)
        if not data:
            self.disconnect(client)
            return
        client["input"].extend(data)
        if len(client["input"]) > FRAME_LIMIT:
            error = "request exceeds 1MiB"
        elif b"\n" not in client["input"]:
            return
        else:
            try:
                message = json.loads(client["input"].partition(b"\n")[0])
                self.target_request(message, client["root"])
                client["output"] = bytearray(encode({"ok": True}))
                self.selector.modify(connection, selectors.EVENT_WRITE, ("client", client))
                return
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as exception:
                error = text(exception)
        client["output"] = bytearray(encode({"ok": False, "error": error}))
        self.selector.modify(connection, selectors.EVENT_WRITE, ("client", client))

    def stdin(self):
        data = os.read(sys.stdin.fileno(), 65536)
        if not data:
            self.stopping = True
            return
        for part in data.splitlines(keepends=True):
            complete = part.endswith(b"\n")
            if not self.discard_input:
                self.input.extend(part)
                if len(self.input) > FRAME_LIMIT:
                    self.input.clear()
                    self.discard_input = True
            if complete:
                if not self.discard_input:
                    command = None
                    try:
                        command = json.loads(self.input)
                        self.command(command)
                    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
                        root = command.get("root") if isinstance(command, dict) else None
                        self.emit({"type": "response", "root": root, "event": {"type": "notice", "error": True, "text": text(error)}})
                self.input.clear()
                self.discard_input = False

    def prune_stale_sources(self):
        now = time.time()
        try:
            candidates = list(self.scan_dir.iterdir())
        except OSError:
            return
        for path in candidates:
            match = ROOT_PATTERN.fullmatch(path.name)
            if not match or int(match[1]) != os.getuid():
                continue
            key = str(path)
            if key in self.roots or alive(int(match[2])):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                    continue
                if now - info.st_mtime < STALE_SOURCE_MAX_AGE:
                    continue
                shutil.rmtree(path, ignore_errors=True)
            except OSError:
                continue

    def run(self):
        try:
            if not self.acquire():
                return 0
            self.stdin_flags = fcntl.fcntl(sys.stdin.fileno(), fcntl.F_GETFL)
            os.set_blocking(sys.stdin.fileno(), False)
            self.selector.register(sys.stdin.fileno(), selectors.EVENT_READ, ("stdin", None))
            if self._async_stdout:
                self.stdout_fd = sys.stdout.fileno()
                self.stdout_flags = fcntl.fcntl(self.stdout_fd, fcntl.F_GETFL)
                os.set_blocking(self.stdout_fd, False)
            if self.events.queue is not None:
                self.sync_events()
                self.selector.register(self.events, selectors.EVENT_READ, ("files", None))
            self.refresh_preferences()
            try:
                managed = read_managed_panes(self.state)
            except (OSError, ValueError, UnicodeError, RecursionError):
                managed = []
            self.emit({"type": "ready", "pid": os.getpid(), "managed": managed,
                       "uiMode": self.preferences.get("uiMode", DEFAULT_UI_MODE)})
            next_scan = 0
            while not self.stopping:
                now = time.monotonic()
                if self.shutdown_at is not None and now >= self.shutdown_at:
                    break
                if self.shutdown_at is None and now >= next_scan:
                    self.scan()
                    if now >= self.next_prune:
                        self.prune_stale_sources()
                        self.next_prune = now + STALE_SOURCE_PRUNE_INTERVAL
                    self.sync_events()
                    next_scan = now + SOURCE_REFRESH_INTERVAL
                else:
                    self.check_pending_native()
                self.project_tick()
                busy = any(entry["project"] and (entry["project"].future or entry["project"].pr_future)
                           for entry in self.roots.values())
                for key, mask in self.selector.select(0.05 if busy else 0.25):
                    kind, payload = key.data
                    try:
                        if kind == "stdin":
                            self.stdin()
                        elif kind == "stdout":
                            self._flush_stdout()
                        elif kind == "files":
                            if self.shutdown_at is None:
                                self.file_events()
                            else:
                                self.events.drain()
                        elif kind == "server":
                            connection, _ = key.fileobj.accept()
                            connection.setblocking(False)
                            if len(self.clients) >= 64:
                                connection.close()
                                continue
                            client = {"socket": connection, "root": payload, "input": bytearray(), "output": bytearray(), "at": time.monotonic()}
                            self.clients[connection.fileno()] = client
                            self.selector.register(connection, selectors.EVENT_READ, ("client", client))
                        else:
                            self.receive(payload, mask)
                    except (OSError, ValueError) as error:
                        if kind == "client" and payload["socket"].fileno() >= 0:
                            self.disconnect(payload)
                        print(text(error), file=sys.stderr, flush=True)
                for client in list(self.clients.values()):
                    if time.monotonic() - client["at"] > 3:
                        self.disconnect(client)
            # A stop ack must be delivered before closing sockets. This does not
            # wait for Lua to handle shutdown and cannot deadlock its event loop.
            if self._async_stdout and self.stdout_buffer:
                self._flush_stdout()
            for client in list(self.clients.values()):
                if client["output"]:
                    try:
                        client["socket"].send(client["output"])
                    except OSError:
                        pass
            return 0
        finally:
            self.close()

    def close(self):
        for entry in self.roots.values():
            self.retire_project(entry)
        for slot in self.retired:
            slot.retired = True
        for client in list(self.clients.values()):
            self.disconnect(client)
        for root in list(self.servers):
            self.release_server(root)
        for entry in self.roots.values():
            os.close(entry["lock_fd"])
        self.roots.clear()
        self.selector.close()
        self.events.close()
        self.stdout_registered = False
        if self.stdin_flags is not None:
            fcntl.fcntl(sys.stdin.fileno(), fcntl.F_SETFL, self.stdin_flags)
            self.stdin_flags = None
        if self.stdout_flags is not None and self.stdout_fd is not None:
            try:
                fcntl.fcntl(self.stdout_fd, fcntl.F_SETFL, self.stdout_flags)
            except OSError:
                pass
            self.stdout_flags = None
            self.stdout_fd = None
        # Never close ProjectState while a serial action holds its lock; drain
        # queued OS work before releasing observers, without signaling services.
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.fast_pool.shutdown(wait=True, cancel_futures=True)
        self.pr_pool.shutdown(wait=True, cancel_futures=True)
        for slot in self.retired:
            slot.project.close()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None




def start(module, rex, state_dir=None, scan_dir=None, python=None):
    module = Path(module).resolve()
    state = state_directory(module, override=state_dir)
    scan = Path(scan_dir or os.environ.get("REX_WORKSPACE_SCAN_DIR") or module.parent / "sources").resolve()
    python = python or sys.executable
    fd = lock_file(state, "start.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if locked(state):
            return 0
        log_fd = open_private(state / "watcher.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            child = subprocess.Popen([rex, "--autostart=false", "do", str(module / "lua" / "watcher.lua"),
                                      "--all", "module=" + str(module), "state_dir=" + str(state),
                                      "scan_dir=" + str(scan), "python=" + python,
                                      "rex_binary=" + rex], stdin=subprocess.DEVNULL,
                                     stdout=log_fd, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
                                     env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", OMP_CONFIG_SYNC="0",
                                              REX_WORKSPACE_REX=rex, REX_WORKSPACE_STATE_DIR=str(state),
                                              REX_WORKSPACE_SCAN_DIR=str(scan)))
        finally:
            os.close(log_fd)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if locked(state):
                return 0
            if child.poll() is not None:
                raise ValueError("Rex watcher exited before ready; see " + str(state / "watcher.log"))
            time.sleep(0.05)
        raise ValueError("Rex watcher did not acquire singleton; see " + str(state / "watcher.log"))
    finally:
        os.close(fd)


def stop(module, state_dir=None):
    try:
        state = state_directory(module, create=False, override=state_dir)
        if not locked(state):
            return 0
        connect_request(state / "control.sock", {"type": "stop"})
        # Installer can safely replace files after this command returns. The
        # daemon releases its lock only after all own cleanup has completed.
        deadline = time.monotonic() + 15
        while locked(state):
            if time.monotonic() >= deadline:
                raise ValueError("watcher is still shutting down")
            time.sleep(0.05)
        return 0
    except FileNotFoundError:
        return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("watch", "start", "stop"):
        command = commands.add_parser(name)
        command.add_argument("--module", required=True)
        command.add_argument("--state-dir")
        if name in ("watch", "start"):
            command.add_argument("--scan-dir")
        if name == "start":
            command.add_argument("--rex", required=True)
            command.add_argument("--python", default=sys.executable)
    command = commands.add_parser("adopt", help="Opt in live native legacy roots without starting an observer")
    command.add_argument("--module", required=True)
    command.add_argument("--state-dir", required=True)
    command.add_argument("--scan-dir", required=True)
    command.add_argument("roots", nargs="+")
    command = commands.add_parser("request")
    command.add_argument("--root")
    command.add_argument("--module", default=str(Path(__file__).resolve().parent))
    command.add_argument("--state-dir")
    command.add_argument("--session")
    command.add_argument("--anchor")
    command.add_argument("--provider", choices=(*AGENTS, "omp-cli"))
    command.add_argument("--view", choices=("panel", "detail", "preview"), required=True)
    command = commands.add_parser("settings", help="Open Rex Sidebar settings")
    command.add_argument("--module", default=str(Path(__file__).resolve().parent))
    command.add_argument("--state-dir")
    command.add_argument("--update", action="store_true", help=argparse.SUPPRESS)
    command = commands.add_parser("prefs", help="Read or update Rex Sidebar preferences as JSON")
    command.add_argument("--module", default=str(Path(__file__).resolve().parent))
    command.add_argument("--state-dir")
    command.add_argument("--set", dest="set_prefs", action="store_true")
    command = commands.add_parser("inspect", help="Inspect current workspace snapshot for a session/block as JSON")
    command.add_argument("--module", default=str(Path(__file__).resolve().parent))
    command.add_argument("--state-dir")
    command.add_argument("--scan-dir")
    command.add_argument("--session", required=True)
    command.add_argument("--anchor", required=True)
    command = commands.add_parser("scripts", help="Inspect candidates or replace curated commands without executing them")
    command.add_argument("--cwd", help="Project checkout (required except for guide)")
    script_commands = command.add_subparsers(dest="script_action", required=True)
    script_commands.add_parser("guide", help="Read the agent workflow for configuring scripts")
    script_commands.add_parser("list")
    script_commands.add_parser("discover")
    replace = script_commands.add_parser("set")
    replace.add_argument("--revision", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "watch":
            return Watcher(args.module, args.scan_dir, state_dir=args.state_dir).run()
        if args.command == "start":
            return start(args.module, args.rex, args.state_dir, args.scan_dir, args.python)
        if args.command == "stop":
            return stop(args.module, args.state_dir)
        if args.command == "adopt":
            return adopt(args.module, args.state_dir, args.scan_dir, args.roots)
        if args.command == "settings":
            return settings(args.module, args.state_dir, args.update)
        if args.command == "prefs":
            return prefs_command(args.module, args.state_dir, args.set_prefs)
        if args.command == "inspect":
            return inspect_workspace(args.module, args.state_dir, args.scan_dir, args.session, args.anchor)
        if args.command == "scripts":
            if args.script_action == "guide":
                print("""Configure scripts for the current Rex sidebar:
1. Run `rex-sidebar scripts --cwd "$PWD" discover` from the agent's project checkout.
   Read project docs and relevant manifests to identify useful workflows. Prefer the
   project's existing entry points. Only if necessary, create a small repo-owned
   wrapper to compose verified steps; don't duplicate build or service logic.
2. Keep existing selections unless the user asked to change them. Use names that
   describe the outcome, checkout-relative working directories, and no secrets.
3. Save the full list with `rex-sidebar scripts --cwd "$PWD" set --revision REVISION`
   using `project.revision` from discovery. Pass a JSON object on stdin:
   {"scripts":[{"name":"Build","command":"./scripts/build.sh","cwd":"."}]}
   Add `"interactive":true` for scripts that need a TTY or user input so they run in
   an interactive Rex pane below the sidebar. Use real project commands. If the revision
   changed, rediscover and reconcile.
4. Report what you saved. Do not run any selected command, build, test, or start a
   service to configure the sidebar. Running a script is a separate user action.""")
                return 0
            if args.cwd is None:
                parser.error("scripts list, discover, and set require --cwd")
            cwd = Path(args.cwd).expanduser().resolve(strict=True)
            if not cwd.is_dir():
                raise ValueError("cwd must be an existing directory")
            with tempfile.TemporaryDirectory(prefix="rex-project-commands-") as state_dir:
                project = ProjectState(str(cwd), os.getpid(), state_dir)
                try:
                    if args.script_action == "set":
                        raw = sys.stdin.buffer.read(FRAME_LIMIT + 1)
                        if len(raw) > FRAME_LIMIT:
                            raise ValueError("script configuration exceeds 1MiB")
                        value = json.loads(raw)
                        if not isinstance(value, dict) or set(value) != {"scripts"} or not isinstance(value["scripts"], list):
                            raise ValueError("stdin must be an object containing a scripts array")
                        project.set_scripts(value["scripts"], args.revision)
                    result = project.candidate_snapshot() if args.script_action == "discover" else project.script_snapshot()
                    result["editor"] = project.editor_info()
                    print(json.dumps(result, ensure_ascii=False))
                finally:
                    project.close()
            return 0
        raw = sys.stdin.buffer.read(FRAME_LIMIT + 1)
        if len(raw) > FRAME_LIMIT:
            raise ValueError("request exceeds 1MiB")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("request must be an object")
        envelope = {"type": "request", "view": args.view, "request": request}
        if args.root:
            if args.session or args.anchor:
                raise ValueError("use root or session/anchor, not both")
            root, _ = validate_source(args.root)
            path = root / "control.sock"
        else:
            if not args.session or not args.anchor:
                raise ValueError("root or session and anchor required")
            envelope.update(session=args.session, anchor=args.anchor)
            if args.provider:
                envelope["provider"] = args.provider
            path = state_directory(args.module, create=False, override=args.state_dir) / "control.sock"
        connect_request(path, envelope)
        return 0
    except BrokenPipeError:
        # Avoid a second BrokenPipe during interpreter stdout finalization.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, ProjectError) as error:
        print(text(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
