#!/usr/bin/env python3
"""Track AGY background tasks, schedules, workflows, and subagents via lifecycle hooks."""

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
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
TASK_LOG_RE = re.compile(r"(?:Task logs are available at|Log|logAbsoluteUri\"?)\s*[:=]\s*\"?(file://[^\s\"'<>]+)", re.I)
TASK_FINISHED_RE = re.compile(r'Task id\s+"([^"]+)"\s+(finished|exited|failed|cancelled|canceled|killed|stopped)', re.I)
TASK_STILL_RUNNING_RE = re.compile(r"Background command is still running after\s+([^:]+):\s*(.+)", re.I)
TASK_DURATION_RE = re.compile(r"\bDuration:\s*([^\r\n]+)", re.I)
SENDER_RE = re.compile(r"\bsender=([^\s]+)")
EXIT_CODE_RE = re.compile(r"Command exited with code\s+(-?\d+)", re.I)
SUBAGENT_ID_RE = re.compile(r"(?:conversation[_ ]?id|conversationId)[\s\"':=]+(" + UUID + r")", re.I)
SYS_MSG_TAG_RE = re.compile(r"<SYSTEM_MESSAGE>\s*((?:(?!</?SYSTEM_MESSAGE>).)*?)\s*</SYSTEM_MESSAGE>", re.S)
AGENT_MSG_RE = re.compile(
    r"\[Message\]\s+(?:timestamp=([^\s]+)\s+)?sender=([^\s]+)(?:\s+priority=[^\s]+)?\s+content=(.*)",
    re.S,
)
SUBAGENT_TERMINATED_RE = re.compile(
    r"\bsubagent\b.*\b(exited|terminated|stopped|killed|cancelled|canceled|crashed|failed)\b",
    re.I,
)
MANAGE_TASK_STATUS_RE = re.compile(r"Task:\s*([0-9a-fA-F-]+/task-\d+)\s*\nStatus:\s*(\w+)", re.I)

TRACKED_TOOLS = frozenset((
    "run_command", "schedule", "manage_task", "invoke_subagent",
    "manage_subagents", "run_workflow", "send_message", "swarm",
))
TASK_TOOLS = frozenset(("run_command", "schedule", "invoke_subagent", "run_workflow"))
TRANSCRIPT_TAIL_BYTES = 512 * 1024
SUBAGENT_TRANSCRIPT_BYTES = 512 * 1024
DETAIL_TRANSCRIPT_BYTES = 2 * 1024 * 1024
MAX_STORED_TASKS = 48
FINISHED_RETENTION_SECONDS = 300
MAX_TIMELINE_EVENTS = 160
MAX_DETAIL_TIMELINE_EVENTS = 400
DETAIL_PROMPT_LIMIT = 16_000
DETAIL_EVENTS_CHAR_BUDGET = 96_000
DETAIL_FALLBACK_TEXT_LIMIT = 32_000
MAX_TRACKED_PRS = 64
MAX_TRACKED_REPOS = 32

PR_URL_RE = re.compile(r"https://([A-Za-z0-9.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)\b")
GH_PR_CMD_RE = re.compile(r"\bgh\s+pr\b")
GIT_PUSH_CMD_RE = re.compile(r"\bgit\s+(?:[^\n;|&]*\s)?push\b")
PR_WAKE_CMD_RE = re.compile(r"\b(?:gh\s+pr\b|git\s+(?:[^\n;|&]*\s)?push\b)")
_ACTIONABLE_GH_PR_SUBCOMMANDS = frozenset((
    "create", "view", "checks", "comment", "diff", "edit", "merge",
    "ready", "reopen", "review", "close", "checkout", "update-branch",
    "lock", "unlock",
))
_OUTPUT_URL_GH_PR_SUBCOMMANDS = frozenset((
    "create", "edit", "merge", "ready", "reopen", "close",
    "comment", "review", "update-branch",
))
_GH_PR_SUBCOMMANDS = _ACTIONABLE_GH_PR_SUBCOMMANDS
_GH_FLAG_TAKES_VALUE = frozenset((
    "-b", "--body", "-F", "--body-file", "-t", "--title", "-B", "--base", "-H", "--head",
    "-a", "--assignee", "-l", "--label", "-m", "--milestone", "-p", "--project",
    "-r", "--reviewer", "--jq", "--json", "--template", "--author-email", "--match-head-commit",
    "--subject", "--state", "--reason",
))
_PR_COMMAND_TOOLS = frozenset((
    "run_command", "bash", "shell", "shell_command", "exec_command", "terminal", "command",
))
_FS_MUTATING_TOOLS = frozenset((
    "edit_file", "write_file", "delete_file", "create_file", "apply_patch", "multi_edit",
))
_CMD_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n])")
_GIT_OR_GH_RE = re.compile(r"\b(?:git|gh)\b")
_REPO_SPEC_RE = re.compile(r"^(?:([A-Za-z0-9.-]+)/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _clean(value, limit=256):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch.isspace() or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _clean_multiline(value, limit=1200):
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        ch for ch in value.replace("\r\n", "\n").replace("\r", "\n")
        if ch in "\n\t" or (ch.isspace() and ch != "\v" and ch != "\f") or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"}
    ).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _decode_arg(value):
    """Unwrap JSON-encoded tool argument values produced by AGY transcripts."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return ""
    if stripped[0] in ('"', "[", "{") or stripped in ("true", "false", "null"):
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    return value


def _decode_args_dict(raw_args):
    if not isinstance(raw_args, dict):
        return {}
    return {key: _decode_arg(val) for key, val in raw_args.items()}


def _split_shell_tokens(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return [tok.strip("'\"") for tok in segment.split() if tok.strip("'\"")]


def extract_pr_urls(text):
    """Extract canonical https://<host>/<owner>/<repo>/pull/<num> URLs from text."""
    if not isinstance(text, str) or not text:
        return []
    found = []
    seen = set()

    def _add(url):
        if url and url not in seen:
            seen.add(url)
            found.append(url)

    for match in PR_URL_RE.finditer(text):
        host, owner, repo, num = match.group(1), match.group(2), match.group(3), match.group(4)
        _add(f"https://{host}/{owner}/{repo}/pull/{num}")

    if "gh" in text and "pr" in text:
        for segment in _CMD_SEGMENT_SPLIT_RE.split(text):
            if "gh" not in segment or "pr" not in segment:
                continue
            tokens = _split_shell_tokens(segment)
            i = 0
            while i < len(tokens):
                tok = os.path.basename(tokens[i])
                if tok == "gh" and i + 2 < len(tokens) and tokens[i + 1] == "pr" and tokens[i + 2] in _GH_PR_SUBCOMMANDS:
                    repo_spec = ""
                    pr_num = ""
                    j = i + 3
                    while j < len(tokens):
                        cur = tokens[j]
                        if cur in ("-R", "--repo"):
                            if j + 1 < len(tokens):
                                repo_spec = tokens[j + 1]
                                j += 2
                                continue
                        elif cur.startswith("--repo="):
                            repo_spec = cur.split("=", 1)[1]
                            j += 1
                            continue
                        elif cur.startswith("-R") and len(cur) > 2:
                            repo_spec = cur[2:]
                            j += 1
                            continue
                        elif cur in _GH_FLAG_TAKES_VALUE:
                            j += 2
                            continue
                        elif cur.startswith("-"):
                            j += 1
                            continue
                        else:
                            cand = cur.lstrip("#")
                            if cand.isdigit() and not pr_num:
                                pr_num = cand
                            j += 1
                            continue
                        j += 1
                    if repo_spec and pr_num:
                        m_repo = _REPO_SPEC_RE.fullmatch(repo_spec.strip())
                        if m_repo:
                            host = m_repo.group(1) or "github.com"
                            owner = m_repo.group(2)
                            repo = m_repo.group(3)
                            if repo.endswith(".git") and len(repo) > 4:
                                repo = repo[:-4]
                            _add(f"https://{host}/{owner}/{repo}/pull/{pr_num}")
                    break
                i += 1
    return found


def find_git_root(path):
    """Fast filesystem walk upward checking for .git (no subprocess)."""
    if not isinstance(path, str) or not path.strip():
        return ""
    raw = os.path.expanduser(path.strip())
    if not os.path.isabs(raw):
        return ""
    try:
        candidate = Path(raw)
        if candidate.is_file():
            candidate = candidate.parent
        for current in (candidate, *candidate.parents):
            try:
                if (current / ".git").exists():
                    return os.path.realpath(str(current))
            except OSError:
                continue
    except OSError:
        return ""
    return ""


def _resolve_dir_arg(raw_dir, base_cwd):
    if not isinstance(raw_dir, str):
        return ""
    cleaned = raw_dir.strip()
    if not cleaned or cleaned == "-" or cleaned.startswith("$"):
        return ""
    expanded = os.path.expanduser(cleaned)
    if os.path.isabs(expanded):
        return expanded
    if isinstance(base_cwd, str) and os.path.isabs(base_cwd):
        return os.path.normpath(os.path.join(base_cwd, expanded))
    return ""


def extract_command_repo_roots(command, base_cwd=""):
    """Extract realpath git repository roots referenced by cd, pushd, git -C, or git/gh in base_cwd."""
    if not isinstance(command, str) or not command.strip():
        return []
    roots = []
    seen = set()

    def _record_path(path_str):
        root = find_git_root(path_str)
        if root and root not in seen:
            seen.add(root)
            roots.append(root)

    cur_dir = base_cwd if (isinstance(base_cwd, str) and os.path.isabs(base_cwd)) else ""
    for segment in _CMD_SEGMENT_SPLIT_RE.split(command):
        seg = segment.strip()
        if not seg:
            continue
        tokens = _split_shell_tokens(seg)
        if not tokens:
            continue
        idx = 0
        # Skip leading env assignments like FOO=bar
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-") and not tokens[idx].startswith("/"):
            idx += 1
        if idx >= len(tokens):
            continue
        head = os.path.basename(tokens[idx])
        if head in ("cd", "pushd"):
            arg_idx = idx + 1
            while arg_idx < len(tokens) and tokens[arg_idx].startswith("-") and tokens[arg_idx] != "-":
                if tokens[arg_idx] == "--":
                    arg_idx += 1
                    break
                arg_idx += 1
            if arg_idx < len(tokens):
                resolved = _resolve_dir_arg(tokens[arg_idx], cur_dir or base_cwd)
                if resolved:
                    _record_path(resolved)
                    cur_dir = resolved
        elif head == "git":
            j = idx + 1
            while j < len(tokens):
                tok = tokens[j]
                if tok == "-C" and j + 1 < len(tokens):
                    resolved = _resolve_dir_arg(tokens[j + 1], cur_dir or base_cwd)
                    if resolved:
                        _record_path(resolved)
                    j += 2
                    continue
                if tok.startswith("-C") and len(tok) > 2:
                    resolved = _resolve_dir_arg(tok[2:], cur_dir or base_cwd)
                    if resolved:
                        _record_path(resolved)
                    j += 1
                    continue
                j += 1

    if cur_dir and _GIT_OR_GH_RE.search(command):
        _record_path(cur_dir)
    if isinstance(base_cwd, str) and os.path.isabs(base_cwd) and _GIT_OR_GH_RE.search(command):
        _record_path(base_cwd)
    return roots


def _merge_recent_list(existing, new_items, limit, *, reorder_existing=True):
    prev = [item for item in (existing if isinstance(existing, list) else []) if isinstance(item, str) and item]
    additions = []
    seen_add = set()
    for item in new_items:
        if isinstance(item, str) and item and item not in seen_add:
            seen_add.add(item)
            additions.append(item)
    if not additions:
        return prev, False, False
    prev_set = set(prev)
    has_new = any(item not in prev_set for item in additions)
    if reorder_existing:
        merged = [item for item in prev if item not in seen_add] + additions
    else:
        merged = prev + [item for item in additions if item not in prev_set]
    if len(merged) > limit:
        merged = merged[-limit:]
    return merged, merged != prev, has_new


def _inspect_pr_command(command):
    """Classify actionable gh pr / git push segments and whether stdout may yield PR URLs."""
    if not isinstance(command, str) or not command.strip():
        return False, False, False, []
    is_gh_pr = False
    is_git_push = False
    allow_output_urls = False
    actionable_segments = []
    for segment in _CMD_SEGMENT_SPLIT_RE.split(command):
        seg = segment.strip()
        if not seg:
            continue
        seg_actionable = False
        if GIT_PUSH_CMD_RE.search(seg):
            is_git_push = True
            allow_output_urls = True
            seg_actionable = True
        if "gh" in seg and "pr" in seg:
            tokens = _split_shell_tokens(seg)
            i = 0
            while i < len(tokens):
                if os.path.basename(tokens[i]) == "gh":
                    j = i + 1
                    while j < len(tokens):
                        tok = tokens[j]
                        if tok in ("-R", "--repo", "--hostname"):
                            j += 2
                            continue
                        if tok.startswith(("--repo=", "--hostname=", "-R")):
                            j += 1
                            continue
                        if tok.startswith("-"):
                            j += 1
                            continue
                        break
                    if j + 1 < len(tokens) and tokens[j] == "pr":
                        subcmd = tokens[j + 1]
                        if subcmd in _ACTIONABLE_GH_PR_SUBCOMMANDS:
                            is_gh_pr = True
                            seg_actionable = True
                            if subcmd in _OUTPUT_URL_GH_PR_SUBCOMMANDS:
                                allow_output_urls = True
                    break
                i += 1
        if seg_actionable:
            actionable_segments.append(seg)
    return is_gh_pr, is_git_push, allow_output_urls, actionable_segments


def record_pr_activity(state, *, event, tool_name, tool_args, cwd="", output_text="", now=None, failed=False, wake=True):
    """Record explicit PR URLs, actionable gh pr / git push repo roots, modes, and wake timestamps into hook state."""
    if not isinstance(state, dict):
        return False
    tool_lower = str(tool_name or "").strip().lower()
    if tool_lower not in _PR_COMMAND_TOOLS:
        return False

    now = time.time() if now is None else now
    args = _decode_args_dict(tool_args) if isinstance(tool_args, dict) else {}
    effective_cwd = cwd if (isinstance(cwd, str) and os.path.isabs(cwd)) else (state.get("cwd") or "")
    changed = False

    cmd = ""
    for key in ("command", "cmd", "CommandLine"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            cmd = val.strip()
            break
    arg_cwd = ""
    for key in ("workdir", "cwd", "Cwd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            arg_cwd = val.strip()
            break
    if arg_cwd:
        resolved_cwd = _resolve_dir_arg(arg_cwd, effective_cwd)
        if resolved_cwd:
            effective_cwd = resolved_cwd

    is_gh_pr, is_git_push, allow_output_urls, actionable_segments = _inspect_pr_command(cmd)
    if not (is_gh_pr or is_git_push):
        return False

    prs = []
    for seg in actionable_segments:
        prs.extend(extract_pr_urls(seg))
    if allow_output_urls and isinstance(output_text, str) and output_text:
        prs.extend(extract_pr_urls(output_text))
    if prs:
        merged_prs, prs_changed, _ = _merge_recent_list(
            state.get("trackedPrs"), prs, MAX_TRACKED_PRS, reorder_existing=wake
        )
        if prs_changed:
            state["trackedPrs"] = merged_prs
            changed = True

    roots = extract_command_repo_roots(cmd, effective_cwd)
    if roots:
        merged_repos, repos_changed, _ = _merge_recent_list(
            state.get("trackedRepos"), roots, MAX_TRACKED_REPOS, reorder_existing=wake
        )
        if repos_changed:
            state["trackedRepos"] = merged_repos
            changed = True
        modes = state.get("prRepoModes")
        if not isinstance(modes, dict):
            modes = {}
            state["prRepoModes"] = modes
        for root in roots:
            if is_gh_pr:
                if modes.get(root) != "gh_pr":
                    modes[root] = "gh_pr"
                    changed = True
            elif modes.get(root) != "gh_pr" and modes.get(root) != "git_push":
                modes[root] = "git_push"
                changed = True
        active_repos = set(state.get("trackedRepos") or ())
        for stale_repo in [r for r in modes if r not in active_repos]:
            del modes[stale_repo]
            changed = True

    should_wake = bool(prs) or not failed
    if wake and event == "PostToolUse" and should_wake:
        prev_wake = float(state.get("prWakeAt") or 0.0)
        if now >= prev_wake:
            state["prWakeAt"] = now
            changed = True

    return changed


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


def compact_transcript_path(path):
    """Prefer compact transcript.jsonl over transcript_full.jsonl when available."""
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return path or ""
    candidate = Path(path)
    if candidate.name == "transcript_full.jsonl":
        compact = candidate.with_name("transcript.jsonl")
        if compact.is_file():
            return str(compact)
    return path


def full_transcript_path(path):
    """Return sibling transcript_full.jsonl when available."""
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        return ""
    candidate = Path(path)
    if candidate.name == "transcript_full.jsonl" and candidate.is_file():
        return str(candidate)
    if candidate.name == "transcript.jsonl":
        full = candidate.with_name("transcript_full.jsonl")
        if full.is_file():
            return str(full)
    return ""


_HYDRATE_TYPES = frozenset(("USER_INPUT", "SYSTEM_MESSAGE", "PLANNER_RESPONSE"))
_HYDRATE_MARKERS = (b'"USER_INPUT"', b'"SYSTEM_MESSAGE"', b'"PLANNER_RESPONSE"')


def hydrate_subagent_transcript(compact_path, raw_text, max_scan_bytes=32 * 1024 * 1024):
    """Selectively hydrate truncated conversation records from sibling transcript_full.jsonl."""
    if not raw_text:
        return raw_text
    full_path = full_transcript_path(compact_path)
    if not full_path:
        return raw_text
    lines = raw_text.splitlines()
    needed = {}
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or '"truncated_fields"' not in stripped:
            continue
        try:
            item = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if item.get("type") not in _HYDRATE_TYPES:
            continue
        if not item.get("truncated_fields"):
            continue
        step_idx = item.get("step_index")
        if type(step_idx) is int:
            needed[step_idx] = idx
    if not needed:
        return raw_text

    hydrated = {}
    try:
        fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return raw_text
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.getuid():
                return raw_text
            scanned = 0
            for raw_line in stream:
                scanned += len(raw_line)
                if scanned > max_scan_bytes:
                    break
                if not any(marker in raw_line for marker in _HYDRATE_MARKERS):
                    continue
                try:
                    decoded = raw_line.decode("utf-8", "replace").strip()
                    item = json.loads(decoded)
                except ValueError:
                    continue
                if not isinstance(item, dict) or item.get("type") not in _HYDRATE_TYPES:
                    continue
                step_idx = item.get("step_index")
                if type(step_idx) is int and step_idx in needed:
                    hydrated[step_idx] = decoded
                    if len(hydrated) >= len(needed):
                        break
    except OSError:
        return raw_text

    if not hydrated:
        return raw_text
    for step_idx, full_line in hydrated.items():
        lines[needed[step_idx]] = full_line
    return "\n".join(lines)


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


def _db_summary(artifact_dir, conversation_id):
    if not artifact_dir or not conversation_id:
        return ""
    db_path = Path(artifact_dir).parent.parent / "conversation_summaries.db"
    if not db_path.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
        try:
            row = conn.execute(
                "SELECT summary FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row and isinstance(row[0], str):
                return _clean(row[0], 56)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return ""
    return ""


def read_transcript_tail(path, max_bytes=TRANSCRIPT_TAIL_BYTES):
    path = compact_transcript_path(path)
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


def _format_local_time(iso_text):
    if not isinstance(iso_text, str) or not iso_text:
        return ""
    try:
        parsed = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        return parsed.astimezone().strftime("%H:%M:%S")
    except ValueError:
        return ""


def _format_token_count(count):
    if not isinstance(count, (int, float)) or count <= 0:
        return ""
    count = int(count)
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}m"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k" if count < 100_000 else f"{count // 1_000}k"
    return str(count)


def _normalize_steps(raw_steps):
    raw_steps = _decode_arg(raw_steps)
    if not isinstance(raw_steps, list):
        return []
    steps = []
    for item in raw_steps:
        if not isinstance(item, dict):
            continue
        title = _clean(str(item.get("title") or ""), 120)
        status = str(item.get("status") or "pending").lower()
        if status not in ("pending", "in_progress", "done", "skipped", "failed"):
            status = "pending"
        if title:
            steps.append({"title": title, "status": status})
    return steps


def _short_path(value):
    if not isinstance(value, str) or not value:
        return ""
    path = value.strip()
    if "/" in path:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return parts[-1] if parts else path
    return path


def _summarize_tool_call(name, raw_args):
    args = _decode_args_dict(raw_args)
    if name == "run_command":
        label = _clean(str(args.get("toolSummary") or args.get("CommandLine") or ""), 96)
        return label
    if name in ("read_file", "edit_file", "write_file"):
        target = _short_path(str(args.get("Path") or ""))
        start = args.get("StartLine")
        end = args.get("EndLine")
        if target and start and end:
            return _clean(f"{target}:{start}-{end}", 96)
        return _clean(target, 96)
    if name == "manage_task":
        action = _clean(str(args.get("Action") or ""), 24)
        tid = str(args.get("TaskId") or "")
        short_tid = tid.rsplit("/", 1)[-1] if "/" in tid else tid
        return _clean(f"{action} {short_tid}".strip(), 64)
    if name == "invoke_subagent":
        role = _clean(str(args.get("Role") or args.get("TypeName") or ""), 64)
        return role
    if name == "send_message":
        msg = _clean(str(args.get("Message") or ""), 72)
        return msg
    if name == "search_web":
        return _clean(str(args.get("query") or ""), 80)
    if name == "schedule":
        return _schedule_label(args)
    if name == "swarm":
        action = _clean(str(args.get("action") or ""), 24)
        target = _clean(str(args.get("name") or args.get("title") or ""), 40)
        return _clean(f"{action} {target}".strip(), 64)
    if name == "update_steps":
        steps = _normalize_steps(args.get("steps"))
        if steps:
            done = sum(1 for s in steps if s["status"] == "done")
            active = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
            return _clean(f"{done}/{len(steps)}" + (f" · {active}" if active else ""), 96)
        return ""
    for key in ("toolSummary", "Path", "CommandLine", "Description", "Prompt", "query", "Action"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean(val, 80)
    return ""


def _parse_system_message(record):
    if record.get("source") == "SYSTEM_SDK":
        return None
    content = record.get("content") or ""
    if not isinstance(content, str) or not content.strip():
        return None
    inner = content
    tag_match = SYS_MSG_TAG_RE.search(content)
    if tag_match:
        inner = tag_match.group(1).strip()
    if "injected by a SessionStart hook:" in inner or "You're running in a Rex terminal." in inner:
        return None
    msg_match = AGENT_MSG_RE.match(inner)
    if msg_match:
        ts, sender, body = msg_match.group(1) or "", msg_match.group(2), msg_match.group(3).strip()
        return {"sender": sender, "body": body, "timestamp": ts}
    return {"sender": "", "body": inner, "timestamp": ""}


def parse_subagent_transcript(raw_text, *, parent_conv_id="", fallback_prompt="", fallback_model="", detail=False):
    """Extract structured progress, checklist steps, active tasks, and readable timeline."""
    prompt_limit = DETAIL_PROMPT_LIMIT if detail else 2400
    message_limit = 12_000 if detail else 240
    reply_limit = 16_000 if detail else 1000
    thinking_limit = 4_000 if detail else 180
    max_events = MAX_DETAIL_TIMELINE_EVENTS if detail else MAX_TIMELINE_EVENTS

    steps = []
    model = _clean(fallback_model, 64)
    prompt = _clean_multiline(fallback_prompt, prompt_limit)
    turn_count = 0
    tool_count = 0
    latest_context = 0
    total_output = 0
    last_time = ""
    active_tasks = {}
    events = []
    pending_calls = []
    seen_initial_prompt = False
    last_tool_activity = ""
    last_message_activity = ""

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

        kind = item.get("type") or ""
        ts = _format_local_time(item.get("created_at") or "")
        if ts:
            last_time = ts

        if kind == "USER_INPUT":
            limit = prompt_limit if not seen_initial_prompt else message_limit
            text = _clean_multiline(item.get("content") or "", limit)
            if text:
                if not seen_initial_prompt:
                    seen_initial_prompt = True
                    if not prompt:
                        prompt = text
                else:
                    msg_text = f"← {text}" if detail else ("▸ " + _clean(text, 240))
                    events.append({"time": ts, "kind": "message", "text": msg_text})
            continue

        if kind == "SYSTEM_MESSAGE":
            parsed = _parse_system_message(item)
            if not parsed:
                continue
            sender = parsed["sender"]
            body = parsed["body"]
            if "/task-" in sender:
                short_id = sender.rsplit("/", 1)[-1]
                fin = TASK_FINISHED_RE.search(body)
                still = TASK_STILL_RUNNING_RE.search(body)
                if fin:
                    tid, verb = fin.group(1), fin.group(2).lower()
                    task_meta = active_tasks.pop(tid, None) or active_tasks.pop(sender, None)
                    exit_match = EXIT_CODE_RE.search(body)
                    code = int(exit_match.group(1)) if exit_match else None
                    dur_match = TASK_DURATION_RE.search(body)
                    dur = _clean(dur_match.group(1), 24) if dur_match else ""
                    label = (task_meta or {}).get("label") or short_id
                    parts = [p for p in (dur, f"exit {code}" if code is not None else "") if p]
                    meta_suffix = f" ({', '.join(parts)})" if parts else ""
                    failed = verb == "failed" or (code is not None and code != 0)
                    prefix = "✗" if failed else "✓"
                    events.append({
                        "time": ts,
                        "kind": "error" if failed else "ok",
                        "text": f"{prefix} {label}{meta_suffix}",
                    })
                elif still:
                    elapsed_hint, desc = _clean(still.group(1), 24), _clean(still.group(2), 96)
                    task_meta = active_tasks.get(sender)
                    label = (task_meta or {}).get("label") or desc
                    events.append({
                        "time": ts,
                        "kind": "bg",
                        "text": f"⏳ {label} (running {elapsed_hint})",
                    })
                else:
                    summary = _clean(body, 180)
                    if summary:
                        events.append({"time": ts, "kind": "bg", "text": f"· {short_id}: {summary}"})
            elif sender and (sender == parent_conv_id or UUID_RE.fullmatch(sender)):
                if not seen_initial_prompt:
                    seen_initial_prompt = True
                    prompt = _clean_multiline(body, prompt_limit) or prompt
                else:
                    summary = _clean_multiline(body, message_limit) if detail else _clean(body, 240)
                    if summary:
                        if parent_conv_id and sender != parent_conv_id:
                            short_sender = sender[:8]
                            events.append({
                                "time": ts,
                                "kind": "message",
                                "target": short_sender,
                                "text": f"← {short_sender}: {summary}",
                            })
                        else:
                            events.append({"time": ts, "kind": "message", "text": f"← Parent: {summary}"})
            else:
                summary = _clean(body, 180)
                if summary:
                    events.append({"time": ts, "kind": "bg", "text": f"· {summary}"})
            continue

        if kind == "PLANNER_RESPONSE":
            turn_count += 1
            pending_calls.clear()
            if isinstance(item.get("model"), str) and item["model"].strip():
                model = _clean(item["model"], 64)
            inp = item.get("input_tokens") or 0
            cache = item.get("cache_read_tokens") or 0
            out = item.get("output_tokens") or 0
            if isinstance(inp, (int, float)) and isinstance(cache, (int, float)) and (inp + cache) > 0:
                latest_context = int(inp + cache)
            if isinstance(out, (int, float)) and out > 0:
                total_output += int(out)

            thinking = (
                _clean_multiline(item.get("thinking") or "", thinking_limit)
                if detail
                else _clean(item.get("thinking") or "", 180)
            )
            if thinking:
                events.append({"time": ts, "kind": "thinking", "text": f"💭 {thinking}"})

            calls = item.get("tool_calls") or []
            for call in calls:
                if not isinstance(call, dict) or not call.get("name"):
                    continue
                name = str(call["name"])
                raw_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                tool_count += 1
                if name == "update_steps":
                    decoded = _decode_args_dict(raw_args)
                    parsed_steps = _normalize_steps(decoded.get("steps"))
                    if parsed_steps:
                        steps = parsed_steps
                        done = sum(1 for s in steps if s["status"] == "done")
                        active = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
                        step_text = f"☑ Steps {done}/{len(steps)}" + (f" · {active}" if active else "")
                        events.append({"time": ts, "kind": "step", "text": step_text})
                    pending_calls.append({"name": name, "event": None, "summary": ""})
                    continue

                if name == "send_message":
                    decoded = _decode_args_dict(raw_args)
                    msg_body = _clean_multiline(str(decoded.get("Message") or decoded.get("message") or ""), reply_limit)
                    recipient = _clean(str(decoded.get("Recipient") or decoded.get("recipient") or ""), 64)
                    if msg_body:
                        target_label = "Parent" if (not recipient or not parent_conv_id or recipient == parent_conv_id) else recipient[:8]
                        events.append({
                            "time": ts,
                            "kind": "report",
                            "target": target_label,
                            "text": f"▸ {msg_body}",
                        })
                        last_message_activity = _clean(msg_body, 120)
                        pending_calls.append({"name": name, "event": None, "summary": "send_message"})
                        continue

                summary = _summarize_tool_call(name, raw_args)
                event_text = f"→ {name}" + (f"  {summary}" if summary else "")
                ev = {"time": ts, "kind": "tool", "text": event_text}
                events.append(ev)
                pending_calls.append({"name": name, "event": ev, "summary": summary or name})
                last_tool_activity = event_text

            text = _clean_multiline(item.get("content") or "", reply_limit)
            if text:
                events.append({"time": ts, "kind": "reply", "text": f"▸ {text}"})
                last_message_activity = _clean(text, 120)
            continue

        if kind == "GENERIC":
            content = item.get("content") or ""
            status = str(item.get("status") or "")
            call_info = pending_calls.pop(0) if pending_calls else None
            if not isinstance(content, str) or not content:
                continue

            bg_match = TASK_ID_RE.search(content)
            if bg_match and (status == "RUNNING" or "running as a background task" in content.lower()):
                tid = bg_match.group(1)
                short_id = tid.rsplit("/", 1)[-1]
                label = (call_info or {}).get("summary") or short_id
                active_tasks[tid] = {"id": tid, "shortId": short_id, "label": label}
                if call_info and call_info.get("event"):
                    call_info["event"]["text"] += f"  [bg {short_id}]"
                continue

            status_match = MANAGE_TASK_STATUS_RE.search(content)
            if status_match:
                tid, tstatus = status_match.group(1), status_match.group(2).upper()
                if tstatus != "RUNNING":
                    active_tasks.pop(tid, None)
                continue

            exit_match = EXIT_CODE_RE.search(content)
            if exit_match:
                code = int(exit_match.group(1))
                if call_info and call_info.get("event"):
                    if code == 0:
                        call_info["event"]["text"] += "  ✓"
                    else:
                        call_info["event"]["text"] += f"  ✗ exit {code}"
                        call_info["event"]["kind"] = "error"
                continue

    if len(events) > max_events:
        events = events[-max_events:]
    if detail and len(events) > 1:
        budget = 0
        kept = []
        for ev in reversed(events):
            size = len(ev.get("text") or "") + 32
            if kept and budget + size > DETAIL_EVENTS_CHAR_BUDGET:
                break
            kept.append(ev)
            budget += size
        kept.reverse()
        events = kept

    steps_done = sum(1 for s in steps if s["status"] == "done")
    steps_total = len(steps)
    in_progress_step = next((s["title"] for s in steps if s["status"] == "in_progress"), "")
    active_list = list(active_tasks.values())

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
        token_parts.append(f"{_format_token_count(latest_context)} ctx")
    if total_output:
        token_parts.append(f"{_format_token_count(total_output)} out")
    tokens_text = " · ".join(token_parts)

    plain_lines = []
    for ev in events:
        prefix = f"{ev['time']}  " if ev.get("time") else ""
        plain_lines.append(prefix + ev["text"])
    plain_text = "\n".join(plain_lines)
    if detail and events and len(plain_text) > DETAIL_FALLBACK_TEXT_LIMIT:
        plain_text = plain_text[-DETAIL_FALLBACK_TEXT_LIMIT:]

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
        "currentActivity": _clean(current_activity, 140),
        "lastUpdated": last_time,
        "events": events,
        "text": plain_text,
    }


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


def _subagent_transcript_for(artifact_dir, subagent_id, preferred_log=""):
    if preferred_log and os.path.isabs(preferred_log):
        return compact_transcript_path(preferred_log)
    if artifact_dir and subagent_id:
        compact = Path(artifact_dir).parent / subagent_id / ".system_generated/logs/transcript.jsonl"
        full = Path(artifact_dir).parent / subagent_id / ".system_generated/logs/transcript_full.jsonl"
        if compact.is_file() or not full.is_file():
            return str(compact)
        return str(full)
    return ""


def _record_timestamp(record, fallback):
    raw = record.get("created_at")
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return fallback


def _discover_subagents_from_transcript(state, records, by_subagent_id, now):
    """Backfill subagents launched in this conversation if a PreToolUse hook was missed."""
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return False
    conv_id = state.get("conversationId") or ""
    artifact_dir = state.get("artifactDir") or ""
    pruned = set(state.get("prunedSubagents") or ())
    changed = False
    pending_invocations = []

    # Track latest reply / wake / kill timestamps per subagent in this transcript tail so
    # old completed subagents never resurrect as "running" after being pruned.
    last_reply_at = {}
    last_wake_at = {}
    killed_at = {}
    for record in records:
        rtype = record.get("type") or ""
        rec_ts = _record_timestamp(record, now)
        if rtype == "PLANNER_RESPONSE":
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                cname = call.get("name") or ""
                cargs = _decode_args_dict(call.get("args"))
                if cname == "send_message":
                    recip = str(cargs.get("Recipient") or "")
                    if recip:
                        last_wake_at[recip] = rec_ts
                elif cname == "manage_subagents":
                    action = str(cargs.get("Action") or "").lower()
                    if action == "kill_all":
                        killed_at["*"] = rec_ts
                    elif action == "kill":
                        for cid in cargs.get("ConversationIds") or ():
                            if isinstance(cid, str) and cid:
                                killed_at[cid] = rec_ts
        elif rtype == "SYSTEM_MESSAGE":
            content = record.get("content") or ""
            if isinstance(content, str):
                sender_match = SENDER_RE.search(content)
                if sender_match and "/task-" not in sender_match.group(1):
                    last_reply_at[sender_match.group(1)] = rec_ts

    for record in records:
        rtype = record.get("type") or ""
        if rtype == "PLANNER_RESPONSE":
            pending_invocations.clear()
            for call in record.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("name") == "invoke_subagent":
                    pending_invocations.append(_decode_args_dict(call.get("args")))
            continue
        if rtype == "GENERIC" and pending_invocations:
            content = record.get("content") or ""
            if isinstance(content, str) and ("subagent" in content.lower() or "conversationId" in content):
                args = pending_invocations.pop(0)
                sub_match = SUBAGENT_ID_RE.search(content)
                if not sub_match:
                    continue
                sub_id = sub_match.group(1)
                if sub_id == conv_id or sub_id in pruned:
                    continue
                log_match = TASK_LOG_RE.search(content)
                log_path = _file_url_to_path(log_match.group(1)) if log_match else ""
                log_path = _subagent_transcript_for(artifact_dir, sub_id, log_path)
                if sub_id in by_subagent_id:
                    existing = tasks[by_subagent_id[sub_id]]
                    if log_path and (not existing.get("logFile") or existing["logFile"].endswith("transcript_full.jsonl")):
                        existing["logFile"] = log_path
                        changed = True
                    continue
                if state.get("fullyIdle") is True:
                    continue
                step_idx = record.get("step_index") if type(record.get("step_index")) is int else None
                key = f"discovered-{sub_id}"
                created_at = _record_timestamp(record, now)
                kill_ts = max(killed_at.get(sub_id, 0.0), killed_at.get("*", 0.0))
                reply_ts = last_reply_at.get(sub_id, 0.0)
                wake_ts = last_wake_at.get(sub_id, 0.0)
                item_state = "running"
                finished_at = None
                if kill_ts >= created_at and kill_ts >= wake_ts:
                    item_state = "stopped"
                    finished_at = kill_ts
                elif reply_ts >= created_at and reply_ts >= wake_ts:
                    item_state = "done"
                    finished_at = reply_ts
                if item_state != "running" and now - (finished_at or created_at) > FINISHED_RETENTION_SECONDS:
                    continue
                entry = {
                    "id": _task_id_from_key(key, step_idx),
                    "toolCallId": "",
                    "stepIdx": step_idx,
                    "taskId": "",
                    "subagentId": sub_id,
                    "kind": "subagent",
                    "label": _subagent_label(args),
                    "typeName": _clean(str(args.get("TypeName") or ""), 32),
                    "command": _clean_multiline(str(args.get("Prompt") or ""), DETAIL_PROMPT_LIMIT),
                    "model": _clean(str(args.get("Model") or ""), 48),
                    "cwd": state.get("cwd") or "",
                    "logFile": log_path,
                    "isDaemon": False,
                    "background": True,
                    "phase": "running",
                    "state": item_state,
                    "startedAt": created_at,
                }
                if finished_at is not None:
                    entry["finishedAt"] = finished_at
                tasks[key] = entry
                by_subagent_id[sub_id] = key
                changed = True
    return changed


def reconcile_transcript(state, records=None, now=None):
    """Apply completion and cancellation messages from transcript.jsonl to tracked tasks."""
    now = time.time() if now is None else now
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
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
                    if task.get("kind") == "subagent":
                        log_path = compact_transcript_path(log_path)
                    if log_path and task.get("logFile") != log_path:
                        task["logFile"] = log_path
                        changed = True
                if task.get("kind") == "subagent":
                    sub = SUBAGENT_ID_RE.search(content)
                    if sub and sub.group(1) != state.get("conversationId"):
                        exact_id = sub.group(1)
                        if task.get("subagentId") != exact_id:
                            other_key = by_subagent_id.get(exact_id)
                            if other_key and other_key != by_step[step_index]:
                                tasks[other_key]["subagentId"] = ""
                            task["subagentId"] = exact_id
                            by_subagent_id[exact_id] = by_step[step_index]
                            changed = True
                        sub_log = _subagent_transcript_for(state.get("artifactDir"), exact_id, task.get("logFile") or "")
                        if sub_log and task.get("logFile") != sub_log:
                            task["logFile"] = sub_log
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
            rec_ts = _record_timestamp(record, now)
            # Cancel any one-shot schedule timer whose TimerCondition matched this arriving message.
            for t in tasks.values():
                if (
                    isinstance(t, dict)
                    and t.get("kind") == "schedule"
                    and t.get("state") == "running"
                    and not t.get("cron")
                    and not t.get("isDaemon")
                ):
                    cond = str(t.get("timerCondition") or "").strip()
                    if cond and cond != "never" and sender != t.get("taskId") and float(t.get("startedAt") or 0) <= rec_ts:
                        if cond == "any" or cond == sender:
                            t["state"] = "stopped"
                            t["finishedAt"] = rec_ts
                            changed = True
            task_key = by_task_id.get(sender)
            sub_key = by_subagent_id.get(sender)
            if task_key and tasks[task_key].get("state") == "running":
                task = tasks[task_key]
                lower = content.lower()
                if task.get("kind") == "schedule" and task.get("isDaemon"):
                    continue
                if task.get("kind") == "schedule" and not task.get("cron"):
                    # A one-shot timer delivers its prompt (or cancellation) once and never fires again.
                    if any(word in lower for word in ("cancelled", "canceled", "killed", "stopped")):
                        task["state"] = "stopped"
                    else:
                        task["state"] = "done"
                    task["finishedAt"] = now
                    changed = True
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
            elif sub_key and tasks[sub_key].get("state") == "running":
                # Subagents may send progress messages mentioning "failed" or "completed"
                # while still working; only explicit termination system notices end them here.
                term = SUBAGENT_TERMINATED_RE.search(content)
                if term:
                    verb = term.group(1).lower()
                    task = tasks[sub_key]
                    if verb in ("cancelled", "canceled", "killed", "stopped"):
                        task["state"] = "stopped"
                    elif verb in ("failed", "crashed"):
                        task["state"] = "failed"
                    else:
                        task["state"] = "done"
                    task["finishedAt"] = now
                    changed = True

    # Retire expired one-shot schedule timers whose firing notice fell outside the transcript tail.
    for task in tasks.values():
        if (
            isinstance(task, dict)
            and task.get("kind") == "schedule"
            and task.get("state") == "running"
            and not task.get("cron")
            and not task.get("isDaemon")
        ):
            dur = task.get("durationSeconds")
            started_at = float(task.get("startedAt") or 0)
            if isinstance(dur, (int, float)) and dur > 0 and started_at > 0 and (now - started_at) > float(dur) + 15.0:
                task["state"] = "done"
                task["finishedAt"] = started_at + float(dur)
                changed = True

    if _discover_subagents_from_transcript(state, records, by_subagent_id, now):
        changed = True

    # Backfill trackedPrs / trackedRepos / prRepoModes from actionable PR command tool calls and their outputs.
    transcript_cwd = state.get("cwd") or ""
    pending_tool_calls = []
    for record in records:
        rtype = record.get("type") or ""
        if rtype == "PLANNER_RESPONSE":
            pending_tool_calls.clear()
            for call in record.get("tool_calls") or []:
                if not isinstance(call, dict) or not call.get("name"):
                    continue
                cname = str(call.get("name") or "")
                cargs = call.get("args") or {}
                pending_tool_calls.append((cname, cargs))
                if cname.strip().lower() in _PR_COMMAND_TOOLS:
                    if record_pr_activity(
                        state,
                        event="PreToolUse",
                        tool_name=cname,
                        tool_args=cargs,
                        cwd=transcript_cwd,
                        now=now,
                        wake=False,
                    ):
                        changed = True
        elif rtype == "GENERIC":
            matched_tool, matched_args = pending_tool_calls.pop(0) if pending_tool_calls else ("", {})
            if matched_tool.strip().lower() not in _PR_COMMAND_TOOLS:
                continue
            content = record.get("content") or ""
            if isinstance(content, str) and content:
                m_exit = EXIT_CODE_RE.search(content)
                cmd_failed = bool(m_exit and int(m_exit.group(1)) != 0)
                if record_pr_activity(
                    state,
                    event="PostToolUse",
                    tool_name=matched_tool,
                    tool_args=matched_args,
                    cwd=transcript_cwd,
                    output_text=content,
                    now=now,
                    failed=cmd_failed,
                    wake=False,
                ):
                    changed = True

    return changed


def _prune_tasks(state, now):
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    pruned = [s for s in (state.get("prunedSubagents") or []) if isinstance(s, str)]
    stale = [
        key for key, item in tasks.items()
        if not isinstance(item, dict)
        or (item.get("state") != "running" and now - float(item.get("finishedAt") or item.get("startedAt") or 0) > FINISHED_RETENTION_SECONDS)
    ]
    for key in stale:
        removed = tasks.pop(key, None)
        if isinstance(removed, dict) and removed.get("kind") == "subagent" and removed.get("subagentId"):
            sid = removed["subagentId"]
            if sid not in pruned:
                pruned.append(sid)
    if len(tasks) > MAX_STORED_TASKS:
        ordered = sorted(tasks.items(), key=lambda pair: (pair[1].get("state") == "running", float(pair[1].get("startedAt") or 0)))
        for key, _ in ordered[: len(tasks) - MAX_STORED_TASKS]:
            removed = tasks.pop(key, None)
            if isinstance(removed, dict) and removed.get("kind") == "subagent" and removed.get("subagentId") and removed.get("state") != "running":
                sid = removed["subagentId"]
                if sid not in pruned:
                    pruned.append(sid)
    if pruned:
        state["prunedSubagents"] = pruned[-64:]


def _find_task_key(tasks, *, tool_call_id=None, step_idx=None, task_id=None, subagent_id=None, label=None):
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
        if label and item.get("kind") == "subagent" and item.get("label") == label:
            return key
    return None


def _is_subagent_event(state, conversation_id, artifact_dir):
    if not conversation_id or not state.get("conversationId") or conversation_id == state.get("conversationId"):
        return False
    tasks = state.get("tasks") or {}
    if _find_task_key(tasks, subagent_id=conversation_id):
        return True
    parent = _db_parent(artifact_dir, conversation_id)
    if parent:
        return True
    # Also recognize unbound running subagents spawned by this conversation.
    if any(isinstance(item, dict) and item.get("kind") == "subagent" and item.get("state") == "running" and not item.get("subagentId")
           for item in tasks.values()):
        return True
    return False


def _swarm_worker_names(args):
    base = _clean(str(args.get("name") or ""), 24)
    if not base:
        return []
    tasks_list = args.get("tasks")
    if isinstance(tasks_list, list) and tasks_list:
        return [f"{base}-{idx}" for idx in range(1, len(tasks_list) + 1)]
    count = args.get("n")
    if isinstance(count, int) and count > 1:
        return [f"{base}-{idx}" for idx in range(1, min(count, 16) + 1)]
    return [base]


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
            for candidate_key, item in tasks.items():
                if isinstance(item, dict) and item.get("kind") == "subagent" and item.get("state") == "running" and not item.get("subagentId"):
                    item["subagentId"] = conversation_id
                    key = candidate_key
                    break
        if key is None:
            # Auto-register a running subagent/swarm worker even if its PreToolUse was missed.
            if event == "Stop" and payload.get("fullyIdle") is not False:
                return False
            key = f"subagent-{conversation_id}"
            label = _db_summary(artifact_dir, conversation_id) or f"Subagent {conversation_id[:8]}"
            tasks[key] = {
                "id": _task_id_from_key(key, None),
                "toolCallId": "",
                "stepIdx": None,
                "taskId": "",
                "subagentId": conversation_id,
                "kind": "subagent",
                "label": label,
                "typeName": "subagent",
                "command": "",
                "model": "",
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": _subagent_transcript_for(artifact_dir, conversation_id, transcript_path),
                "isDaemon": False,
                "background": True,
                "phase": "running",
                "state": "running",
                "startedAt": now,
                "lastActiveAt": now,
            }
        task = tasks[key]
        preferred_log = _subagent_transcript_for(artifact_dir, conversation_id, transcript_path)
        if preferred_log:
            task["logFile"] = preferred_log
        if event == "Stop":
            reason = str(payload.get("terminationReason") or "")
            if payload.get("fullyIdle") is not False and reason != "INJECTED_RESPONSE":
                task["state"] = "failed" if reason == "ERROR" else ("stopped" if reason == "USER_CANCELED" else "done")
                task["finishedAt"] = now
        else:
            if task.get("state") != "running":
                task["state"] = "running"
                task.pop("finishedAt", None)
            if isinstance(state.get("prunedSubagents"), list) and conversation_id in state["prunedSubagents"]:
                state["prunedSubagents"] = [s for s in state["prunedSubagents"] if s != conversation_id]
            task["lastActiveAt"] = now
            if event in ("PreToolUse", "PostToolUse"):
                sub_tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
                sub_tool_name = sub_tool_call.get("name") or ""
                sub_tool_args = sub_tool_call.get("args") if isinstance(sub_tool_call.get("args"), dict) else {}
                if event == "PostToolUse" and (sub_tool_name.lower() in _FS_MUTATING_TOOLS or sub_tool_name.lower() in _PR_COMMAND_TOOLS):
                    state["fsWakeAt"] = now
                if sub_tool_name.lower() in _PR_COMMAND_TOOLS:
                    sub_step_idx = payload.get("stepIdx") if type(payload.get("stepIdx")) is int else None
                    sub_output = ""
                    sub_failed = bool(payload.get("error"))
                    if event == "PostToolUse" and preferred_log and sub_step_idx is not None:
                        sub_records = read_transcript_tail(preferred_log)
                        sub_step = _step_record(sub_records, sub_step_idx)
                        sub_output = (sub_step or {}).get("content") or ""
                        if not sub_failed and sub_output:
                            m_exit = EXIT_CODE_RE.search(sub_output)
                            if m_exit and int(m_exit.group(1)) != 0:
                                sub_failed = True
                    record_pr_activity(
                        state,
                        event=event,
                        tool_name=sub_tool_name,
                        tool_args=sub_tool_args,
                        cwd=(cwd if isinstance(cwd, str) and cwd else "") or task.get("cwd") or state.get("cwd") or "",
                        output_text=sub_output,
                        now=now,
                        failed=sub_failed,
                    )
        state["updatedAt"] = now
        _prune_tasks(state, now)
        return True

    prev_conv = state.get("conversationId")
    if not prev_conv or (event == "SessionStart" and prev_conv != conversation_id) or (prev_conv != conversation_id and event != "Stop"):
        state.clear()
        state.update({
            "v": 1,
            "block": os.environ.get("REX_BLOCK", ""),
            "conversationId": conversation_id,
            "transcriptPath": compact_transcript_path(transcript_path) if isinstance(transcript_path, str) else "",
            "artifactDir": artifact_dir,
            "cwd": cwd if isinstance(cwd, str) else "",
            "fullyIdle": False,
            "updatedAt": now,
            "tasks": {},
        })
    else:
        if isinstance(transcript_path, str) and transcript_path:
            state["transcriptPath"] = compact_transcript_path(transcript_path)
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

    if event == "PreToolUse" and tool_name.lower() in _PR_COMMAND_TOOLS:
        record_pr_activity(
            state,
            event="PreToolUse",
            tool_name=tool_name,
            tool_args=tool_args,
            cwd=(cwd if isinstance(cwd, str) and cwd else "") or state.get("cwd") or "",
            now=now,
        )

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
                "timerCondition": _clean(tool_args.get("TimerCondition") or "", 128),
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": _default_task_log(artifact_dir, step_idx),
                "isDaemon": bool(tool_args.get("IsDaemon")),
                "background": True,
                "phase": "running",
                "state": "running",
                "startedAt": now,
            }
        elif tool_name == "invoke_subagent":
            prompt = _clean_multiline(tool_args.get("Prompt") or "", DETAIL_PROMPT_LIMIT)
            entry = {
                "id": _task_id_from_key(key, step_idx),
                "toolCallId": tool_id,
                "stepIdx": step_idx,
                "taskId": "",
                "subagentId": "",
                "kind": "subagent",
                "label": _subagent_label(tool_args),
                "typeName": _clean(tool_args.get("TypeName") or "", 32),
                "command": prompt,
                "model": _clean(tool_args.get("Model") or "", 48),
                "cwd": cwd if isinstance(cwd, str) else "",
                "logFile": "",
                "isDaemon": False,
                "background": True,
                "phase": "running",
                "state": "running",
                "startedAt": now,
                "lastActiveAt": now,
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

    if event == "PreToolUse" and tool_name == "send_message":
        recipient = str(tool_args.get("Recipient") or "")
        if isinstance(state.get("prunedSubagents"), list) and recipient in state["prunedSubagents"]:
            state["prunedSubagents"] = [s for s in state["prunedSubagents"] if s != recipient]
        key = _find_task_key(tasks, subagent_id=recipient)
        if key:
            task = tasks[key]
            task["state"] = "running"
            task.pop("finishedAt", None)
            task["lastActiveAt"] = now
            state["fullyIdle"] = False
            state["updatedAt"] = now
            return True

    if event == "PreToolUse" and tool_name == "swarm":
        action = str(tool_args.get("action") or "").lower()
        if action == "add":
            brief = _clean_multiline(tool_args.get("brief") or "", DETAIL_PROMPT_LIMIT)
            model = _clean(tool_args.get("model") or "", 48)
            names = _swarm_worker_names(tool_args)
            for idx, name in enumerate(names):
                wkey = f"{tool_id or f'swarm-{step_idx}'}-{idx}" if len(names) > 1 else (tool_id or f"swarm-{name}")
                tasks[wkey] = {
                    "id": _task_id_from_key(wkey, step_idx),
                    "toolCallId": tool_id,
                    "stepIdx": step_idx,
                    "taskId": "",
                    "subagentId": "",
                    "kind": "subagent",
                    "label": name,
                    "typeName": "swarm",
                    "command": brief,
                    "model": model,
                    "cwd": cwd if isinstance(cwd, str) else "",
                    "logFile": "",
                    "isDaemon": False,
                    "background": True,
                    "phase": "running",
                    "state": "running",
                    "startedAt": now,
                    "lastActiveAt": now,
                }
            if names:
                state["fullyIdle"] = False
                state["updatedAt"] = now
                _prune_tasks(state, now)
                return True

    records = read_transcript_tail(state.get("transcriptPath", ""))

    if event == "PostToolUse" and (tool_name.lower() in _FS_MUTATING_TOOLS or tool_name.lower() in _PR_COMMAND_TOOLS):
        state["fsWakeAt"] = now

    if event == "PostToolUse" and tool_name.lower() in _PR_COMMAND_TOOLS:
        post_step = _step_record(records, step_idx)
        post_content = (post_step or {}).get("content") or ""
        post_args = dict(tool_args)
        post_cwd = (cwd if isinstance(cwd, str) and cwd else "") or state.get("cwd") or ""
        if not any(post_args.get(k) for k in ("CommandLine", "command", "cmd")):
            cached_key = _find_task_key(tasks, tool_call_id=tool_id, step_idx=step_idx)
            if cached_key is not None:
                cached_task = tasks[cached_key]
                if cached_task.get("command"):
                    post_args["CommandLine"] = cached_task["command"]
                if cached_task.get("cwd") and not post_cwd:
                    post_cwd = cached_task["cwd"]
        post_failed = bool(payload.get("error"))
        if not post_failed and post_content:
            m_exit = EXIT_CODE_RE.search(post_content)
            if m_exit and int(m_exit.group(1)) != 0:
                post_failed = True
        record_pr_activity(
            state,
            event="PostToolUse",
            tool_name=tool_name,
            tool_args=post_args,
            cwd=post_cwd,
            output_text=post_content,
            now=now,
            failed=post_failed,
        )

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
                    if tool_name == "invoke_subagent":
                        log_path = compact_transcript_path(log_path)
                    if log_path:
                        task["logFile"] = log_path
                elif not task.get("logFile") and tool_name != "invoke_subagent":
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
                        exact_id = sub.group(1)
                        # Fix any mis-assigned speculative binding from concurrent SessionStart hooks.
                        for other_key, other in tasks.items():
                            if other_key != key and isinstance(other, dict) and other.get("subagentId") == exact_id:
                                other["subagentId"] = ""
                        task["subagentId"] = exact_id
                        task["logFile"] = _subagent_transcript_for(artifact_dir, exact_id, task.get("logFile") or "")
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

        elif tool_name == "swarm":
            action = str(tool_args.get("action") or "").lower()
            if action == "kill":
                name = _clean(str(tool_args.get("name") or ""), 24)
                if name:
                    key = _find_task_key(tasks, label=name)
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
