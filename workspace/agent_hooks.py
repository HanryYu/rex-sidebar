#!/usr/bin/env python3
"""Unified lifecycle hook recorder and multi-format transcript parser for coding agents."""

import argparse
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time

try:
    import agy_tasks
except ImportError:
    import importlib.util
    _spec = importlib.util.spec_from_file_location("agy_tasks", Path(__file__).resolve().parent / "agy_tasks.py")
    agy_tasks = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(agy_tasks)

PROVIDERS = ("claude", "codex", "opencode", "pi", "omp")
SUBAGENT_LAUNCH_TOOLS = frozenset((
    "agent", "task", "spawn_agent", "subagent", "invoke_subagent", "delegate",
))
SUBAGENT_WAKE_TOOLS = frozenset(("followup_task", "send_input", "send_message", "sendmessage"))
SUBAGENT_WAIT_TOOLS = frozenset(("wait_agent", "wait"))
SUBAGENT_STOP_TOOLS = frozenset(("close_agent", "taskstop", "stop_agent", "manage_subagents"))
COMMAND_TOOLS = frozenset(("bash", "shell", "shell_command", "exec_command", "run_command", "terminal", "command"))
FS_MUTATING_TOOLS = frozenset((
    "edit", "edit_file", "write", "write_file", "multiedit", "multi_edit",
    "notebookedit", "apply_patch", "patch", "delete_file", "create_file", "remove_file",
))
PLAN_TOOLS = frozenset(("todowrite", "todo_write", "update_plan", "update_steps", "taskcreate", "taskupdate"))

MAX_STORED_EVENTS = 80
MAX_STORED_TASKS = 48
FINISHED_RETENTION_SECONDS = agy_tasks.FINISHED_RETENTION_SECONDS
TRANSCRIPT_LIMIT = 512 * 1024
AGENT_ID_RE = re.compile(r"(?:agent[_ ]?id|agentId|thread[_ ]?id|threadId|session[_ ]?id|sessionId)[\s\"':=]+([A-Za-z0-9._:-]{4,128})", re.I)
EXIT_CODE_RE = re.compile(r"(?:exit[_ ]?code|exited with code)\s*[:=]?\s*(-?\d+)", re.I)


def normalize_provider(provider):
    value = str(provider or "").strip().lower()
    if value in ("omp-cli", "oh-my-pi"):
        return "omp"
    if value in ("claudecode", "claude-code"):
        return "claude"
    if value in ("codexcli", "codex-cli"):
        return "codex"
    return value


def state_file_for(state_dir, provider, block_id):
    provider = normalize_provider(provider)
    directory = agy_tasks._private_dir(Path(state_dir) / "agent-tasks")
    key = agy_tasks._digest(block_id)
    return directory / f"{provider}-{key}.json", directory / f"{provider}-{key}.lock"


def _first_str(mapping, *keys):
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _local_hhmmss(now=None, iso_text=""):
    if iso_text:
        formatted = agy_tasks._format_local_time(iso_text)
        if formatted:
            return formatted
    ts = time.time() if now is None else now
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _normalize_step_status(value):
    raw = str(value or "pending").strip().lower()
    if raw in ("done", "completed", "complete", "finished"):
        return "done"
    if raw in ("in_progress", "in-progress", "running", "working", "active"):
        return "in_progress"
    if raw in ("failed", "error"):
        return "failed"
    if raw in ("skipped", "cancelled", "canceled"):
        return "skipped"
    return "pending"


def _extract_steps_from_tool(tool_name, tool_input, existing_steps=None):
    name = str(tool_name or "").strip().lower()
    args = agy_tasks._decode_args_dict(tool_input) if isinstance(tool_input, dict) else {}
    if name in ("todowrite", "todo_write"):
        todos = agy_tasks._decode_arg(args.get("todos"))
        if isinstance(todos, list):
            steps = []
            for item in todos:
                if not isinstance(item, dict):
                    continue
                title = agy_tasks._clean(str(item.get("content") or item.get("activeForm") or item.get("title") or ""), 120)
                if title:
                    steps.append({"title": title, "status": _normalize_step_status(item.get("status"))})
            return steps
    elif name == "update_plan":
        plan = agy_tasks._decode_arg(args.get("plan"))
        if isinstance(plan, list):
            steps = []
            for item in plan:
                if not isinstance(item, dict):
                    continue
                title = agy_tasks._clean(str(item.get("step") or item.get("title") or item.get("description") or ""), 120)
                if title:
                    steps.append({"title": title, "status": _normalize_step_status(item.get("status"))})
            return steps
    elif name == "update_steps":
        return agy_tasks._normalize_steps(args.get("steps"))
    elif name == "taskcreate":
        subject = agy_tasks._clean(str(args.get("subject") or args.get("title") or args.get("description") or ""), 120)
        if subject:
            steps = list(existing_steps or [])
            steps.append({"title": subject, "status": "pending"})
            return steps
    elif name == "taskupdate":
        steps = [dict(s) for s in (existing_steps or [])]
        status = _normalize_step_status(args.get("status")) if args.get("status") else None
        subject = agy_tasks._clean(str(args.get("subject") or ""), 120)
        task_id = args.get("taskId") or args.get("id")
        idx = None
        if isinstance(task_id, int) and 1 <= task_id <= len(steps):
            idx = task_id - 1
        elif isinstance(task_id, str) and task_id.isdigit() and 1 <= int(task_id) <= len(steps):
            idx = int(task_id) - 1
        elif subject:
            idx = next((i for i, item in enumerate(steps) if item.get("title") == subject), None)
        if idx is not None:
            if subject:
                steps[idx]["title"] = subject
            if status:
                steps[idx]["status"] = status
            return steps
    return None


def _summarize_generic_tool(tool_name, tool_input):
    name = str(tool_name or "").strip()
    lower = name.lower()
    args = agy_tasks._decode_args_dict(tool_input) if isinstance(tool_input, dict) else {}
    if lower in COMMAND_TOOLS:
        desc = _first_str(args, "description", "toolSummary", "summary")
        cmd = _first_str(args, "command", "cmd", "CommandLine")
        return agy_tasks._clean(desc or cmd, 96)
    if lower in ("read", "read_file", "edit", "edit_file", "write", "write_file", "multiedit"):
        path = _first_str(args, "file_path", "filePath", "path", "Path", "target_file")
        return agy_tasks._clean(agy_tasks._short_path(path), 96)
    if lower in ("grep", "glob", "search", "find", "ripgrep"):
        pattern = _first_str(args, "pattern", "query", "glob", "path")
        return agy_tasks._clean(pattern, 80)
    if lower == "apply_patch":
        patch = _first_str(args, "patch", "input")
        match = re.search(r"(?:Update|Add|Delete)\s+File:\s*([^\r\n]+)", patch)
        if match:
            return agy_tasks._clean(agy_tasks._short_path(match.group(1).strip()), 96)
        return "apply patch"
    if lower in ("webfetch", "web_fetch", "websearch", "web_search", "search_web"):
        return agy_tasks._clean(_first_str(args, "url", "query", "prompt"), 80)
    if lower in SUBAGENT_LAUNCH_TOOLS:
        return agy_tasks._clean(_first_str(args, "description", "role", "Role", "name", "subagent_type", "agent", "agent_type"), 80)
    if lower in PLAN_TOOLS:
        return ""
    for key in ("description", "toolSummary", "file_path", "filePath", "path", "Path", "command", "cmd", "query", "pattern", "message", "prompt"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return agy_tasks._clean(val, 80)
    return ""


def _append_event(task, kind, text, ts=""):
    if kind in ("reply", "report", "message"):
        text = agy_tasks._clean_multiline(text, 8000)
    else:
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
        if len(text) > 240:
            text = text[:237].rstrip() + "..."
    if not text:
        return
    events = task.setdefault("events", [])
    events.append({"time": ts or _local_hhmmss(), "kind": kind, "text": text})
    if len(events) > MAX_STORED_EVENTS:
        del events[:-MAX_STORED_EVENTS]


def _derive_claude_subagent_transcript(parent_transcript, agent_id):
    if not parent_transcript or not agent_id or not os.path.isabs(parent_transcript):
        return ""
    parent = Path(parent_transcript)
    if parent.suffix == ".jsonl":
        candidate = parent.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        return str(candidate)
    return ""


def _parse_iso_ts(iso_text):
    if not isinstance(iso_text, str) or not iso_text.strip():
        return 0.0
    try:
        return datetime.fromisoformat(iso_text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _read_codex_session_meta(path):
    """Read line 1 of a Codex rollout JSONL file to extract thread/parent/subagent metadata."""
    empty = {"is_subagent": False, "parent_session_id": "", "thread_id": "", "nickname": "", "role": ""}
    if not path or not os.path.isabs(path):
        return empty
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            first_line = stream.readline(65536).strip()
        if not first_line:
            return empty
        item = json.loads(first_line)
    except (OSError, ValueError):
        return empty
    if not isinstance(item, dict) or item.get("type") != "session_meta":
        return empty
    payload = item.get("payload")
    if not isinstance(payload, dict):
        return empty
    source = payload.get("source")
    spawn = source.get("subagent", {}).get("thread_spawn", {}) if isinstance(source, dict) and isinstance(source.get("subagent"), dict) else {}
    if not isinstance(spawn, dict):
        spawn = {}
    is_sub = bool(
        payload.get("thread_source") == "subagent"
        or (isinstance(source, dict) and "subagent" in source)
        or payload.get("parent_thread_id")
        or spawn.get("parent_thread_id")
    )
    parent_id = str(
        payload.get("parent_thread_id")
        or spawn.get("parent_thread_id")
        or (payload.get("session_id") if is_sub else "")
        or ""
    ).strip()
    thread_id = str(payload.get("id") or "").strip()
    if parent_id == thread_id:
        parent_id = ""
    return {
        "is_subagent": is_sub,
        "parent_session_id": parent_id,
        "thread_id": thread_id,
        "nickname": str(payload.get("agent_nickname") or spawn.get("agent_nickname") or "").strip(),
        "role": str(payload.get("agent_role") or spawn.get("agent_role") or "").strip(),
    }


def _find_codex_rollout(thread_id, codex_home=None, parent_transcript=""):
    if not thread_id or len(thread_id) < 8:
        return ""
    if parent_transcript and os.path.isabs(parent_transcript):
        parent_dir = Path(parent_transcript).parent
        if parent_dir.is_dir():
            try:
                for entry in parent_dir.iterdir():
                    if entry.name.endswith(f"{thread_id}.jsonl") and entry.is_file():
                        return str(entry)
            except OSError:
                pass
    base = Path(codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "sessions"
    if not base.is_dir():
        return ""
    today = datetime.now()
    for delta in range(7):
        day = today - timedelta(days=delta)
        day_dir = base / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        if not day_dir.is_dir():
            continue
        try:
            for entry in day_dir.iterdir():
                if entry.name.endswith(f"{thread_id}.jsonl") and entry.is_file():
                    return str(entry)
        except OSError:
            continue
    return ""


def _resolve_subagent_log(provider, payload, state, subagent_id):
    direct = _first_str(payload, "agent_transcript_path", "agentTranscriptPath", "rollout_path", "rolloutPath", "session_file", "sessionFile")
    if direct and os.path.isabs(direct):
        return agy_tasks.compact_transcript_path(direct)
    if provider == "claude":
        derived = _derive_claude_subagent_transcript(
            _first_str(payload, "transcript_path", "transcriptPath") or state.get("transcriptPath") or "",
            subagent_id,
        )
        if derived:
            return derived
    elif provider == "codex":
        tx = _first_str(payload, "transcript_path", "transcriptPath")
        if tx and os.path.isabs(tx) and tx != state.get("transcriptPath"):
            return tx
        parent_tx = tx or state.get("transcriptPath") or ""
        found = _find_codex_rollout(subagent_id, parent_transcript=parent_tx)
        if found:
            return found
    elif provider in ("pi", "omp"):
        tx = _first_str(payload, "transcript_path", "transcriptPath", "session_file", "sessionFile")
        if tx and os.path.isabs(tx) and tx != state.get("transcriptPath"):
            return tx
    return ""


def _find_task_key(tasks, *, tool_call_id=None, subagent_id=None, label=None):
    if tool_call_id and tool_call_id in tasks:
        return tool_call_id
    for key, item in tasks.items():
        if not isinstance(item, dict):
            continue
        if subagent_id and item.get("subagentId") == subagent_id:
            return key
        if tool_call_id and item.get("toolCallId") == tool_call_id:
            return key
    if label:
        for key, item in reversed(list(tasks.items())):
            if isinstance(item, dict) and item.get("kind") == "subagent" and item.get("label") == label:
                return key
    return None


def _is_tool_error(payload):
    if payload.get("is_error") is True or payload.get("isError") is True or payload.get("error"):
        return True
    response = payload.get("tool_response") or payload.get("toolResponse") or payload.get("result")
    if isinstance(response, dict):
        if response.get("is_error") is True or response.get("isError") is True or response.get("error"):
            return True
        code = response.get("exit_code") if response.get("exit_code") is not None else response.get("exitCode")
        if isinstance(code, int) and code != 0:
            return True
    return False


def _extract_response_text(payload):
    for key in ("last_assistant_message", "lastAssistantMessage", "message", "summary", "text", "output"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    response = payload.get("tool_response") or payload.get("toolResponse") or payload.get("result")
    if isinstance(response, str) and response.strip():
        return response.strip()
    if isinstance(response, dict):
        for key in ("message", "text", "content", "output", "stdout", "result"):
            val = response.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list):
                parts = [
                    p.get("text", "") for p in val
                    if isinstance(p, dict) and isinstance(p.get("text"), str)
                ]
                joined = "\n".join(p for p in parts if p).strip()
                if joined:
                    return joined
    return ""


STALE_COMMAND_SECONDS = 300


def _prune_tasks(state, now):
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    stale = [
        key for key, item in tasks.items()
        if not isinstance(item, dict)
        or (item.get("state") != "running" and now - float(item.get("finishedAt") or item.get("startedAt") or 0) > FINISHED_RETENTION_SECONDS)
        or (
            item.get("state") == "running"
            and item.get("kind") == "command"
            and not item.get("background")
            and not item.get("isDaemon")
            and now - float(item.get("startedAt") or 0) > STALE_COMMAND_SECONDS
        )
    ]
    for key in stale:
        tasks.pop(key, None)
    if len(tasks) > MAX_STORED_TASKS:
        ordered = sorted(tasks.items(), key=lambda pair: (pair[1].get("state") == "running", float(pair[1].get("startedAt") or 0)))
        for key, _ in ordered[: len(tasks) - MAX_STORED_TASKS]:
            tasks.pop(key, None)


def _normalize_event_name(event, payload):
    raw = event or _first_str(payload, "hook_event_name", "hookEventName", "event", "type")
    low = raw.strip().lower()
    mapping = {
        "sessionstart": "SessionStart",
        "session_start": "SessionStart",
        "session.created": "SessionStart",
        "session_switch": "SessionStart",
        "session_branch": "SessionStart",
        "sessionend": "SessionEnd",
        "session_end": "SessionEnd",
        "session.deleted": "SessionEnd",
        "subagentstart": "SubagentStart",
        "subagent_start": "SubagentStart",
        "subagentstop": "SubagentStop",
        "subagent_stop": "SubagentStop",
        "pretooluse": "PreToolUse",
        "tool_call": "PreToolUse",
        "tool_execution_start": "PreToolUse",
        "tool.execute.before": "PreToolUse",
        "posttooluse": "PostToolUse",
        "tool_result": "PostToolUse",
        "tool_execution_end": "PostToolUse",
        "tool.execute.after": "PostToolUse",
        "posttoolusefailure": "PostToolUseFailure",
        "stop": "Stop",
        "agent_end": "Stop",
        "agent_settled": "Stop",
        "session.idle": "Stop",
        "userpromptsubmit": "UserPromptSubmit",
        "before_agent_start": "UserPromptSubmit",
        "agent_start": "UserPromptSubmit",
        "message": "Message",
        "message_end": "Message",
        "todoupdate": "TodoUpdate",
        "todo.updated": "TodoUpdate",
    }
    return mapping.get(low, raw)


def _ensure_subagent(state, provider, subagent_id, payload, now):
    tasks = state.setdefault("tasks", {})
    key = _find_task_key(tasks, subagent_id=subagent_id)
    if key is None:
        # Pair with an unbound subagent task recently created via PreToolUse (Agent/Task/spawn_agent).
        agent_type = _first_str(payload, "agent_type", "agentType", "subagent_type", "subagentType").lower()
        for candidate_key, item in tasks.items():
            if not isinstance(item, dict) or item.get("kind") != "subagent" or item.get("state") != "running" or item.get("subagentId"):
                continue
            if agent_type and item.get("typeName") and item["typeName"].lower() != agent_type:
                continue
            item["subagentId"] = subagent_id
            key = candidate_key
            break
    if key is None:
        key = f"sub-{subagent_id}"
        label = agy_tasks._clean(
            _first_str(payload, "label", "title", "agent_name", "agentName", "nickname", "role", "description", "agent_type", "agentType")
            or f"Subagent {subagent_id[:8]}",
            56,
        )
        tasks[key] = {
            "id": f"{provider}-" + agy_tasks._digest(key)[:16],
            "sessionId": state.get("sessionId") or "",
            "toolCallId": _first_str(payload, "tool_use_id", "toolUseId", "tool_call_id", "call_id"),
            "subagentId": subagent_id,
            "kind": "subagent",
            "label": label,
            "typeName": agy_tasks._clean(_first_str(payload, "agent_type", "agentType", "subagent_type"), 32),
            "command": agy_tasks._clean_multiline(_first_str(payload, "prompt", "task", "brief"), agy_tasks.DETAIL_PROMPT_LIMIT),
            "model": agy_tasks._clean(_first_str(payload, "model"), 64),
            "cwd": _first_str(payload, "cwd", "workdir") or state.get("cwd") or "",
            "logFile": "",
            "isDaemon": False,
            "background": True,
            "phase": "running",
            "state": "running",
            "startedAt": now,
            "lastActiveAt": now,
            "turnCount": 0,
            "toolCount": 0,
            "steps": [],
            "events": [],
            "currentActivity": "",
        }
    task = tasks[key]
    log_path = _resolve_subagent_log(provider, payload, state, subagent_id)
    if log_path:
        task["logFile"] = log_path
    explicit_label = agy_tasks._clean(_first_str(payload, "label", "title", "agent_name", "agentName", "nickname"), 56)
    if explicit_label and (not task.get("label") or task["label"].startswith("Subagent ")):
        task["label"] = explicit_label
    agent_type = agy_tasks._clean(_first_str(payload, "agent_type", "agentType", "subagent_type"), 32)
    if agent_type and not task.get("typeName"):
        task["typeName"] = agent_type
    model = agy_tasks._clean(_first_str(payload, "model"), 64)
    if model:
        task["model"] = model
    prompt = agy_tasks._clean_multiline(_first_str(payload, "prompt", "task", "brief"), agy_tasks.DETAIL_PROMPT_LIMIT)
    if prompt and not task.get("command"):
        task["command"] = prompt
    return key, task


def apply_event(state, provider, event, payload, now=None):
    now = time.time() if now is None else now
    provider = normalize_provider(provider)
    if provider not in PROVIDERS or not isinstance(payload, dict):
        return False

    ev = _normalize_event_name(event, payload)
    if not ev:
        return False

    session_id = _first_str(payload, "session_id", "sessionId", "thread_id", "threadId", "conversationId")
    parent_session_id = _first_str(payload, "parent_session_id", "parentSessionId", "parent_thread_id", "parentThreadId", "parentID", "parent_id")
    agent_id = _first_str(payload, "agent_id", "agentId", "subagent_id", "subagentId")
    is_sub_flag = payload.get("is_subagent") is True or payload.get("isSubagent") is True or payload.get("agentKind") == "sub"
    cwd = _first_str(payload, "cwd", "workdir", "workspace")
    transcript_path = _first_str(payload, "transcript_path", "transcriptPath", "session_file", "sessionFile")
    ts = _local_hhmmss(now, _first_str(payload, "timestamp", "created_at"))

    root_session = state.get("sessionId") or ""
    tasks = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}

    # Identify whether this event belongs to a subagent rather than the root session.
    sub_id = ""
    if ev in ("SubagentStart", "SubagentStop"):
        sub_id = agent_id or (session_id if (parent_session_id or (root_session and session_id != root_session)) else "")
    elif agent_id:
        sub_id = agent_id
    elif is_sub_flag or (parent_session_id and session_id and session_id != parent_session_id):
        sub_id = session_id
    elif session_id and root_session and session_id != root_session and _find_task_key(tasks, subagent_id=session_id):
        sub_id = session_id

    # For Codex, inspect rollout session_meta when an event arrives with a different session_id
    # so we can distinguish a subagent of this root session, a subagent of another session, or a new root conversation.
    if not sub_id and provider == "codex" and session_id and root_session and session_id != root_session:
        meta = _read_codex_session_meta(transcript_path) if transcript_path else {}
        if meta.get("is_subagent"):
            meta_parent = meta.get("parent_session_id") or ""
            if meta_parent and meta_parent != root_session:
                return False
            sub_id = session_id
            if meta_parent and not parent_session_id:
                parent_session_id = meta_parent

    # Drop subagent events that explicitly belong to a different root conversation.
    if sub_id and parent_session_id and root_session and parent_session_id != root_session:
        return False

    source_reason = _first_str(payload, "source", "reason").lower()
    is_new_root_session = (
        not sub_id
        and (
            not state.get("v")
            or (ev == "SessionStart" and (
                (session_id and root_session and session_id != root_session)
                or source_reason in ("clear", "new")
            ))
            or (ev not in ("Stop", "SessionEnd") and session_id and root_session and session_id != root_session)
        )
    )

    if is_new_root_session:
        state.clear()
        state.update({
            "v": 1,
            "provider": provider,
            "block": os.environ.get("REX_BLOCK", ""),
            "sessionId": session_id,
            "transcriptPath": transcript_path if os.path.isabs(transcript_path) else "",
            "cwd": cwd if os.path.isabs(cwd) else "",
            "updatedAt": now,
            "tasks": {},
        })
        tasks = state["tasks"]
        root_session = session_id

    if not state.get("v"):
        state.update({
            "v": 1,
            "provider": provider,
            "block": os.environ.get("REX_BLOCK", ""),
            "sessionId": parent_session_id or root_session,
            "transcriptPath": "",
            "cwd": cwd if os.path.isabs(cwd) else "",
            "updatedAt": now,
            "tasks": {},
        })
        tasks = state["tasks"]
    else:
        state.setdefault("tasks", {})
        tasks = state["tasks"]
        if not sub_id:
            if session_id and not state.get("sessionId"):
                state["sessionId"] = session_id
            if transcript_path and os.path.isabs(transcript_path):
                state["transcriptPath"] = transcript_path
            if cwd and os.path.isabs(cwd):
                state["cwd"] = cwd

    # --- Subagent-scoped events ---
    if sub_id:
        if ev == "SubagentStart":
            _, task = _ensure_subagent(state, provider, sub_id, payload, now)
            task["state"] = "running"
            task.pop("finishedAt", None)
            task["lastActiveAt"] = now
            state["updatedAt"] = now
            _prune_tasks(state, now)
            return True

        if ev in ("SubagentStop", "Stop", "SessionEnd"):
            key = _find_task_key(tasks, subagent_id=sub_id)
            if key is None:
                if ev == "SubagentStop":
                    key, task = _ensure_subagent(state, provider, sub_id, payload, now)
                else:
                    return False
            else:
                task = tasks[key]
                log_path = _resolve_subagent_log(provider, payload, state, sub_id)
                if log_path:
                    task["logFile"] = log_path
            reason = _first_str(payload, "reason", "terminationReason", "status").lower()
            if _is_tool_error(payload) or reason in ("error", "failed"):
                task["state"] = "failed"
            elif reason in ("cancelled", "canceled", "stopped", "interrupted", "aborted", "user_canceled"):
                task["state"] = "stopped"
            else:
                task["state"] = "done"
            task["finishedAt"] = now
            final_msg = _extract_response_text(payload)
            if final_msg:
                _append_event(task, "reply", f"▸ {final_msg}", ts)
                task["currentActivity"] = agy_tasks._clean(final_msg, 120)
            state["updatedAt"] = now
            _prune_tasks(state, now)
            return True

        _, task = _ensure_subagent(state, provider, sub_id, payload, now)
        if task.get("state") != "running":
            task["state"] = "running"
            task.pop("finishedAt", None)
        task["lastActiveAt"] = now

        if ev == "PreToolUse":
            tool_name = _first_str(payload, "tool_name", "toolName", "tool")
            tool_input = payload.get("tool_input") or payload.get("toolInput") or payload.get("args") or payload.get("input") or {}
            if not isinstance(tool_input, dict):
                tool_input = {}
            sub_tool_id = _first_str(payload, "tool_use_id", "toolUseId", "tool_call_id", "toolCallId", "call_id", "callId")
            sub_cwd = _first_str(tool_input, "workdir", "cwd") or cwd or task.get("cwd") or state.get("cwd") or ""
            if tool_name.lower() in COMMAND_TOOLS:
                sub_cmd = _first_str(tool_input, "command", "cmd", "CommandLine")
                if sub_cmd:
                    task["_lastCmd"] = {"toolCallId": sub_tool_id, "command": sub_cmd, "cwd": sub_cwd}
                agy_tasks.record_pr_activity(
                    state,
                    event="PreToolUse",
                    tool_name=tool_name,
                    tool_args=tool_input,
                    cwd=sub_cwd,
                    now=now,
                )
            task["toolCount"] = int(task.get("toolCount") or 0) + 1
            if tool_name.lower() in PLAN_TOOLS:
                updated_steps = _extract_steps_from_tool(tool_name, tool_input, task.get("steps"))
                if updated_steps is not None:
                    task["steps"] = updated_steps
                    done = sum(1 for s in updated_steps if s["status"] == "done")
                    active = next((s["title"] for s in updated_steps if s["status"] == "in_progress"), "")
                    _append_event(task, "step", f"☑ Steps {done}/{len(updated_steps)}" + (f" · {active}" if active else ""), ts)
                    if active:
                        task["currentActivity"] = f"● {active}"
            elif tool_name:
                summary = _summarize_generic_tool(tool_name, tool_input)
                line = f"→ {tool_name}" + (f"  {summary}" if summary else "")
                _append_event(task, "tool", line, ts)
                task["currentActivity"] = agy_tasks._clean(line, 120)
        elif ev in ("PostToolUse", "PostToolUseFailure"):
            failed = ev == "PostToolUseFailure" or _is_tool_error(payload)
            events = task.get("events") or []
            if events and events[-1].get("kind") == "tool" and not events[-1]["text"].endswith(("✓", "✗")):
                events[-1]["text"] += "  ✗" if failed else "  ✓"
                if failed:
                    events[-1]["kind"] = "error"
            elif failed:
                tool_name = _first_str(payload, "tool_name", "toolName", "tool") or "tool"
                _append_event(task, "error", f"✗ {tool_name} failed", ts)
            sub_tool_name = _first_str(payload, "tool_name", "toolName", "tool")
            sub_tool_input = payload.get("tool_input") or payload.get("toolInput") or payload.get("args") or payload.get("input") or {}
            sub_args = dict(sub_tool_input) if isinstance(sub_tool_input, dict) else {}
            sub_tool_id = _first_str(payload, "tool_use_id", "toolUseId", "tool_call_id", "toolCallId", "call_id", "callId")
            sub_cwd = _first_str(sub_args, "workdir", "cwd") or cwd or task.get("cwd") or state.get("cwd") or ""
            last_cmd = task.get("_lastCmd") if isinstance(task.get("_lastCmd"), dict) else None
            if (sub_tool_name.lower() in COMMAND_TOOLS or not sub_tool_name) and not any(
                sub_args.get(k) for k in ("command", "cmd", "CommandLine")
            ):
                if last_cmd and (not sub_tool_id or not last_cmd.get("toolCallId") or last_cmd.get("toolCallId") == sub_tool_id):
                    if not sub_tool_name:
                        sub_tool_name = "bash"
                    if last_cmd.get("command"):
                        sub_args["command"] = last_cmd["command"]
                    if last_cmd.get("cwd") and not sub_cwd:
                        sub_cwd = last_cmd["cwd"]
            if sub_tool_name.lower() in FS_MUTATING_TOOLS or sub_tool_name.lower() in COMMAND_TOOLS:
                state["fsWakeAt"] = now
            if sub_tool_name.lower() in COMMAND_TOOLS:
                resp_text = _extract_response_text(payload)
                cmd_failed = failed
                if not cmd_failed and resp_text:
                    m_exit = EXIT_CODE_RE.search(resp_text)
                    if m_exit and int(m_exit.group(1)) != 0:
                        cmd_failed = True
                agy_tasks.record_pr_activity(
                    state,
                    event="PostToolUse",
                    tool_name=sub_tool_name,
                    tool_args=sub_args,
                    cwd=sub_cwd,
                    output_text=resp_text,
                    now=now,
                    failed=cmd_failed,
                )
        elif ev == "TodoUpdate":
            raw_todos = payload.get("todos") or payload.get("steps")
            if isinstance(raw_todos, list):
                steps = []
                for item in raw_todos:
                    if not isinstance(item, dict):
                        continue
                    title = agy_tasks._clean(str(item.get("content") or item.get("title") or item.get("step") or ""), 120)
                    if title:
                        steps.append({"title": title, "status": _normalize_step_status(item.get("status"))})
                if steps:
                    task["steps"] = steps
                    done = sum(1 for s in steps if s["status"] == "done")
                    active = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
                    _append_event(task, "step", f"☑ Steps {done}/{len(steps)}" + (f" · {active}" if active else ""), ts)
                    if active:
                        task["currentActivity"] = f"● {active}"
        elif ev == "Message":
            task["turnCount"] = int(task.get("turnCount") or 0) + 1
            msg = _extract_response_text(payload)
            if msg:
                _append_event(task, "reply", f"▸ {msg}", ts)
                task["currentActivity"] = agy_tasks._clean(msg, 120)
        state["updatedAt"] = now
        _prune_tasks(state, now)
        return True

    # --- Root-session events ---
    tool_name = _first_str(payload, "tool_name", "toolName", "tool")
    tool_lower = tool_name.lower()
    tool_input = payload.get("tool_input") or payload.get("toolInput") or payload.get("args") or payload.get("input") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    tool_id = _first_str(payload, "tool_use_id", "toolUseId", "tool_call_id", "toolCallId", "call_id", "callId")

    if ev == "PreToolUse":
        pr_changed = False
        if tool_lower in COMMAND_TOOLS:
            pr_changed = agy_tasks.record_pr_activity(
                state,
                event="PreToolUse",
                tool_name=tool_name,
                tool_args=tool_input,
                cwd=cwd or state.get("cwd") or "",
                now=now,
            )
        if tool_lower in SUBAGENT_LAUNCH_TOOLS:
            key = tool_id or f"subcall-{int(now * 1000)}"
            label = agy_tasks._clean(
                _first_str(tool_input, "description", "role", "Role", "name", "agent", "subagent_type", "agent_type")
                or "Subagent",
                56,
            )
            prompt = agy_tasks._clean_multiline(_first_str(tool_input, "prompt", "Prompt", "task", "message", "brief"), agy_tasks.DETAIL_PROMPT_LIMIT)
            tasks[key] = {
                "id": f"{provider}-" + agy_tasks._digest(key)[:16],
                "sessionId": root_session,
                "toolCallId": tool_id,
                "subagentId": "",
                "kind": "subagent",
                "label": label,
                "typeName": agy_tasks._clean(_first_str(tool_input, "subagent_type", "agent_type", "agent", "TypeName"), 32),
                "command": prompt,
                "model": agy_tasks._clean(_first_str(tool_input, "model", "Model"), 64),
                "cwd": cwd or state.get("cwd") or "",
                "logFile": "",
                "isDaemon": False,
                "background": bool(tool_input.get("run_in_background") or tool_lower in ("spawn_agent", "invoke_subagent")),
                "phase": "running",
                "state": "running",
                "startedAt": now,
                "lastActiveAt": now,
                "turnCount": 0,
                "toolCount": 0,
                "steps": [],
                "events": [],
                "currentActivity": "",
            }
            state["updatedAt"] = now
            _prune_tasks(state, now)
            return True

        if tool_lower in SUBAGENT_WAKE_TOOLS:
            target = _first_str(tool_input, "target", "agent_id", "agentId", "id", "Recipient", "to", "name")
            key = _find_task_key(tasks, subagent_id=target, label=target)
            if key:
                tasks[key]["state"] = "running"
                tasks[key].pop("finishedAt", None)
                tasks[key]["lastActiveAt"] = now
                msg = _first_str(tool_input, "message", "Message", "prompt", "input")
                if msg:
                    _append_event(tasks[key], "message", f"← Parent: {agy_tasks._clean_multiline(msg, 8000)}", ts)
                state["updatedAt"] = now
                return True

        if tool_lower in SUBAGENT_STOP_TOOLS:
            target = _first_str(tool_input, "target", "agent_id", "agentId", "id", "task_id", "name")
            key = _find_task_key(tasks, subagent_id=target, label=target)
            if key:
                tasks[key]["state"] = "stopped"
                tasks[key]["finishedAt"] = now
                state["updatedAt"] = now
                return True

        if tool_lower in COMMAND_TOOLS:
            cmd = _first_str(tool_input, "command", "cmd", "CommandLine")
            if cmd:
                key = tool_id or f"cmd-{int(now * 1000)}"
                desc = _first_str(tool_input, "description", "toolSummary")
                is_bg = bool(tool_input.get("run_in_background") or tool_input.get("background"))
                if not is_bg:
                    # Retire older synchronous commands whose PostToolUse was missed.
                    for old_key, old_item in tasks.items():
                        if (
                            old_key != key
                            and isinstance(old_item, dict)
                            and old_item.get("kind") == "command"
                            and old_item.get("state") == "running"
                            and not old_item.get("background")
                            and not old_item.get("isDaemon")
                            and now - float(old_item.get("startedAt") or 0) > 5.0
                        ):
                            old_item["state"] = "done"
                            old_item["finishedAt"] = now
                tasks[key] = {
                    "id": f"{provider}-" + agy_tasks._digest(key)[:16],
                    "sessionId": root_session,
                    "toolCallId": tool_id,
                    "kind": "command",
                    "label": agy_tasks._clean(desc, 56) or agy_tasks._short_command_label(cmd),
                    "command": agy_tasks._clean(cmd, 2048),
                    "cwd": _first_str(tool_input, "workdir", "cwd") or cwd or state.get("cwd") or "",
                    "logFile": "",
                    "isDaemon": False,
                    "background": is_bg,
                    "phase": "running" if is_bg else "starting",
                    "state": "running",
                    "startedAt": now,
                }
                state["updatedAt"] = now
                _prune_tasks(state, now)
                return True
        if pr_changed:
            state["updatedAt"] = now
            return True
        return False

    if ev in ("PostToolUse", "PostToolUseFailure"):
        failed = ev == "PostToolUseFailure" or _is_tool_error(payload)
        key = _find_task_key(tasks, tool_call_id=tool_id)
        pr_changed = False
        post_args = dict(tool_input)
        post_tool = tool_name
        post_cwd = _first_str(post_args, "workdir", "cwd") or cwd or state.get("cwd") or ""
        if key is not None and tasks[key].get("kind") == "command":
            if not post_tool:
                post_tool = "bash"
            if not any(post_args.get(k) for k in ("command", "cmd", "CommandLine")) and tasks[key].get("command"):
                post_args["command"] = tasks[key]["command"]
            if not post_cwd and tasks[key].get("cwd"):
                post_cwd = tasks[key]["cwd"]
        if post_tool.lower() in COMMAND_TOOLS:
            resp_text = _extract_response_text(payload)
            cmd_failed = failed
            if not cmd_failed and resp_text:
                m_exit = EXIT_CODE_RE.search(resp_text)
                if m_exit and int(m_exit.group(1)) != 0:
                    cmd_failed = True
            pr_changed = agy_tasks.record_pr_activity(
                state,
                event="PostToolUse",
                tool_name=post_tool,
                tool_args=post_args,
                cwd=post_cwd,
                output_text=resp_text,
                now=now,
                failed=cmd_failed,
            )
        if key is None:
            if post_tool.lower() in SUBAGENT_WAIT_TOOLS:
                wait_changed = False
                resp_obj = payload.get("tool_response") or payload.get("toolResponse") or payload.get("result")
                if isinstance(resp_obj, str):
                    resp_obj = agy_tasks._decode_arg(resp_obj)
                status_map = resp_obj.get("status") if isinstance(resp_obj, dict) and isinstance(resp_obj.get("status"), dict) else {}
                target_ids = []
                for field_name in ("ids", "targets", "agent_ids"):
                    raw_ids = post_args.get(field_name)
                    if isinstance(raw_ids, list):
                        target_ids.extend(str(x) for x in raw_ids if isinstance(x, str) and x.strip())
                for sid in status_map:
                    if isinstance(sid, str) and sid not in target_ids:
                        target_ids.append(sid)
                for sid in target_ids:
                    tkey = _find_task_key(tasks, subagent_id=sid, label=sid)
                    if tkey is None:
                        continue
                    sub_task = tasks[tkey]
                    if not sub_task.get("logFile"):
                        log_path = _resolve_subagent_log(provider, payload, state, sub_task.get("subagentId") or sid)
                        if log_path:
                            sub_task["logFile"] = log_path
                            wait_changed = True
                    st_val = status_map.get(sid)
                    if isinstance(st_val, dict):
                        if "completed" in st_val:
                            sub_task["state"] = "done"
                            sub_task["finishedAt"] = now
                            comp = st_val.get("completed")
                            if isinstance(comp, str) and comp.strip():
                                events_list = sub_task.get("events") or []
                                expected = f"▸ {agy_tasks._clean_multiline(comp, 8000)}"
                                if not events_list or events_list[-1].get("text") != expected:
                                    _append_event(sub_task, "reply", f"▸ {comp}", ts)
                                sub_task["currentActivity"] = agy_tasks._clean(comp, 120)
                            wait_changed = True
                        elif "errored" in st_val or "failed" in st_val:
                            sub_task["state"] = "failed"
                            sub_task["finishedAt"] = now
                            err_msg = st_val.get("errored") or st_val.get("failed")
                            if isinstance(err_msg, str) and err_msg.strip():
                                _append_event(sub_task, "error", f"✗ {agy_tasks._clean(err_msg, 240)}", ts)
                            wait_changed = True
                if wait_changed or pr_changed:
                    state["updatedAt"] = now
                    _prune_tasks(state, now)
                    return True
            fs_mutated = post_tool.lower() in FS_MUTATING_TOOLS or post_tool.lower() in COMMAND_TOOLS
            if fs_mutated:
                state["fsWakeAt"] = now
            if pr_changed or fs_mutated:
                state["updatedAt"] = now
                return True
            return False
        task = tasks[key]
        if task.get("kind") == "subagent":
            resp_text = _extract_response_text(payload)
            if not task.get("subagentId") and resp_text:
                m = AGENT_ID_RE.search(resp_text)
                if m and m.group(1) != root_session:
                    task["subagentId"] = m.group(1)
                    log_path = _resolve_subagent_log(provider, payload, state, m.group(1))
                    if log_path:
                        task["logFile"] = log_path
            if failed:
                task["state"] = "failed"
                task["finishedAt"] = now
                if resp_text:
                    _append_event(task, "error", f"✗ {agy_tasks._clean(resp_text, 240)}", ts)
            elif not task.get("background"):
                task["state"] = "done"
                task["finishedAt"] = now
                if resp_text:
                    _append_event(task, "reply", f"▸ {resp_text}", ts)
                    task["currentActivity"] = agy_tasks._clean(resp_text, 120)
            state["updatedAt"] = now
            _prune_tasks(state, now)
            return True

        if task.get("kind") == "command":
            if failed:
                task["state"] = "failed"
                task["finishedAt"] = now
            elif not task.get("background"):
                resp_text = _extract_response_text(payload)
                m_exit = EXIT_CODE_RE.search(resp_text) if resp_text else None
                code = int(m_exit.group(1)) if m_exit else 0
                task["exitCode"] = code
                task["state"] = "done" if code == 0 else "failed"
                task["finishedAt"] = now
            state["updatedAt"] = now
            _prune_tasks(state, now)
            return True
        return False

    if ev == "SessionEnd":
        for item in tasks.values():
            if isinstance(item, dict) and item.get("state") == "running" and not item.get("isDaemon"):
                item["state"] = "done"
                item["finishedAt"] = now
        state["updatedAt"] = now
        _prune_tasks(state, now)
        return True

    if ev == "Stop":
        fully_idle = payload.get("fully_idle") is True or payload.get("fullyIdle") is True
        changed = False
        for item in tasks.values():
            if not isinstance(item, dict) or item.get("state") != "running":
                continue
            if (item.get("kind") == "command" and not item.get("background")) or (fully_idle and not item.get("isDaemon")):
                item["state"] = "done"
                item["finishedAt"] = now
                changed = True
        state["fsWakeAt"] = now
        state["updatedAt"] = now
        if changed:
            _prune_tasks(state, now)
        return True

    state["updatedAt"] = now
    return True


def _parse_claude_transcript(raw_text, *, fallback_prompt="", fallback_model="", detail=False):
    prompt_limit = agy_tasks.DETAIL_PROMPT_LIMIT if detail else 2400
    message_limit = 12_000 if detail else 240
    reply_limit = 16_000 if detail else 1000
    thinking_limit = 4_000 if detail else 180

    steps = []
    model = agy_tasks._clean(fallback_model, 64)
    prompt = agy_tasks._clean_multiline(fallback_prompt, prompt_limit)
    seen_turns = set()
    tool_count = 0
    latest_context = 0
    total_output = 0
    seen_usage_ids = set()
    last_time = ""
    events = []
    tool_events_by_id = {}
    last_tool_activity = ""
    last_message_activity = ""
    seen_prompt = False

    for raw_line in raw_text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            item = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue

        rtype = item.get("type") or ""
        if rtype in ("attachment", "api-request", "api-request-blob", "system", "progress"):
            continue
        ts = agy_tasks._format_local_time(item.get("timestamp") or "")
        if ts:
            last_time = ts

        message = item.get("message") if isinstance(item.get("message"), dict) else {}
        content = message.get("content")

        if rtype == "user":
            if item.get("isMeta") is True:
                continue
            user_text = ""
            if isinstance(content, str) and content.strip():
                user_text = content.strip()
            elif isinstance(content, list):
                text_parts = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type") or ""
                    if btype == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        is_err = block.get("is_error") is True
                        ev = tool_events_by_id.get(tid)
                        if ev and not ev["text"].endswith(("✓", "✗")):
                            ev["text"] += "  ✗" if is_err else "  ✓"
                            if is_err:
                                ev["kind"] = "error"
                    elif btype == "text":
                        part = block.get("text")
                        if isinstance(part, str) and part.strip() and not part.strip().startswith("<system-reminder>"):
                            text_parts.append(part.strip())
                user_text = "\n\n".join(text_parts).strip()
            if user_text and not user_text.startswith("<system-reminder>"):
                if not seen_prompt:
                    seen_prompt = True
                    prompt = agy_tasks._clean_multiline(user_text, prompt_limit) or prompt
                else:
                    msg_body = agy_tasks._clean_multiline(user_text, message_limit) if detail else agy_tasks._clean(user_text, 240)
                    if msg_body:
                        events.append({"time": ts, "kind": "message", "text": f"← {msg_body}"})
            continue

        if rtype == "assistant":
            msg_id = str(message.get("id") or item.get("uuid") or "")
            if msg_id:
                seen_turns.add(msg_id)
            if isinstance(message.get("model"), str) and message["model"].strip():
                model = agy_tasks._clean(message["model"], 64)
            usage = message.get("usage")
            if isinstance(usage, dict) and (not msg_id or msg_id not in seen_usage_ids):
                if msg_id:
                    seen_usage_ids.add(msg_id)
                inp = (usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
                out = usage.get("output_tokens") or 0
                if inp > 0:
                    latest_context = int(inp)
                if out > 0:
                    total_output += int(out)

            blocks = content if isinstance(content, list) else []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type") or ""
                if btype == "thinking":
                    thought = (
                        agy_tasks._clean_multiline(block.get("thinking") or "", thinking_limit)
                        if detail
                        else agy_tasks._clean(block.get("thinking") or "", 180)
                    )
                    if thought:
                        events.append({"time": ts, "kind": "thinking", "text": f"💭 {thought}"})
                elif btype == "text":
                    text = agy_tasks._clean_multiline(block.get("text") or "", reply_limit)
                    if text:
                        events.append({"time": ts, "kind": "reply", "text": f"▸ {text}"})
                        last_message_activity = agy_tasks._clean(text, 120)
                elif btype == "tool_use":
                    tname = str(block.get("name") or "")
                    tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                    tid = str(block.get("id") or "")
                    if not tname:
                        continue
                    tool_count += 1
                    if tname.lower() in PLAN_TOOLS:
                        updated = _extract_steps_from_tool(tname, tinput, steps)
                        if updated is not None:
                            steps = updated
                            done = sum(1 for s in steps if s["status"] == "done")
                            active = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
                            events.append({"time": ts, "kind": "step", "text": f"☑ Steps {done}/{len(steps)}" + (f" · {active}" if active else "")})
                        continue
                    if tname.lower() in ("subagenthandback", "sendmessage", "send_message"):
                        msg = agy_tasks._clean_multiline(str(tinput.get("message") or tinput.get("Message") or ""), reply_limit)
                        if msg:
                            target = agy_tasks._clean(str(tinput.get("to") or tinput.get("Recipient") or ""), 32) or "Parent"
                            events.append({"time": ts, "kind": "report", "target": target, "text": f"▸ {msg}"})
                            last_message_activity = agy_tasks._clean(msg, 120)
                            continue
                    summary = _summarize_generic_tool(tname, tinput)
                    line = f"→ {tname}" + (f"  {summary}" if summary else "")
                    ev = {"time": ts, "kind": "tool", "text": line}
                    events.append(ev)
                    if tid:
                        tool_events_by_id[tid] = ev
                    last_tool_activity = line

    return _finalize_parsed(
        model=model, prompt=prompt, steps=steps, turn_count=len(seen_turns), tool_count=tool_count,
        latest_context=latest_context, total_output=total_output, last_time=last_time,
        events=events, last_tool_activity=last_tool_activity, last_message_activity=last_message_activity,
        detail=detail,
    )


_CODEX_SKIP_USER_PREFIXES = (
    "<turn_aborted>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<app-context>",
)


def _parse_codex_transcript(raw_text, *, fallback_prompt="", fallback_model="", detail=False):
    prompt_limit = agy_tasks.DETAIL_PROMPT_LIMIT if detail else 2400
    message_limit = 12_000 if detail else 240
    reply_limit = 16_000 if detail else 1000
    thinking_limit = 4_000 if detail else 180

    steps = []
    model = agy_tasks._clean(fallback_model, 64)
    prompt = agy_tasks._clean_multiline(fallback_prompt, prompt_limit)
    turn_count = 0
    tool_count = 0
    latest_context = 0
    total_output = 0
    last_time = ""
    events = []
    tool_events_by_id = {}
    last_tool_activity = ""
    last_message_activity = ""
    seen_prompt = False
    seen_msg_ids = set()
    last_reply_body = ""
    lifecycle_state = ""
    completed_at = 0.0
    parent_session_id = ""

    for raw_line in raw_text.splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            item = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue

        rtype = item.get("type") or ""
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        raw_ts = item.get("timestamp") or ""
        ts = agy_tasks._format_local_time(raw_ts)
        if ts:
            last_time = ts

        if rtype == "session_meta":
            source = payload.get("source")
            spawn = source.get("subagent", {}).get("thread_spawn", {}) if isinstance(source, dict) and isinstance(source.get("subagent"), dict) else {}
            if not isinstance(spawn, dict):
                spawn = {}
            is_sub = bool(
                payload.get("thread_source") == "subagent"
                or (isinstance(source, dict) and "subagent" in source)
                or payload.get("parent_thread_id")
                or spawn.get("parent_thread_id")
            )
            pid_val = str(
                payload.get("parent_thread_id")
                or spawn.get("parent_thread_id")
                or (payload.get("session_id") if is_sub else "")
                or ""
            ).strip()
            if pid_val and pid_val != str(payload.get("id") or "").strip():
                parent_session_id = pid_val
            continue

        if rtype == "turn_context":
            if isinstance(payload.get("model"), str) and payload["model"].strip():
                model = agy_tasks._clean(payload["model"], 64)
            continue

        if rtype == "token_usage_record":
            if isinstance(payload.get("model"), str) and payload["model"].strip():
                model = agy_tasks._clean(payload["model"], 64)
            usage = payload.get("thread_token_usage") or payload.get("usage")
            if isinstance(usage, dict):
                inp = (usage.get("input_tokens") or 0)
                out = (usage.get("output_tokens") or 0)
                if inp > 0:
                    latest_context = int(inp)
                if out > 0:
                    total_output = int(out)
            continue

        if rtype == "event_msg":
            etype = payload.get("type") or ""
            if etype == "task_started":
                turn_count += 1
                lifecycle_state = "running"
                completed_at = 0.0
            elif etype == "user_message":
                lifecycle_state = "running"
                completed_at = 0.0
            elif etype == "task_complete":
                lifecycle_state = "done"
                completed_at = _parse_iso_ts(raw_ts) or completed_at
            elif etype in ("turn_aborted", "thread_closed", "shutdown_complete"):
                lifecycle_state = "stopped"
                completed_at = _parse_iso_ts(raw_ts) or completed_at
            elif etype == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                total = info.get("total_token_usage") or info.get("last_token_usage")
                if isinstance(total, dict):
                    if (total.get("input_tokens") or 0) > 0:
                        latest_context = int(total["input_tokens"])
                    if (total.get("output_tokens") or 0) > 0:
                        total_output = int(total["output_tokens"])
            elif etype == "agent_message":
                raw_msg = payload.get("message")
                if isinstance(raw_msg, str) and raw_msg.strip():
                    text = agy_tasks._clean_multiline(raw_msg, reply_limit)
                    if text and text != last_reply_body:
                        events.append({"time": ts, "kind": "reply", "text": f"▸ {text}"})
                        last_message_activity = agy_tasks._clean(text, 120)
                        last_reply_body = text
            elif etype == "item_completed":
                it = payload.get("item") if isinstance(payload.get("item"), dict) else {}
                if it.get("type") == "AgentMessage":
                    mid = str(it.get("id") or "")
                    if mid and mid in seen_msg_ids:
                        continue
                    if mid:
                        seen_msg_ids.add(mid)
                    parts = [
                        c.get("text", "") for c in (it.get("content") or [])
                        if isinstance(c, dict) and isinstance(c.get("text"), str)
                    ]
                    text = agy_tasks._clean_multiline("\n".join(parts), reply_limit)
                    if text and text != last_reply_body:
                        events.append({"time": ts, "kind": "reply", "text": f"▸ {text}"})
                        last_message_activity = agy_tasks._clean(text, 120)
                        last_reply_body = text
            continue

        if rtype == "response_item":
            ptype = payload.get("type") or ""
            if ptype == "reasoning":
                lifecycle_state = "running"
                completed_at = 0.0
                summary_items = payload.get("summary") or []
                texts = [
                    s.get("text", "") if isinstance(s, dict) else str(s)
                    for s in summary_items
                ]
                joined_thought = "\n".join(t.strip() for t in texts if t and t.strip())
                thought = (
                    agy_tasks._clean_multiline(joined_thought, thinking_limit)
                    if detail
                    else agy_tasks._clean(joined_thought, 180)
                )
                if thought:
                    events.append({"time": ts, "kind": "thinking", "text": f"💭 {thought}"})
            elif ptype in ("function_call", "custom_tool_call"):
                lifecycle_state = "running"
                completed_at = 0.0
                tname = str(payload.get("name") or "")
                raw_args = payload.get("arguments") if ptype == "function_call" else payload.get("input")
                parsed_args = agy_tasks._decode_arg(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {"input": str(raw_args or "")}
                cid = str(payload.get("call_id") or "")
                if not tname:
                    continue
                tool_count += 1
                if tname.lower() in PLAN_TOOLS:
                    updated = _extract_steps_from_tool(tname, parsed_args, steps)
                    if updated is not None:
                        steps = updated
                        done = sum(1 for s in steps if s["status"] == "done")
                        active = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
                        events.append({"time": ts, "kind": "step", "text": f"☑ Steps {done}/{len(steps)}" + (f" · {active}" if active else "")})
                    continue
                summary = _summarize_generic_tool(tname, parsed_args)
                line = f"→ {tname}" + (f"  {summary}" if summary else "")
                ev = {"time": ts, "kind": "tool", "text": line}
                events.append(ev)
                if cid:
                    tool_events_by_id[cid] = ev
                last_tool_activity = line
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = str(payload.get("call_id") or "")
                output = str(payload.get("output") or "")
                ev = tool_events_by_id.get(cid)
                if ev and not ev["text"].endswith(("✓", "✗")):
                    m_exit = EXIT_CODE_RE.search(output)
                    failed = (m_exit and int(m_exit.group(1)) != 0) or '"isError":true' in output
                    if failed:
                        code_txt = f" exit {m_exit.group(1)}" if m_exit else ""
                        ev["text"] += f"  ✗{code_txt}"
                        ev["kind"] = "error"
                    else:
                        ev["text"] += "  ✓"
            elif ptype == "message":
                role = payload.get("role") or ""
                parts = [
                    c.get("text", "") for c in (payload.get("content") or [])
                    if isinstance(c, dict) and isinstance(c.get("text"), str)
                ]
                joined = "\n".join(parts).strip()
                if not joined:
                    continue
                if role == "user":
                    if joined.startswith(_CODEX_SKIP_USER_PREFIXES):
                        continue
                    if not seen_prompt:
                        seen_prompt = True
                        prompt = agy_tasks._clean_multiline(joined, prompt_limit) or prompt
                    else:
                        msg_body = agy_tasks._clean_multiline(joined, message_limit) if detail else agy_tasks._clean(joined, 240)
                        if msg_body:
                            events.append({"time": ts, "kind": "message", "text": f"← {msg_body}"})
                elif role == "assistant":
                    mid = str(payload.get("id") or "")
                    if mid and mid in seen_msg_ids:
                        continue
                    if mid:
                        seen_msg_ids.add(mid)
                    text = agy_tasks._clean_multiline(joined, reply_limit)
                    if text and text != last_reply_body:
                        events.append({"time": ts, "kind": "reply", "text": f"▸ {text}"})
                        last_message_activity = agy_tasks._clean(text, 120)
                        last_reply_body = text

    return _finalize_parsed(
        model=model, prompt=prompt, steps=steps, turn_count=turn_count, tool_count=tool_count,
        latest_context=latest_context, total_output=total_output, last_time=last_time,
        events=events, last_tool_activity=last_tool_activity, last_message_activity=last_message_activity,
        lifecycle_state=lifecycle_state, completed_at=completed_at, parent_session_id=parent_session_id,
        detail=detail,
    )


def _finalize_parsed(*, model, prompt, steps, turn_count, tool_count, latest_context, total_output,
                     last_time, events, last_tool_activity, last_message_activity, active_tasks=None,
                     lifecycle_state="", completed_at=0.0, parent_session_id="", detail=False):
    max_events = agy_tasks.MAX_DETAIL_TIMELINE_EVENTS if detail else agy_tasks.MAX_TIMELINE_EVENTS
    if len(events) > max_events:
        events = events[-max_events:]
    if detail and len(events) > 1:
        budget = 0
        kept = []
        for ev in reversed(events):
            size = len(ev.get("text") or "") + 32
            if kept and budget + size > agy_tasks.DETAIL_EVENTS_CHAR_BUDGET:
                break
            kept.append(ev)
            budget += size
        kept.reverse()
        events = kept
    steps_done = sum(1 for s in steps if s["status"] == "done")
    steps_total = len(steps)
    in_progress_step = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
    active_list = list(active_tasks or [])

    if active_list:
        current_activity = f"⏳ {active_list[-1]['label']}"
    elif in_progress_step:
        current_activity = f"● {in_progress_step}"
    elif last_tool_activity:
        current_activity = last_tool_activity
    elif last_message_activity:
        current_activity = last_message_activity
    else:
        current_activity = ""

    token_parts = []
    if latest_context:
        token_parts.append(f"{agy_tasks._format_token_count(latest_context)} ctx")
    if total_output:
        token_parts.append(f"{agy_tasks._format_token_count(total_output)} out")
    tokens_text = " · ".join(token_parts)

    plain_lines = []
    for ev in events:
        prefix = f"{ev['time']}  " if ev.get("time") else ""
        plain_lines.append(prefix + ev["text"])
    plain_text = "\n".join(plain_lines)
    if detail and events and len(plain_text) > agy_tasks.DETAIL_FALLBACK_TEXT_LIMIT:
        plain_text = plain_text[-agy_tasks.DETAIL_FALLBACK_TEXT_LIMIT:]

    return {
        "model": model,
        "prompt": prompt,
        "steps": steps,
        "stepsDone": steps_done,
        "stepsTotal": steps_total,
        "turnCount": turn_count,
        "toolCount": tool_count,
        "tokens": tokens_text,
        "activeTasks": active_list,
        "currentActivity": agy_tasks._clean(current_activity, 140),
        "lastUpdated": last_time,
        "events": events,
        "text": plain_text,
        "lifecycleState": lifecycle_state,
        "completedAt": completed_at,
        "parentSessionId": parent_session_id,
    }


def parse_transcript(raw_text, *, provider="", fallback_prompt="", fallback_model="", hook_task=None, detail=False):
    """Parse Claude Code, Codex, AGY, or generic JSONL transcripts and merge with live hook events."""
    provider = normalize_provider(provider)
    parsed = None
    if raw_text and raw_text.strip():
        if provider == "claude":
            parsed = _parse_claude_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)
        elif provider == "codex":
            parsed = _parse_codex_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)
        elif provider == "agy":
            parsed = agy_tasks.parse_subagent_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)
        else:
            # Auto-detect Claude/Codex-like session files for Pi/OMP/OpenCode.
            sample = raw_text[:4096]
            if '"response_item"' in sample or '"session_meta"' in sample:
                parsed = _parse_codex_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)
            elif '"message"' in sample and ('"tool_use"' in sample or '"assistant"' in sample):
                parsed = _parse_claude_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)
            else:
                parsed = agy_tasks.parse_subagent_transcript(raw_text, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail)

    hook_task = hook_task if isinstance(hook_task, dict) else {}
    hook_events = [dict(e) for e in (hook_task.get("events") or []) if isinstance(e, dict) and e.get("text")]
    hook_steps = [dict(s) for s in (hook_task.get("steps") or []) if isinstance(s, dict) and s.get("title")]

    if parsed and (parsed["events"] or parsed["steps"] or parsed["turnCount"] or parsed["toolCount"]):
        if not parsed["steps"] and hook_steps:
            parsed["steps"] = hook_steps
            parsed["stepsDone"] = sum(1 for s in hook_steps if s["status"] == "done")
            parsed["stepsTotal"] = len(hook_steps)
        if not parsed["currentActivity"] and hook_task.get("currentActivity"):
            parsed["currentActivity"] = agy_tasks._clean(str(hook_task["currentActivity"]), 140)
        return parsed

    last_time = hook_events[-1].get("time", "") if hook_events else ""
    prompt_limit = agy_tasks.DETAIL_PROMPT_LIMIT if detail else 2400
    return _finalize_parsed(
        model=agy_tasks._clean(str(hook_task.get("model") or fallback_model or ""), 64),
        prompt=agy_tasks._clean_multiline(str(hook_task.get("command") or fallback_prompt or ""), prompt_limit),
        steps=hook_steps,
        turn_count=int(hook_task.get("turnCount") or 0),
        tool_count=int(hook_task.get("toolCount") or 0),
        latest_context=0,
        total_output=0,
        last_time=last_time,
        events=hook_events,
        last_tool_activity=str(hook_task.get("currentActivity") or ""),
        last_message_activity="",
        detail=detail,
    )


def handle_hook(state_dir, provider, event, payload):
    block_id = os.environ.get("REX_BLOCK", "")
    if not agy_tasks.BLOCK_RE.fullmatch(block_id):
        return
    if not state_dir or not os.path.isabs(state_dir):
        return
    provider = normalize_provider(provider)
    if provider not in PROVIDERS:
        return
    state_path, lock_path = state_file_for(state_dir, provider, block_id)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        state = agy_tasks._read_json(state_path)
        if apply_event(state, provider, event, payload):
            agy_tasks._write_json(state_path, state)
    finally:
        os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=PROVIDERS)
    parser.add_argument("--event", default="")
    parser.add_argument("--state-dir", default=os.environ.get("REX_WORKSPACE_STATE_DIR"))
    options = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(1024 * 1024 + 1)
        if raw and len(raw) <= 1024 * 1024:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                handle_hook(options.state_dir, options.provider, options.event, payload)
    except Exception:
        pass
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
