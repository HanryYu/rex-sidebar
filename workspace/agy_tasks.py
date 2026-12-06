#!/usr/bin/env python3
"""Track AGY background tasks, schedules, workflows, and subagents via lifecycle hooks."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
from urllib.parse import unquote, urlparse

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
UUID_RE = re.compile(UUID)
BLOCK_RE = re.compile(r"block:" + UUID + r"\Z")
TASK_ID_RE = re.compile(r"task id:\s*([0-9a-fA-F-]+/task-\d+)", re.I)
TASK_LOG_RE = re.compile(r"(?:Task logs are available at|Log):\s*(file://[^\s\"'<>]+)", re.I)
TASK_FINISHED_RE = re.compile(r'Task id\s+"([^"]+)"\s+(finished|exited|failed|cancelled|canceled|killed|stopped)', re.I)
SENDER_RE = re.compile(r"\bsender=([^\s]+)")
EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)", re.I)
SUBAGENT_ID_RE = re.compile(r"(?:conversation[_ ]?id|conversationId)[\s\"':=]+(" + UUID + r")", re.I)
TRACKED_TOOLS = frozenset(("run_command", "schedule", "manage_task", "invoke_subagent", "manage_subagents", "run_workflow"))
TASK_TOOLS = frozenset(("run_command", "schedule", "invoke_subagent", "run_workflow"))
TRANSCRIPT_TAIL_BYTES = 256 * 1024
MAX_STORED_TASKS = 48
FINISHED_RETENTION_SECONDS = 300


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _clean(value, limit=256):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch.isspace() or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _file_url_to_path(value):
    if not isinstance(value, str) or not value:
        return ""
    if value.startswith("file://"):
        parsed = urlparse(value)
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            return ""
        path = unquote(parsed.path)
        return path if os.path.isabs(path) else ""
    return value if os.path.isabs(value) else ""


def _private_dir(path):
    path = Path(path).absolute()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path.parent.resolve() / path.name


def _read_json(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(1024 * 1024)
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}


def _write_json(path, data):
    directory = path.parent
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "backslashreplace")
    fd, tmp = tempfile.mkstemp(prefix=".agy-tasks-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _db_parent(artifact_dir, conversation_id):
    if not artifact_dir or not conversation_id:
        return ""
    db_path = Path(artifact_dir).parent.parent / "conversation_summaries.db"
    if not db_path.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
        try:
            row = conn.execute(
                "SELECT parent_conversation_id, nesting_depth FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row and (row[0] or (row[1] or 0) > 0):
                return row[0] or "subagent"
            parent = conn.execute(
                "SELECT parent_id FROM conversation_parents WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if parent and parent[0]:
                return parent[0]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return ""
    return ""


def read_transcript_tail(path, max_bytes=TRANSCRIPT_TAIL_BYTES):
    if not isinstance(path, str) or not os.path.isabs(path):
        return []
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid():
            return []
        offset = max(0, info.st_size - max_bytes)
        if offset:
            stream.seek(offset)
        raw = stream.read(max_bytes)
    if offset:
        nl = raw.find(b"\n")
        if nl >= 0:
            raw = raw[nl + 1:]
    records = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                records.append(item)
        except ValueError:
            continue
    return records


def _step_record(records, step_idx):
    if type(step_idx) is not int:
        return None
    for item in reversed(records):
        if item.get("step_index") == step_idx:
            return item
    return None


def _short_command_label(command):
    text = _clean(command, 96)
    if not text:
        return "Command"
    return text if len(text) <= 44 else text[:43].rstrip() + "…"


def _schedule_label(args):
    cron = _clean(args.get("CronExpression") or "", 32)
    duration = args.get("DurationSeconds")
    prompt = _clean(args.get("Prompt") or "", 40)
    prefix = f"cron {cron}" if cron else (f"timer {duration}s" if isinstance(duration, (int, float)) else "schedule")
    if prompt:
        return _clean(f"{prefix} · {prompt}", 56)
    return prefix


def _subagent_label(args):
    role = _clean(args.get("Role") or "", 40)
    kind = _clean(args.get("TypeName") or "", 24)
    if role:
        return role
    if kind:
        return f"subagent {kind}"
    return "Subagent"


def _workflow_label(args):
    desc = _clean(args.get("Description") or "", 48)
    if desc:
        return desc
    script = args.get("ScriptPath")
    if isinstance(script, str) and script:
        return _clean(Path(script).name, 48) or "Workflow"
    return "Workflow"


def _task_id_from_key(tool_call_id, step_idx):
    raw = str(tool_call_id or "") or f"step-{step_idx}"
    return "agy-" + _digest(raw)[:16]


def _default_task_log(artifact_dir, step_idx):
    if not artifact_dir or type(step_idx) is not int:
        return ""
    candidate = Path(artifact_dir) / ".system_generated/tasks" / f"task-{step_idx}.log"
    if candidate.is_file():
        return str(candidate)
    return ""


def _default_step_output(artifact_dir, step_idx):
    if not artifact_dir or type(step_idx) is not int:
        return ""
    candidate = Path(artifact_dir) / ".system_generated/steps" / str(step_idx) / "output.txt"
    if candidate.is_file():
        return str(candidate)
    return ""


def reconcile_transcript(state, records=None, now=None):
    """Apply completion and cancellation messages from transcript.jsonl to tracked tasks."""
    now = time.time() if now is None else now
    tasks = state.get("tasks")
    if not isinstance(tasks, dict) or not tasks:
        return False
    if records is None:
        records = read_transcript_tail(state.get("transcriptPath", ""))
    if not records:
        return False

    by_task_id = {}
    by_subagent_id = {}
    by_step = {}
    for key, task in tasks.items():
        if not isinstance(task, dict):
            continue
        if task.get("taskId"):
            by_task_id[task["taskId"]] = key
        if task.get("subagentId"):
            by_subagent_id[task["subagentId"]] = key
        if type(task.get("stepIdx")) is int:
            by_step[task["stepIdx"]] = key

    changed = False
    for record in records:
        step_index = record.get("step_index")
        content = record.get("content") or ""
        if not isinstance(content, str) or not content:
            continue

        if type(step_index) is int and step_index in by_step:
            task = tasks[by_step[step_index]]
            if task.get("state") == "running":
                match_id = TASK_ID_RE.search(content)
                if match_id and not task.get("taskId"):
                    task["taskId"] = match_id.group(1)
                    by_task_id[task["taskId"]] = by_step[step_index]
                    changed = True
                match_log = TASK_LOG_RE.search(content)
                if match_log:
                    log_path = _file_url_to_path(match_log.group(1))
                    if log_path and task.get("logFile") != log_path:
                        task["logFile"] = log_path
                        changed = True
                if task.get("kind") == "subagent" and not task.get("subagentId"):
                    sub = SUBAGENT_ID_RE.search(content)
                    if sub and sub.group(1) != state.get("conversationId"):
                        task["subagentId"] = sub.group(1)
                        by_subagent_id[sub.group(1)] = by_step[step_index]
                        if state.get("artifactDir"):
                            sub_log = Path(state["artifactDir"]).parent / sub.group(1) / ".system_generated/logs/transcript.jsonl"
                            task["logFile"] = str(sub_log)
                        changed = True
                if record.get("status") == "DONE" and task.get("kind") == "command" and not task.get("background"):
                    if not TASK_ID_RE.search(content) and "running as a background task" not in content.lower():
                        exit_match = EXIT_CODE_RE.search(content)
                        code = int(exit_match.group(1)) if exit_match else 0
                        task["state"] = "done" if code == 0 else "failed"
                        task["exitCode"] = code
                        task["finishedAt"] = now
                        changed = True

        if record.get("type") != "SYSTEM_MESSAGE":
            continue

        fin = TASK_FINISHED_RE.search(content)
        if fin:
            tid, verb = fin.group(1), fin.group(2).lower()
            key = by_task_id.get(tid)
            if key and tasks[key].get("state") == "running":
                task = tasks[key]
                exit_match = EXIT_CODE_RE.search(content)
                code = int(exit_match.group(1)) if exit_match else None
                if verb in ("cancelled", "canceled", "killed", "stopped"):
                    task["state"] = "stopped"
                elif verb == "failed" or (code is not None and code != 0):
                    task["state"] = "failed"
                else:
                    task["state"] = "done"
                if code is not None:
                    task["exitCode"] = code
                log_match = TASK_LOG_RE.search(content)
                if log_match:
                    log_path = _file_url_to_path(log_match.group(1))
                    if log_path:
                        task["logFile"] = log_path
                task["finishedAt"] = now
                changed = True
            continue

        sender_match = SENDER_RE.search(content)
        if sender_match:
            sender = sender_match.group(1)
            key = by_task_id.get(sender) or by_subagent_id.get(sender)
            if key and tasks[key].get("state") == "running":
                task = tasks[key]
                lower = content.lower()
                if task.get("kind") == "schedule" and task.get("isDaemon"):
                    continue
                if task.get("kind") == "schedule" and task.get("cron") and "stopped" not in lower and "finished" not in lower and "cancelled" not in lower:
                    continue
                if any(word in lower for word in ("finished", "completed", "exited", "cancelled", "canceled", "killed", "stopped", "terminated", "failed")):
                    exit_match = EXIT_CODE_RE.search(content)
                    code = int(exit_match.group(1)) if exit_match else None
                    if any(word in lower for word in ("cancelled", "canceled", "killed", "stopped")):
                        task["state"] = "stopped"
                    elif "failed" in lower or (code is not None and code != 0):
                        task["state"] = "failed"
                    else:
                        task["state"] = "done"
                    if code is not None:
                        task["exitCode"] = code
                    task["finishedAt"] = now
                    changed = True

    return changed


def _prune_tasks(state, now):
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    stale = [
        key for key, item in tasks.items()
        if not isinstance(item, dict)
        or (item.get("state") != "running" and now - float(item.get("finishedAt") or item.get("startedAt") or 0) > FINISHED_RETENTION_SECONDS)
    ]
    for key in stale:
        tasks.pop(key, None)
    if len(tasks) > MAX_STORED_TASKS:
        ordered = sorted(tasks.items(), key=lambda pair: (pair[1].get("state") == "running", float(pair[1].get("startedAt") or 0)))
        for key, _ in ordered[: len(tasks) - MAX_STORED_TASKS]:
            tasks.pop(key, None)


def _find_task_key(tasks, *, tool_call_id=None, step_idx=None, task_id=None, subagent_id=None):
    if tool_call_id and tool_call_id in tasks:
        return tool_call_id
    for key, item in tasks.items():
        if not isinstance(item, dict):
            continue
        if task_id and item.get("taskId") == task_id:
            return key
        if subagent_id and item.get("subagentId") == subagent_id:
            return key
        if type(step_idx) is int and item.get("stepIdx") == step_idx:
            return key
    return None


def _is_subagent_event(state, conversation_id, artifact_dir):
    if not conversation_id or not state.get("conversationId") or conversation_id == state.get("conversationId"):
        return False
    tasks = state.get("tasks") or {}
    if _find_task_key(tasks, subagent_id=conversation_id):
        return True
    parent = _db_parent(artifact_dir, conversation_id)
    return bool(parent)


def apply_event(state, event, payload, now=None):
    now = time.time() if now is None else now
    conversation_id = payload.get("conversationId") or ""
    artifact_dir = payload.get("artifactDirectoryPath") or ""
    transcript_path = payload.get("transcriptPath") or ""
    cwd = payload.get("cwd") or ""

    if not isinstance(conversation_id, str) or not UUID_RE.fullmatch(conversation_id):
        return False
    if not isinstance(artifact_dir, str) or not os.path.isabs(artifact_dir):
        return False

    if _is_subagent_event(state, conversation_id, artifact_dir):
        tasks = state.setdefault("tasks", {})
        key = _find_task_key(tasks, subagent_id=conversation_id)
        if key is None:
            for candidate_key, item in reversed(list(tasks.items())):
                if item.get("kind") == "subagent" and item.get("state") == "running" and not item.get("subagentId"):
                    item["subagentId"] = conversation_id
                    key = candidate_key
                    break
        if key is not None:
            task = tasks[key]
            if transcript_path and os.path.isabs(transcript_path):
                task["logFile"] = transcript_path
            if event == "Stop":
                reason = str(payload.get("terminationReason") or "")
                if payload.get("fullyIdle") is not False and reason != "INJECTED_RESPONSE":
                    task["state"] = "failed" if reason == "ERROR" else ("stopped" if reason == "USER_CANCELED" else "done")
                    task["finishedAt"] = now
            state["updatedAt"] = now
            return True
        return False

    prev_conv = state.get("conversationId")
    if not prev_conv or (event == "SessionStart" and prev_conv != conversation_id) or (prev_conv != conversation_id and event != "Stop"):
        state.clear()
        state.update({
            "v": 1,
            "block": os.environ.get("REX_BLOCK", ""),
            "conversationId": conversation_id,
            "transcriptPath": transcript_path if isinstance(transcript_path, str) else "",
            "artifactDir": artifact_dir,
            "cwd": cwd if isinstance(cwd, str) else "",
            "fullyIdle": False,
            "updatedAt": now,
            "tasks": {},
        })
    else:
        if isinstance(transcript_path, str) and transcript_path:
            state["transcriptPath"] = transcript_path
        if isinstance(artifact_dir, str) and artifact_dir:
            state["artifactDir"] = artifact_dir
        if isinstance(cwd, str) and cwd:
            state["cwd"] = cwd
        state.setdefault("tasks", {})

    tasks = state["tasks"]
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = tool_call.get("name") or ""
    tool_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    tool_id = tool_call.get("id") or ""
    step_idx = payload.get("stepIdx") if type(payload.get("stepIdx")) is int else None

    if event == "PreToolUse" and tool_name in TASK_TOOLS:
        key = tool_id or (f"step-{step_idx}" if step_idx is not None else f"call-{int(now * 1000)}")
        if tool_name == "run_command":
            command = str(tool_args.get("CommandLine") or "")
            summary = _clean(tool_args.get("toolSummary") or "", 56)
            entry = {
                "id": _task_id_from_key(key, step_idx),
                "toolCallId": tool_id,
                "stepIdx": step_idx,
                "taskId": f"{conversation_id}/task-{step_idx}" if step_idx is not None else "",
                "kind": "command",
                "label": summary or _short_command_label(command),
                "command": _clean(command, 2048),
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": _default_task_log(artifact_dir, step_idx),
                "isDaemon": bool(tool_args.get("IsDaemon")),
                "background": bool(tool_args.get("IsDaemon")),
                "phase": "starting",
                "state": "running",
                "startedAt": now,
            }
        elif tool_name == "schedule":
            cron = _clean(tool_args.get("CronExpression") or "", 64)
            duration = tool_args.get("DurationSeconds")
            prompt = _clean(tool_args.get("Prompt") or "", 1024)
            entry = {
                "id": _task_id_from_key(key, step_idx),
                "toolCallId": tool_id,
                "stepIdx": step_idx,
                "taskId": f"{conversation_id}/task-{step_idx}" if step_idx is not None else "",
                "kind": "schedule",
                "label": _schedule_label(tool_args),
                "command": prompt or (cron or f"{duration}s"),
                "cron": cron,
                "durationSeconds": duration if isinstance(duration, (int, float)) else None,
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": _default_task_log(artifact_dir, step_idx),
                "isDaemon": bool(tool_args.get("IsDaemon")),
                "background": True,
                "phase": "running",
                "state": "running",
                "startedAt": now,
            }
        elif tool_name == "invoke_subagent":
            prompt = _clean(tool_args.get("Prompt") or "", 1024)
            entry = {
                "id": _task_id_from_key(key, step_idx),
                "toolCallId": tool_id,
                "stepIdx": step_idx,
                "taskId": "",
                "subagentId": "",
                "kind": "subagent",
                "label": _subagent_label(tool_args),
                "command": prompt,
                "model": _clean(tool_args.get("Model") or "", 48),
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": "",
                "isDaemon": False,
                "background": True,
                "phase": "running",
                "state": "running",
                "startedAt": now,
            }
        else:
            desc = _workflow_label(tool_args)
            cmd = _clean(tool_args.get("ScriptPath") or tool_args.get("Description") or "", 1024)
            entry = {
                "id": _task_id_from_key(key, step_idx),
                "toolCallId": tool_id,
                "stepIdx": step_idx,
                "taskId": f"{conversation_id}/task-{step_idx}" if step_idx is not None else "",
                "kind": "workflow",
                "label": desc,
                "command": cmd,
                "cwd": _clean(tool_args.get("Cwd") or cwd or "", 1024),
                "logFile": _default_task_log(artifact_dir, step_idx),
                "isDaemon": False,
                "background": False,
                "phase": "starting",
                "state": "running",
                "startedAt": now,
            }
        tasks[key] = entry
        state["fullyIdle"] = False
        state["updatedAt"] = now
        _prune_tasks(state, now)
        return True

    records = read_transcript_tail(state.get("transcriptPath", ""))

    if event == "PostToolUse" and tool_name in TRACKED_TOOLS:
        error = payload.get("error")
        step = _step_record(records, step_idx)
        content = (step or {}).get("content") or ""
        step_status = (step or {}).get("status") or ""

        if tool_name in TASK_TOOLS:
            key = _find_task_key(tasks, tool_call_id=tool_id, step_idx=step_idx)
            if key is not None:
                task = tasks[key]
                match_id = TASK_ID_RE.search(content)
                if match_id:
                    task["taskId"] = match_id.group(1)
                match_log = TASK_LOG_RE.search(content)
                if match_log:
                    log_path = _file_url_to_path(match_log.group(1))
                    if log_path:
                        task["logFile"] = log_path
                elif not task.get("logFile"):
                    task["logFile"] = _default_task_log(artifact_dir, step_idx) or _default_step_output(artifact_dir, step_idx)

                if error:
                    task["state"] = "failed"
                    task["finishedAt"] = now
                elif tool_name == "run_command":
                    is_bg = bool(
                        task.get("isDaemon")
                        or match_id
                        or "running as a background task" in content.lower()
                        or step_status == "RUNNING"
                        or bool(_default_task_log(artifact_dir, step_idx))
                    )
                    if is_bg:
                        task["background"] = True
                        task["phase"] = "running"
                        task["state"] = "running"
                    else:
                        exit_match = EXIT_CODE_RE.search(content)
                        code = int(exit_match.group(1)) if exit_match else 0
                        task["state"] = "done" if code == 0 else "failed"
                        task["exitCode"] = code
                        task["finishedAt"] = now
                elif tool_name == "schedule":
                    task["background"] = True
                    task["phase"] = "running"
                    task["state"] = "running"
                elif tool_name == "invoke_subagent":
                    sub = SUBAGENT_ID_RE.search(content)
                    if sub and sub.group(1) != conversation_id:
                        task["subagentId"] = sub.group(1)
                        sub_log = Path(artifact_dir).parent / sub.group(1) / ".system_generated/logs/transcript.jsonl"
                        task["logFile"] = str(sub_log)
                    task["background"] = True
                    task["phase"] = "running"
                    task["state"] = "running"
                elif tool_name == "run_workflow":
                    is_bg = bool(match_id or "background" in content.lower() or step_status == "RUNNING" or bool(_default_task_log(artifact_dir, step_idx)))
                    if is_bg:
                        task["background"] = True
                        task["phase"] = "running"
                        task["state"] = "running"
                    else:
                        task["state"] = "done"
                        task["finishedAt"] = now

        elif tool_name == "manage_task":
            action = str(tool_args.get("Action") or "").lower()
            target_id = str(tool_args.get("TaskId") or "")
            if action == "kill" and target_id:
                key = _find_task_key(tasks, task_id=target_id)
                if key:
                    tasks[key]["state"] = "stopped"
                    tasks[key]["finishedAt"] = now
            elif action == "list" and content and ("no running" in content.lower() or "no active" in content.lower()):
                for item in tasks.values():
                    if item.get("state") == "running" and item.get("kind") in ("command", "schedule", "workflow"):
                        item["state"] = "done"
                        item["finishedAt"] = now

        elif tool_name == "manage_subagents":
            action = str(tool_args.get("Action") or "").lower()
            if action == "kill_all":
                for item in tasks.values():
                    if item.get("kind") == "subagent" and item.get("state") == "running":
                        item["state"] = "stopped"
                        item["finishedAt"] = now
            elif action == "kill":
                ids = tool_args.get("ConversationIds") or []
                if isinstance(ids, list):
                    for cid in ids:
                        key = _find_task_key(tasks, subagent_id=str(cid))
                        if key:
                            tasks[key]["state"] = "stopped"
                            tasks[key]["finishedAt"] = now

    reconcile_transcript(state, records, now=now)

    if event == "Stop":
        fully_idle = payload.get("fullyIdle")
        state["fullyIdle"] = bool(fully_idle)
        if fully_idle is True:
            for item in tasks.values():
                if item.get("state") == "running" and not item.get("isDaemon"):
                    item["state"] = "done"
                    item["finishedAt"] = now

    state["updatedAt"] = now
    _prune_tasks(state, now)
    return True


def state_file_for(state_dir, block_id):
    directory = _private_dir(Path(state_dir) / "agy-tasks")
    key = _digest(block_id)
    return directory / f"{key}.json", directory / f"{key}.lock"


def handle_hook(state_dir, event, payload):
    block_id = os.environ.get("REX_BLOCK", "")
    if not BLOCK_RE.fullmatch(block_id):
        return
    if not state_dir or not os.path.isabs(state_dir):
        return
    state_path, lock_path = state_file_for(state_dir, block_id)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state = _read_json(state_path)
        if apply_event(state, event, payload):
            _write_json(state_path, state)
    finally:
        os.close(lock_fd)


def emit_output(event):
    if event == "PreToolUse":
        print('{"decision":"allow"}')
    else:
        print("{}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", choices=("SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "PostInvocation", "Stop"))
    parser.add_argument("--state-dir", default=os.environ.get("REX_WORKSPACE_STATE_DIR"))
    options = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if raw and len(raw) <= 1024 * 1024:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                handle_hook(options.state_dir, options.event, payload)
    except Exception:
        pass
    emit_output(options.event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
