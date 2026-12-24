#!/usr/bin/env python3
"""Native AGY hooks: name a wrapper-owned Rex tab from its first task, once."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

from launcher import UUID, own_rex, rex_environment
from worker import atomic_json, digest, open_private, private_directory, read_json, validate_source

FIRST_SENTENCE = re.compile(r"\n+|[。！？!?]+|(?<=\.)\s+")
GREETING = re.compile(r"(?:hi|hello|hey|你好|您好|嗨)[.!！。?？]*", re.I)
GENERIC = re.compile(r"(?:agy|antigravity|terminal|shell|zsh|bash|new tab|untitled|window(?:[- :]*[0-9a-f]+)?)", re.I)
CREDENTIAL = re.compile(r"(?:api[_ -]?key|password|secret|token)\s*[:=]|-----BEGIN .*PRIVATE KEY|\b(?:sk-|ghp_|gho_|AIza)[A-Za-z0-9_-]{12,}", re.I)
EXPLICIT_TITLE = re.compile(r"(?:rename|name|title).{0,20}(?:tab|window|session)|(?:标签|窗口|会话).{0,12}(?:命名|改名)|(?:命名|改名).{0,12}(?:标签|窗口|会话)", re.I)

# Ownership and the old label are checked again inside the same Rex invocation.
RENAME = '''local a = rex.args
local v, err = rex.call("session.view", {session_id=a.session})
if err then error(err, 0) end
local function contains(n)
  if type(n) ~= "table" then return false end
  if n.block_id == a.block then return true end
  for _, child in pairs(n) do
    if type(child) == "table" and contains(child) then return true end
  end
  return false
end
for _, w in ipairs(v.windows or {}) do
  if w.window_id == a.window and (w.label or "") == a.old and contains(w) then
    local _, rename_error = rex.call("session.set_window_label", {
      session_id=a.session, window_id=a.window, label=a.label})
    if rename_error then error(rename_error, 0) end
    return {renamed=true}
  end
end
return {renamed=false}'''


def first_requirement(message):
    if not isinstance(message, str) or message.lstrip().startswith("/"):
        return ""
    for fragment in FIRST_SENTENCE.split(message, maxsplit=8):
        sentence = " ".join("".join(char for char in fragment
            if char.isspace() or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}).split()).rstrip(".")
        if sentence and not GREETING.fullmatch(sentence):
            return sentence
    return ""


def direct_invocation(pid, executable):
    """Ignore another AGY started by a tool/subagent inheriting wrapper variables."""
    current = os.getppid()
    native = Path(executable).resolve()
    seen = set()
    while current > 1 and current not in seen and len(seen) < 64:
        if current == pid:
            return True
        seen.add(current)
        result = subprocess.run(["/bin/ps", "-p", str(current), "-o", "ppid=", "-o", "comm="],
                                capture_output=True, text=True, check=True, timeout=2)
        fields = result.stdout.strip().split(None, 1)
        if len(fields) != 2:
            return False
        parent, command = fields
        path = Path(command)
        parent = int(parent)
        if (path.is_absolute() and path.resolve() == native) or path.name in {native.name, "agy", "antigravity"}:
            # A configured terminal relay may exec AGY in its own child PTY.
            # Only an immediate native child can represent that relay's session.
            return native.name not in {"agy", "antigravity"} and path.name in {"agy", "antigravity"} and parent == pid
        current = parent
    return False


def rex_call(binary, *arguments):
    result = subprocess.run([binary, "--autostart=false", "--timeout", "2s", *arguments, "--json"],
                            env=rex_environment(os.environ), check=True, capture_output=True, text=True, timeout=3)
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("invalid Rex response")
    return value


def owner(binary, session, anchor):
    info = rex_call(binary, "block", "inspect", "-s", session, anchor)
    if info.get("session_id") != session or info.get("block", {}).get("block_id") != anchor:
        raise ValueError("pane ownership changed")
    window = info["block"].get("window_id", "")
    if not isinstance(window, str) or not re.fullmatch("window:" + UUID, window):
        raise ValueError("pane has no window")
    view = rex_call(binary, "session", "inspect", session)
    for item in view.get("windows", []):
        if item.get("window_id") == window:
            return window, item.get("label") or ""
    raise ValueError("window unavailable")


def target(options, payload):
    root = os.environ.get("REX_SIDEBAR_AGY_ROOT")
    if not root:
        return None
    if not options.state_dir or not options.scan_dir or not options.rex:
        return None
    if (not Path(options.state_dir).is_absolute() or not Path(options.scan_dir).is_absolute()
            or not os.path.isabs(options.rex)):
        return None
    # Installed hooks may coexist with hooks belonging to another installation.
    if (str(Path(options.state_dir).resolve()) != str(Path(os.environ.get("REX_WORKSPACE_STATE_DIR", "")).resolve())
            or str(Path(options.scan_dir).resolve()) != str(Path(os.environ.get("REX_WORKSPACE_SCAN_DIR", "")).resolve())
            or options.rex != os.environ.get("REX_WORKSPACE_REX")):
        return None
    root, source = validate_source(root)
    if (root.parent != Path(options.scan_dir).resolve() or source.get("provider") != "agy"
            or str(source["pid"]) != os.environ.get("REX_SIDEBAR_AGY_PID")
            or source["sessionId"] != os.environ.get("REX_SIDEBAR_AGY_TOKEN")
            or source["anchor"] != os.environ.get("REX_BLOCK")
            or not direct_invocation(source["pid"], source["nativeExecutable"])):
        return None
    ownership = own_rex(options.rex, os.environ)
    if ownership != (source["session"], source["anchor"]):
        return None
    conversation = payload.get("conversationId")
    artifact = payload.get("artifactDirectoryPath")
    if not isinstance(conversation, str) or not re.fullmatch(UUID, conversation) or not isinstance(artifact, str):
        return None
    artifact = Path(artifact)
    if not artifact.is_absolute() or artifact.name != conversation or artifact.parent.name != "brain":
        return None
    return source, conversation


def hook(options, payload):
    identity = target(options, payload)
    if identity is None:
        return
    source, conversation = identity
    directory = private_directory(Path(options.state_dir) / "agy-titles", create=True)
    state_dir = private_directory(directory / digest(source["sessionId"]), create=True)
    lock = open_private(state_dir / "hook.lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = state_dir / "root.json"
        if state_path.exists():
            state = read_json(state_path)
            if state.get("conversation") != digest(conversation):
                return
        else:
            window, label = owner(options.rex, source["session"], source["anchor"])
            generic = not label or label in (window, window.removeprefix("window:")) or GENERIC.fullmatch(label)
            state = {"conversation": digest(conversation), "window": window, "label": label,
                     "status": "waiting" if generic else "preserved-label"}
            atomic_json(state_dir, "root.json", state)
        if options.event == "start" or state["status"] != "waiting":
            return
        message = first_requirement(payload.get("lastUserInput"))
        if not message:
            return
        if EXPLICIT_TITLE.search(message) or CREDENTIAL.search(message):
            state["status"] = "preserved-input"
            atomic_json(state_dir, "root.json", state)
            return
        if owner(options.rex, source["session"], source["anchor"]) != (state["window"], state["label"]):
            state["status"] = "ownership-or-label-changed"
            atomic_json(state_dir, "root.json", state)
            return
        # Installation-local, per-window latch also survives a new AGY conversation.
        latch = directory / (digest(source["session"] + "\0" + state["window"]) + ".window")
        try:
            os.close(open_private(latch, os.O_WRONLY | os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            state["status"] = "already-named"
            atomic_json(state_dir, "root.json", state)
            return
        state["status"] = "attempted"
        atomic_json(state_dir, "root.json", state)
        label = message if len(message) <= 48 else message[:47].rstrip() + "…"
        outcome = rex_call(options.rex, "do", "-s", source["session"], "-b", source["anchor"], "-e", RENAME,
                           "--args", json.dumps({"session": source["session"], "window": state["window"],
                                                  "block": source["anchor"], "old": state["label"], "label": label}))
        state["status"] = "renamed" if outcome.get("renamed") else "ownership-or-label-changed"
        atomic_json(state_dir, "root.json", state)
    finally:
        os.close(lock)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", choices=("start", "prompt"))
    parser.add_argument("--state-dir", default=os.environ.get("REX_WORKSPACE_STATE_DIR"))
    parser.add_argument("--scan-dir", default=os.environ.get("REX_WORKSPACE_SCAN_DIR"))
    parser.add_argument("--rex", default=os.environ.get("REX_WORKSPACE_REX"))
    options = parser.parse_args(argv)
    try:
        if os.environ.get("REX_SIDEBAR_AGY_ROOT"):
            raw = sys.stdin.buffer.read(1024 * 1024 + 1)
            if len(raw) <= 1024 * 1024:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    hook(options, payload)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # A cosmetic hook never blocks native AGY or injects instructions into it.
        pass
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
