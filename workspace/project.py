"""Read-only project observations and explicit, user-initiated project actions.

No process is launched by refresh except bounded inspection commands. Script
processes outlive this observer; close deliberately never signals them.
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import importlib.util
import time
import unicodedata
from weakref import WeakValueDictionary

try:
    import agy_tasks
except ImportError:
    _agy_tasks_spec = importlib.util.spec_from_file_location("agy_tasks", Path(__file__).resolve().parent / "agy_tasks.py")
    agy_tasks = importlib.util.module_from_spec(_agy_tasks_spec)
    _agy_tasks_spec.loader.exec_module(agy_tasks)

try:
    import agent_hooks
except ImportError:
    _agent_hooks_spec = importlib.util.spec_from_file_location("agent_hooks", Path(__file__).resolve().parent / "agent_hooks.py")
    agent_hooks = importlib.util.module_from_spec(_agent_hooks_spec)
    _agent_hooks_spec.loader.exec_module(agent_hooks)

try:
    import pull_request
except ImportError:
    _pull_request_spec = importlib.util.spec_from_file_location("pull_request", Path(__file__).resolve().parent / "pull_request.py")
    pull_request = importlib.util.module_from_spec(_pull_request_spec)
    _pull_request_spec.loader.exec_module(pull_request)


class PathEvents:
    """Shallow macOS vnode notifications; callers keep a periodic fallback."""

    def __init__(self):
        self.queue = select.kqueue() if hasattr(select, "kqueue") else None
        self.paths = {}
        self.fds = {}

    def fileno(self):
        return self.queue.fileno()

    @staticmethod
    def fingerprint(fd):
        info = os.fstat(fd)
        return info.st_mtime_ns, info.st_size, info.st_mode, info.st_uid, info.st_gid

    def discard(self, path):
        fd = self.paths.pop(path)
        del self.fds[fd]
        os.close(fd)

    def sync(self, paths):
        if self.queue is None:
            return
        for path in self.paths.keys() - paths:
            self.discard(path)
        for path in paths - self.paths.keys():
            try:
                fd = os.open(path, getattr(os, "O_EVTONLY", os.O_RDONLY) | os.O_NONBLOCK)
            except OSError:
                continue  # A not-yet-created index/HEAD is covered by its parent.
            try:
                fingerprint = self.fingerprint(fd)
                self.queue.control([select.kevent(
                    fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB
                    | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE,
                )], 0)
            except OSError:
                os.close(fd)
                continue
            self.paths[path] = fd
            self.fds[fd] = path, fingerprint

    def drain(self):
        changed = set()
        retired = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
        while True:
            events = self.queue.control(None, 128, 0)
            for event in events:
                current = self.fds.get(event.ident)
                if current is None:
                    continue
                path, previous = current
                if event.fflags & retired:
                    changed.add(path)
                    self.discard(path)
                    continue
                fingerprint = self.fingerprint(event.ident)
                self.fds[event.ident] = path, fingerprint
                # macOS reports atime reads as NOTE_ATTRIB. A status scan must
                # not schedule another one just because it read the index.
                if fingerprint != previous or event.fflags & (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND):
                    changed.add(path)
            if len(events) < 128:
                return changed

    def close(self):
        if self.queue is None:
            return
        for path in list(self.paths):
            self.discard(path)
        self.queue.close()
        self.queue = None


class CheckoutGit:
    """Share one concurrent status read, never task or script state."""

    def __init__(self):
        self.lock = threading.Lock()
        self.value = None
        self.checked_at = self.expires_at = self.dirty_at = 0


_git_cache_guard = threading.Lock()
_git_cache = WeakValueDictionary()
_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_WHICH = shutil.which
_ORIG_PATH_IS_FILE = Path.is_file
_ORIG_OS_ACCESS = os.access
_process_cache_guard = threading.Lock()
_process_cache = {"expires_at": 0.0, "detailed": None, "basic": None}
_editors_cache_guard = threading.Lock()
_editors_cache = {}
_lsof_cache_guard = threading.Lock()
_lsof_listeners_cache = {"expires_at": 0.0, "by_pid": None}
_lsof_cwd_cache = {}
ACTIVE_PROJECT_REFRESH_INTERVAL = 4
PROJECT_REFRESH_INTERVAL = 10
PROJECT_EVENT_DELAY = 0.15
PROCESS_CACHE_TTL = 2.0
EDITORS_CACHE_TTL = 60.0
LSOF_LISTENERS_TTL = 2.0
LSOF_CWD_TTL = 5.0
_SKIP_WATCH_DIRS = frozenset((
    ".git", "node_modules", "target", "dist", "build", "__pycache__",
    ".venv", "venv", ".next", ".turbo", "vendor", "Pods", "DerivedData",
))


def _invalidate_process_caches():
    with _process_cache_guard:
        _process_cache["expires_at"] = 0.0
    with _lsof_cache_guard:
        _lsof_listeners_cache["expires_at"] = 0.0


class ProjectError(RuntimeError):
    pass


def _text(value):
    """Project metadata is untrusted terminal text, including filenames."""
    return "".join(c if c in "\n\t" or not unicodedata.category(c).startswith("C") else "�"
                   for c in str(value))


_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def _clip(value, limit):
    value = _text(value).replace("\n", " ").strip()
    if len(value) <= limit:
        return value
    return value[:limit - 1].rstrip() + "…"


def _identity(*parts):
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()[:24]


def _within(path, root):
    try:
        return os.path.commonpath((os.path.realpath(path), root)) == root
    except (ValueError, TypeError):
        return False


def _numstat(data):
    """Parse -z numstat, including its extra old/new pathname rename fields."""
    fields = data.split(b"\0")
    entries = []
    index = 0
    while index < len(fields) and fields[index]:
        added, removed, path = fields[index].split(b"\t", 2)
        index += 1
        old = None
        if not path:
            old, path = fields[index:index + 2]
            index += 2
        binary = added == b"-" or removed == b"-"
        entry = {"path": os.fsdecode(path), "added": 0 if binary else int(added),
                 "removed": 0 if binary else int(removed), "binary": binary,
                 "untracked": False}
        if old is not None:
            entry["oldPath"] = os.fsdecode(old)
        entries.append(entry)
    return entries


def _status(data):
    """Porcelain v1 -z has destination first for renames/copies."""
    fields, result, index = data.split(b"\0"), {}, 0
    while index < len(fields) and fields[index]:
        item = fields[index]
        index += 1
        status_code, path = item[:2].decode("ascii"), os.fsdecode(item[3:])
        # A staged deletion and an untracked replacement can share a pathname.
        # Preserve both facts instead of dropping the staged record.
        previous = result.get(path)
        if previous and status_code == "??":
            result[path] = previous[0] + "?"
        elif previous == "??":
            result[path] = status_code[0] + "?"
        else:
            result[path] = status_code
        if "R" in status_code or "C" in status_code:
            index += 1
    return result


class ProjectState:
    COMMAND_TIMEOUT = 4
    SUPERVISOR_INTERVAL = 15
    DIFF_LIMIT = 512 * 1024
    HISTORY_LIMIT = 30
    HISTORY_CHOICES = (15, 30, 60, 100)
    SCRIPT_SCAN_LIMIT = 4096
    TASK_TAIL_LIMIT = 96 * 1024
    REFRESH_INTERVAL = PROJECT_REFRESH_INTERVAL
    EVENT_DELAY = PROJECT_EVENT_DELAY
    AGENT_EXECUTABLES = frozenset((
        "agy", "antigravity", "codex", "claude", "claude.exe", "opencode", "omp", "rex-omp",
    ))
    SHELL_EXECUTABLES = frozenset(("sh", "zsh", "bash", "fish", "dash", "ksh"))

    def __init__(self, cwd, omp_pid, state_dir, *, omp_executable=None, command_path=None, agent_dir=None, config_home=None, provider=None, anchor=None, hook_state_dir=None):
        self.cwd = os.path.realpath(cwd)
        self._initial_cwd = self.cwd
        self.omp_pid = int(omp_pid)
        self.state_dir = Path(state_dir)
        self.omp_executable = omp_executable
        self.provider = provider
        self.anchor = anchor
        self.hook_state_dir = Path(hook_state_dir) if hook_state_dir else None
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.root = next((str(path) for path in (Path(self.cwd), *Path(self.cwd).parents)
                          if (path / ".git").exists()), self.cwd)
        config_home = config_home if config_home is not None else os.environ.get("XDG_CONFIG_HOME", "")
        if not os.path.isabs(config_home):
            config_home = str(Path.home() / ".config")
        self._config_directory = Path(config_home) / "rex-subagent-viewer" / "projects"
        self.project_key = "dir-" + _identity(self.cwd)
        self.config = self._config_directory / (self.project_key + ".json")
        self._worktrees = [self.root]
        self._lock = threading.RLock()
        self._pr_lock = threading.Lock()
        self._checkout_git = None
        self._pr = pull_request.PullRequestObserver()
        self._child_git_roots_cache = None
        self._last_pr_wake_at = 0.0
        self._last_pr_hook_sig = ("", (), (), 0.0)
        self._scripts = {}
        self._children = []
        self._script_runs = {}
        self._script_failures = {}
        self._owned_pids = {}
        self._agent_task_map = {}
        self._agent_tasks_by_id = {}
        self._agy_transcript_path = ""
        self._subagent_transcript_paths = []
        self._subagent_parse_cache = {}
        self._file_counts = {}
        self._script_files = {}
        self._supervisor_at = None
        self._supervisor = []
        self._supervisor_error = None
        self._closed = False
        self._env = dict(os.environ, OMP_CONFIG_SYNC="0", GIT_OPTIONAL_LOCKS="0",
                         GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", NO_COLOR="1")
        if command_path is not None:
            self._env["PATH"] = command_path
        if agent_dir is not None:
            self._env["PI_CODING_AGENT_DIR"] = agent_dir
        self._env["XDG_CONFIG_HOME"] = config_home

    def _safe_cwd(self):
        if os.path.isdir(self.cwd):
            return None
        home = str(Path.home())
        return home if os.path.isdir(home) else "/"

    def _set_cwd(self, new_cwd):
        real = os.path.realpath(new_cwd)
        if real == self.cwd:
            return False
        self.cwd = real
        self.root = next((str(path) for path in (Path(self.cwd), *Path(self.cwd).parents)
                          if (path / ".git").exists()), self.cwd)
        self.project_key = "dir-" + _identity(self.cwd)
        self.config = self._config_directory / (self.project_key + ".json")
        self._worktrees = [self.root]
        self._checkout_git = None
        self._child_git_roots_cache = None
        return True

    def _read_hook_candidate_cwd(self):
        seen = set()
        for path in (self._agy_hook_state_path(), self._hook_pr_state_path()):
            if path is None or path in seen or not path.is_file():
                continue
            seen.add(path)
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                        continue
                    data = json.loads(stream.read(1024 * 1024))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            cand = data.get("cwd")
            if isinstance(cand, str) and os.path.isabs(cand) and os.path.isdir(cand):
                return cand
            for repo in reversed(data.get("trackedRepos") or ()):
                if isinstance(repo, str) and os.path.isabs(repo) and os.path.isdir(repo):
                    return repo
        return None

    def _reconcile_cwd(self):
        if self.cwd != self._initial_cwd and os.path.isdir(self._initial_cwd):
            self._set_cwd(self._initial_cwd)
            return True
        if os.path.isdir(self.cwd):
            return True
        candidate = self._read_hook_candidate_cwd()
        if candidate:
            self._set_cwd(candidate)
            return True
        if self._can_use_process_cache():
            try:
                processes = self._basic_processes()
                if self.omp_pid in processes:
                    agent_pids = [self.omp_pid]
                    for pid, info in processes.items():
                        if info["parent"] == self.omp_pid and self._is_agent_process(info):
                            agent_pids.append(pid)
                    cwds = self._cached_cwds(agent_pids, processes)
                    for pid in reversed(agent_pids):
                        proc_cwd = cwds.get(pid)
                        if isinstance(proc_cwd, str) and os.path.isabs(proc_cwd) and os.path.isdir(proc_cwd):
                            self._set_cwd(proc_cwd)
                            return True
            except (OSError, ProjectError):
                pass
        return False

    def _run(self, args, cwd=None, timeout=None, allowed=(0,), input=None):
        try:
            result = subprocess.run(args, cwd=cwd or self.cwd, env=self._env,
                                    input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=self.COMMAND_TIMEOUT if timeout is None else timeout)
        except subprocess.TimeoutExpired as error:
            raise ProjectError("%s 采集超时（%ss）" % (args[0], error.timeout)) from error
        except OSError as error:
            raise ProjectError("%s: %s" % (args[0], error)) from error
        if result.returncode not in allowed:
            detail = (result.stdout + result.stderr).decode("utf-8", "replace").strip()
            raise ProjectError(_text(detail) or "%s 退出码 %s" % (args[0], result.returncode))
        return result

    def _git(self, *args, **kwargs):
        return self._run(["git", "--no-pager", *args], **kwargs)

    def _repository(self):
        result = self._git("rev-parse", "--show-toplevel", allowed=(0, 128))
        if result.returncode:
            # Only the ordinary non-repository condition is absence, not permission,
            # dubious-ownership or repository corruption errors.
            message = result.stderr.decode("utf-8", "replace")
            if "not a git repository" in message.lower():
                self.root = self.cwd
                return False
            raise ProjectError(_text(message.strip()))
        self.root = os.path.realpath(os.fsdecode(result.stdout.rstrip(b"\n")))
        return True

    def _baseline(self):
        result = self._git("rev-parse", "--verify", "HEAD", allowed=(0, 128))
        if result.returncode == 0:
            return result.stdout.decode("ascii").strip(), True
        # A missing HEAD is valid only on an unborn symbolic branch.
        branch = self._git("symbolic-ref", "--quiet", "HEAD", allowed=(0, 1, 128))
        if branch.returncode != 0:
            raise ProjectError("无法解析 HEAD: " + _text(result.stderr.decode("utf-8", "replace").strip()))
        reference = branch.stdout.decode("utf-8", "replace").strip()
        exists = self._git("show-ref", "--verify", "--quiet", reference, allowed=(0, 1))
        if exists.returncode == 0:
            raise ProjectError("HEAD 引用无法读取")
        # hash-object without -w computes the empty-tree ID without modifying Git.
        empty = self._git("hash-object", "-t", "tree", "--stdin", input=b"")
        return empty.stdout.decode("ascii").strip(), False

    def _untracked_count(self, relative, deadline):
        path = Path(self.root) / relative
        info = path.lstat()
        stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_mode)
        cached = self._file_counts.get(relative)
        if cached and cached[0] == stamp:
            return cached[1]
        if stat.S_ISLNK(info.st_mode):
            target = os.fsencode(os.readlink(path))
            counts = (target.count(b"\n") + int(bool(target) and not target.endswith(b"\n")), False)
        elif stat.S_ISREG(info.st_mode):
            count, last, binary = 0, b"", False
            with path.open("rb") as stream:
                first = True
                while True:
                    if time.monotonic() > deadline:
                        raise ProjectError("未跟踪文件统计超时；行数仅含已完成统计的文件")
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    if first and b"\0" in chunk[:8000]:
                        binary = True
                        break
                    first = False
                    count += chunk.count(b"\n")
                    last = chunk[-1:]
            counts = (0 if binary else count + int(bool(last) and last != b"\n"), binary)
        else:
            raise ProjectError("无法统计非普通未跟踪文件: " + _text(relative))
        self._file_counts[relative] = (stamp, counts)
        return counts

    def _changes(self):
        baseline, exists = self._baseline()
        # Run from the root so every pathname has a single, unambiguous base.
        status = _status(self._git("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                   cwd=self.root).stdout)
        raw = self._git("diff", "--numstat", "-z", "--find-renames", "--no-ext-diff",
                        "--no-textconv", baseline, "--", cwd=self.root).stdout
        entries = _numstat(raw)
        errors = []
        deadline = time.monotonic() + self.COMMAND_TIMEOUT
        for path, code in status.items():
            if "?" not in code:
                continue
            entry = {"path": path, "added": 0, "removed": 0, "untracked": True,
                     "binary": False, "status": "??"}
            try:
                entry["added"], entry["binary"] = self._untracked_count(path, deadline)
            except (OSError, ProjectError) as error:
                entry["incomplete"] = True
                errors.append(_text(error))
            entries.append(entry)
        for entry in entries:
            entry["status"] = "??" if entry["untracked"] else status.get(entry["path"], "  ")
            entry["staged"] = not entry["untracked"] and entry["status"][0] not in (" ", "?")
        live_untracked = {p for p, code in status.items() if "?" in code}
        self._file_counts = {p: value for p, value in self._file_counts.items() if p in live_untracked}
        changes = {"added": sum(e["added"] for e in entries),
                   "removed": sum(e["removed"] for e in entries), "files": len({e["path"] for e in entries}),
                   "staged": sum(code[0] not in (" ", "?") for code in status.values()),
                   "reference": "HEAD", "headExists": exists,
                   "entries": [{k: _text(v) if isinstance(v, str) else v for k, v in e.items()} for e in entries]}
        if errors:
            changes["incomplete"] = True
        return baseline if exists else "", changes, errors

    def _package_directory(self):
        directory = Path(self.cwd)
        while True:
            if (directory / "package.json").is_file():
                return directory
            if str(directory) == self.root or directory.parent == directory or not _within(directory, self.root):
                return None
            directory = directory.parent

    @staticmethod
    def _read_text(path):
        # Discovery never evaluates project configuration or invokes its tools.
        with path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ProjectError("配置超过 1MiB: " + str(path))
        try:
            return raw.decode("utf-8-sig")
        except UnicodeError as error:
            raise ProjectError("配置 UTF-8 无效: " + str(path)) from error

    @classmethod
    def _read_json(cls, path, jsonc=False):
        raw = cls._read_text(path)
        if jsonc:
            # Match strings first so comment markers and commas inside argv/env
            # remain literal. JSONC supports comments and trailing commas only.
            string = r'"(?:\\.|[^"\\])*"'
            raw = re.sub(string + r"|//[^\r\n]*|/\*[\s\S]*?\*/",
                         lambda match: match[0] if match[0].startswith('"') else " ", raw)
            raw = re.sub(string + r"|,\s*(?=[}\]])",
                         lambda match: match[0] if match[0].startswith('"') else "", raw)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise ProjectError("配置 JSON 无效: " + str(path)) from error

    def _script_project(self):
        if self._repository():
            common = os.fsdecode(self._git("rev-parse", "--git-common-dir").stdout.rstrip(b"\n"))
            common = os.path.realpath(os.path.join(self.cwd, common))
            self.project_key = "git-" + _identity(common)
            listing = self._git("worktree", "list", "--porcelain", "-z").stdout
            self._worktrees = [os.path.realpath(os.fsdecode(field[9:]))
                               for field in listing.split(b"\0") if field.startswith(b"worktree ")]
            self._worktrees = list(dict.fromkeys([self.root, *self._worktrees]))
        else:
            self.project_key = "dir-" + _identity(self.cwd)
            self._worktrees = [self.cwd]
        self.config = self._config_directory / (self.project_key + ".json")

    def _script_directory(self, value):
        if (not isinstance(value, str) or not value or "\0" in value or os.path.isabs(value)
                or any(unicodedata.category(c) == "Cs" for c in value) or ".." in Path(value).parts):
            raise ProjectError("命令 cwd 必须是项目内相对路径，不能含 ..")
        directory = os.path.realpath(os.path.join(self.root, value))
        if not _within(directory, self.root) or not os.path.isdir(directory):
            raise ProjectError("命令 cwd 必须是当前 checkout 内已有目录: " + _text(value))
        return os.path.relpath(directory, self.root), directory

    def _validate_portable_command(self, command, cwd):
        # Commands are shell programs, not merely argv. Inspect absolute path
        # occurrences even inside quotes, assignments and nested shell strings.
        for root in self._worktrees:
            if re.search(re.escape(root) + r"(?=$|[/\s'\";|&()<>=])", command):
                raise ProjectError("共享命令不能保存 checkout 绝对路径，请使用相对路径: " + _text(root))
        for match in re.finditer(r"/[^\s'\";|&()<>=]+", command):
            path = match[0].rstrip(",")
            if any(_within(path, root) for root in self._worktrees):
                raise ProjectError("共享命令不能指向 checkout 绝对路径: " + _text(path))
        try:
            words = shlex.split(command)
        except ValueError as error:
            raise ProjectError("命令 shell 引号无效") from error
        for word in words:
            if len(word) > 4096 or "\n" in word:
                continue
            word = word.split("=", 1)[-1]
            if os.path.isabs(word) and any(_within(word, root) for root in self._worktrees):
                raise ProjectError("共享命令不能指向 checkout 绝对路径: " + _text(word))
            path = os.path.realpath(os.path.join(cwd, word))
            # For nested checkouts, the innermost worktree owns the path.
            owner = max((root for root in self._worktrees if _within(path, root)), key=len, default=None)
            if owner is not None and owner != self.root:
                raise ProjectError("命令不能回落其他 worktree: " + _text(word))

    def _curated_config(self):
        if not self.config.exists():
            return {"v": 2, "project": self.project_key, "revision": 0, "scripts": []}
        data = self._read_json(self.config)
        if (not isinstance(data, dict) or data.get("v") != 2 or data.get("project") != self.project_key
                or type(data.get("revision")) is not int or data["revision"] < 0
                or not isinstance(data.get("scripts"), list)):
            raise ProjectError("项目精选命令配置格式无效: " + str(self.config))
        return data

    def _legacy_scripts(self, scripts, errors):
        if not self._config_directory.exists():
            return
        for index, path in enumerate(sorted(self._config_directory.glob("*.json"))):
            if index >= self.SCRIPT_SCAN_LIMIT:
                errors.append("旧命令配置扫描达到上限")
                break
            if path == self.config or path.is_symlink():
                continue
            try:
                data = self._read_json(path)
                if not isinstance(data, dict) or data.get("v") != 1:
                    continue
                old_cwd = data.get("cwd")
                if not isinstance(old_cwd, str) or not os.path.isabs(old_cwd):
                    continue
                old_cwd = os.path.realpath(old_cwd)
                owner = next((root for root in sorted(self._worktrees, key=len, reverse=True)
                              if _within(old_cwd, root)), None)
                if owner is None or (self.project_key.startswith("dir-") and old_cwd != self.cwd):
                    continue
                if not isinstance(data.get("scripts"), list):
                    raise ProjectError("旧项目命令 scripts 必须为数组")
                relative = os.path.relpath(old_cwd, owner)
                for row in data["scripts"]:
                    if not isinstance(row, dict):
                        raise ProjectError("旧项目命令条目无效")
                    name, command = self._validate_script(row.get("name"), row.get("command"))
                    key = "legacy-" + _identity(str(path), name, command)
                    scripts[key] = {"id": key, "label": name, "command": command,
                                    "source": "legacy", "kind": self._script_kind(name),
                                    "_cwd": os.path.join(self.root, relative), "_argv": None,
                                    "legacyConfig": str(path), "reviewRequired": True}
            except (OSError, ProjectError) as error:
                errors.append(_text("%s: %s" % (path, error)))

    @staticmethod
    def _validate_script(name, command):
        if not isinstance(name, str) or not name.strip() or len(name) > 120 or any(unicodedata.category(c).startswith("C") for c in name):
            raise ProjectError("命令名称不能为空或含控制字符，最多 120 字符")
        if (not isinstance(command, str) or not command.strip() or len(command) > 16384
                or "\0" in command or any(unicodedata.category(c) == "Cs" for c in command)):
            raise ProjectError("命令不能为空、含 NUL/无效 Unicode 或超过 16384 字符")
        return name.strip(), command

    def _nearest_file(self, names):
        directory = Path(self.cwd)
        while _within(directory, self.root):
            for name in names:
                path = directory / name
                if path.is_file():
                    if not _within(path, self.root):
                        raise ProjectError("项目配置指向项目外: " + str(path))
                    return path
            if str(directory) == self.root or directory.parent == directory:
                break
            directory = directory.parent
        return None

    @staticmethod
    def _script_kind(name):
        name = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name)
        words = set(re.split(r"[^a-z0-9]+", name.lower()))
        for kind, labels in (("dev", {"dev", "start", "serve", "watch"}),
                             ("build", {"build", "compile", "bundle"}),
                             ("test", {"test", "spec"}),
                             ("check", {"check", "lint", "typecheck", "format", "verify"})):
            if words & labels:
                return kind
        return "task"

    def _register_script(self, scripts, prefix, name, command, source, cwd, argv, stamp, env=None):
        name, command = self._validate_script(name, command)
        cwd = str(cwd)
        portable = [os.path.relpath(word, cwd) if os.path.isabs(word) and _within(word, self.root)
                    else word for word in argv]
        # ./ is required for directly executed relative files, unlike arguments.
        if os.path.isabs(argv[0]) and _within(argv[0], self.root) and "/" not in portable[0]:
            portable[0] = "./" + portable[0]
        invocation = shlex.join(portable)
        key = prefix + "-" + _identity(cwd, name, invocation, stamp)
        scripts[key] = {"id": key, "label": name, "command": invocation, "source": source,
                        "kind": self._script_kind(name), "_cwd": cwd, "_argv": argv,
                        "_dependencyCommand": command}
        if env is not None:
            scripts[key]["_env"] = env

    def _package_scripts(self, scripts):
        package = self._package_directory()
        if not package:
            return
        data = self._read_json(package / "package.json")
        if not isinstance(data, dict) or not isinstance(data.get("scripts", {}), dict):
            raise ProjectError("package.json scripts 必须为对象")
        declared, lock_manager, scan, stamps = None, None, package, []
        # Installed tools never decide which package manager owns a project.
        while True:
            manifest = scan / "package.json"
            if manifest.is_file():
                manifest_data = data if scan == package else self._read_json(manifest)
                stamps.append(self._read_text(manifest))
                if not isinstance(manifest_data, dict):
                    raise ProjectError("package.json 必须为对象: " + str(manifest))
                value = manifest_data.get("packageManager")
                if declared is None and value is not None:
                    if not isinstance(value, str) or not re.fullmatch(r"(npm|pnpm|yarn|bun)@[^\s\x00]+", value):
                        raise ProjectError("不支持的 packageManager: " + _text(value))
                    declared = value.split("@", 1)[0]
            if lock_manager is None:
                locks = (("bun.lock", "bun"), ("bun.lockb", "bun"), ("pnpm-lock.yaml", "pnpm"),
                         ("yarn.lock", "yarn"), ("package-lock.json", "npm"), ("npm-shrinkwrap.json", "npm"))
                found = [(scan / filename, runner) for filename, runner in locks if (scan / filename).is_file()]
                if len({runner for _, runner in found}) > 1:
                    raise ProjectError("同目录存在不同执行器的 lockfile，请先消除歧义: " + str(scan))
                if found:
                    lock_manager = found[0][1]
                    stamps.extend(str(path) for path, _ in found)
            if str(scan) == self.root or scan.parent == scan or not _within(scan.parent, self.root):
                break
            scan = scan.parent
        if declared and lock_manager and declared != lock_manager:
            raise ProjectError("packageManager 与最近 lockfile 执行器冲突")
        manager = declared or lock_manager or "npm"
        stamp = _identity(manager, *stamps)
        for name, command in data.get("scripts", {}).items():
            self._validate_script(name, command)
            argv = [manager, "run", *(["--"] if name.startswith("-") else []), name]
            self._register_script(scripts, "package", name, command, "package.json", package, argv, stamp)

    def _launch_scripts(self, scripts, errors):
        path = self._nearest_file((".claude/launch.json",))
        if path is None:
            return
        data = self._read_json(path, jsonc=True)
        if not isinstance(data, dict) or not isinstance(data.get("configurations"), list):
            raise ProjectError(str(path) + ": configurations 必须为数组")
        unknown = set(data) - {"version", "configurations"}
        if unknown:
            raise ProjectError(str(path) + ": 不支持的字段 " + ", ".join(sorted(unknown)))
        workspace = path.parent.parent.resolve()
        stamp = _identity(str(path), self._read_text(path))
        names = set()
        for index, item in enumerate(data["configurations"]):
            try:
                if not isinstance(item, dict):
                    raise ProjectError("配置必须为对象")
                unknown = set(item) - {"name", "runtimeExecutable", "runtimeArgs", "program", "args", "cwd", "env", "port", "autoPort"}
                if unknown:
                    raise ProjectError("不支持的启动字段: " + ", ".join(sorted(unknown)))
                if "autoPort" in item and item["autoPort"] is not False:
                    raise ProjectError("不支持 Desktop autoPort；请使用明确端口与命令")
                if "port" in item and (type(item["port"]) is not int or not 1 <= item["port"] <= 65535):
                    raise ProjectError("port 必须是 1–65535 的整数")
                name = item.get("name")
                self._validate_script(name, "launch")
                if name.strip() in names:
                    raise ProjectError("启动配置名称重复: " + name)
                names.add(name.strip())

                def literal(value):
                    if not isinstance(value, str) or "\0" in value or any(unicodedata.category(c) == "Cs" for c in value):
                        raise ProjectError("启动参数、cwd 和 env 必须为不含 NUL 的字符串")
                    value = value.replace("${workspaceFolder}", str(workspace))
                    if "${" in value:
                        raise ProjectError("不支持的启动变量: " + _text(value))
                    return value

                def arguments(field):
                    values = item.get(field, [])
                    if not isinstance(values, list):
                        raise ProjectError(field + " 必须为字符串数组")
                    return [literal(value) for value in values]

                executable, program = item.get("runtimeExecutable"), item.get("program")
                if executable is None and program is None:
                    raise ProjectError("缺少 runtimeExecutable 或 program")
                if executable is None and item.get("runtimeArgs"):
                    raise ProjectError("runtimeArgs 需要 runtimeExecutable")
                argv = ([literal(executable)] + arguments("runtimeArgs")) if executable is not None else []
                if program is not None:
                    argv.append(literal(program))
                argv.extend(arguments("args"))
                if not argv[0].strip():
                    raise ProjectError("启动程序不能为空")
                directory = (workspace / Path(literal(item.get("cwd", str(workspace))))).resolve()
                if not _within(directory, self.root) or not directory.is_dir():
                    raise ProjectError("启动 cwd 必须是项目内已有目录: " + str(directory))
                environment = item.get("env", {})
                if not isinstance(environment, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in environment):
                    raise ProjectError("env 必须为环境变量名称到字符串的对象")
                environment = {key: literal(value) for key, value in environment.items()}
                self._register_script(scripts, "launch", name, shlex.join(argv),
                                      str(path.relative_to(self.root)), directory, argv, stamp, environment)
            except ProjectError as error:
                errors.append(_text("%s configurations[%d]: %s" % (path, index, error)))

    def _taskfile_scripts(self, scripts, errors, just=False):
        path = self._nearest_file(("justfile", "Justfile", ".justfile") if just else ("GNUmakefile", "makefile", "Makefile"))
        if path is None:
            return
        raw = self._read_text(path)
        stamp = _identity(str(path), raw)
        names, blocked, private = set(), 0, False
        multiline = None
        for line in re.sub(r"\\\r?\n", " ", raw).splitlines():
            if just:
                if multiline:
                    if multiline in line:
                        multiline = None
                    continue
                delimiters = re.findall(r"'''|\"\"\"", line.split("#", 1)[0])
                if delimiters:
                    if delimiters.count(delimiters[0]) % 2:
                        multiline = delimiters[0]
                    continue
            if not line or line[0].isspace() or line.startswith("#"):
                continue
            if just:
                if line.startswith("["):
                    private = private or bool(re.search(r"\bprivate\b", line))
                    continue
                if re.match(r"(import|mod)\s", line):
                    errors.append(str(path) + ": 静态发现不展开 just import/mod")
                match = re.match(r"@?([A-Za-z_][A-Za-z0-9_-]*)([^:]*):(?![=])", line)
                if not match:
                    private = False
                    continue
                try:
                    parameters = shlex.split(match[2], comments=True)
                except ValueError:
                    errors.append(str(path) + ": 无法静态解析 recipe 参数: " + match[1])
                    private = False
                    continue
                required = any("=" not in parameter and not parameter.startswith("*") for parameter in parameters)
                if not private and not required:
                    names.add(match[1])
                private = False
            else:
                if re.match(r"(define|ifdef|ifndef|ifeq|ifneq)\b", line):
                    blocked += 1
                elif re.match(r"(endef|endif)\b", line):
                    blocked = max(0, blocked - 1)
                if blocked:
                    continue
                if re.match(r"\.RECIPEPREFIX\s*[:?+]?=", line):
                    errors.append(str(path) + ": 自定义 recipe 前缀无法安全静态发现")
                    return
                if re.match(r"-?(include|sinclude)\s", line):
                    errors.append(str(path) + ": 静态发现不展开 include")
                match = re.match(r"([^:=]+?)\s*::?(?![=])\s*(.*)", line)
                if not match or re.match(r"(?:override\s+|private\s+|export\s+)?[\w.-]+\s*[:?+!]?=", match[2]):
                    continue
                for name in match[1].split():
                    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", name):
                        names.add(name)
        for name in sorted(names):
            argv = ["just", "--justfile", str(path), "--", name] if just else ["make", "-f", str(path), "--", name]
            self._register_script(scripts, "just" if just else "make", name, shlex.join(argv),
                                  str(path.relative_to(self.root)), path.parent, argv, stamp)

    def _directory_scripts(self, scripts, errors):
        # Prefer configured wrappers, which may supply required flags or setup.
        wrapped = set()
        interpreters = {"sh", "bash", "zsh", "fish", "python", "python3", "node", "bun", "ruby", "perl", "deno", "tsx"}
        for script in scripts.values():
            try:
                words = shlex.split(script.get("_dependencyCommand", script["command"]))
            except ValueError:
                continue
            if not words:
                continue
            runner = Path(words[0]).name
            if runner in interpreters or re.fullmatch(r"python3\.\d+", runner):
                arguments = words[1:]
                if any(word in ("-c", "-m", "-e", "--eval") for word in arguments):
                    continue
                if runner == "bun" and arguments[:1] == ["run"]:
                    arguments = arguments[1:]
                target = next((word for word in arguments if not word.startswith("-")), None)
            else:
                target = words[0] if "/" in words[0] else None
            if target:
                wrapped.add(os.path.realpath(Path(script["_cwd"]) / target))

        roots = list(dict.fromkeys((self._package_directory() or Path(self.cwd), Path(self.root))))
        pending = [(root, root, 0) for root in reversed(roots)]
        directories, files, cache = set(), set(), {}
        extensions = {".sh": "sh", ".command": "sh", ".py": "python3", ".rb": "ruby",
                      ".pl": "perl", ".js": "node", ".mjs": "node", ".cjs": "node"}
        ignored = {"node_modules", "vendor", "venv", "__pycache__", "dist", "out", "target"}
        count = 0
        try:
            while pending:
                directory, cwd, depth = pending.pop()
                if directory in directories:
                    continue
                directories.add(directory)
                with os.scandir(directory) as entries:
                    children = []
                    for entry in entries:
                        count += 1
                        if count > self.SCRIPT_SCAN_LIMIT:
                            raise ProjectError("目录脚本扫描达到 %d 项上限；请用项目配置或私有命令登记其他脚本" % self.SCRIPT_SCAN_LIMIT)
                        children.append(entry)
                for entry in sorted(children, key=lambda item: item.name):
                    path = Path(entry.path)
                    if entry.name.startswith((".", "_")) or entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if depth < 3 and entry.name not in ignored and (depth > 0 or entry.name in ("scripts", "script", "bin", "tools")):
                            pending.append((path, cwd, depth + 1))
                        continue
                    if not entry.is_file(follow_symlinks=False) or path in files or not _within(path, self.root):
                        continue
                    files.add(path)
                    if str(path) in wrapped:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    executable = bool(info.st_mode & 0o111)
                    extension = path.suffix.lower()
                    if not executable and extension not in extensions and extension != ".ts":
                        continue
                    if depth == 0 and extension not in (".sh", ".command") and not executable and self._script_kind(path.stem) == "task":
                        continue
                    stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
                    try:
                        saved = self._script_files.get(path)
                        if saved and saved[0] == stamp:
                            argv, content_id = saved[1:]
                        else:
                            with path.open("rb") as stream:
                                shebang = stream.read(2) == b"#!"
                            if not shebang and extension not in extensions:
                                continue
                            raw = self._read_text(path)
                            if shebang:
                                argv = [str(path)] if executable else shlex.split(raw.splitlines()[0][2:].strip()) + [str(path)]
                                if len(argv) < 2 and not executable:
                                    raise ProjectError("脚本解释器为空: " + str(path))
                            else:
                                argv = [extensions[extension], str(path)]
                            content_id = _identity(raw)
                        cache[path] = (stamp, argv, content_id)
                        relative = str(path.relative_to(self.root))
                        self._register_script(scripts, "file", relative, shlex.join(argv),
                                              relative, cwd, argv, content_id)
                    except (OSError, ValueError, ProjectError) as error:
                        errors.append(_text("%s: %s" % (path, error)))
        finally:
            self._script_files = cache

    def _load_candidates(self):
        scripts, errors = {}, []
        for discover in (lambda: self._package_scripts(scripts),
                         lambda: self._launch_scripts(scripts, errors),
                         lambda: self._taskfile_scripts(scripts, errors),
                         lambda: self._taskfile_scripts(scripts, errors, just=True),
                         lambda: self._directory_scripts(scripts, errors)):
            try:
                discover()
            except (OSError, ProjectError) as error:
                errors.append(_text(error))
        self._legacy_scripts(scripts, errors)
        return scripts, list(dict.fromkeys(errors))

    def _dependency_stamp(self, command, cwd):
        stamps = []
        try:
            words = shlex.split(command)
        except ValueError:
            words = [command]
        for word in words:
            # Include referenced script contents, also when a package wrapper
            # suppressed its duplicate direct-file candidate.
            try:
                path = Path(cwd) / word
                relevant = _within(path, self.root) and path.is_file()
            except (OSError, ValueError):
                continue
            if relevant:
                stamps.extend((os.path.relpath(path, self.root), self._read_text(path)))
        return _identity(*stamps)

    def _load_scripts(self):
        candidates, errors = self._load_candidates()
        try:
            data = self._curated_config()
        except (OSError, ProjectError) as error:
            errors.append(_text(error))
            return {}, candidates, errors, 0
        scripts, names = {}, set()
        for row in data["scripts"]:
            try:
                if not isinstance(row, dict):
                    raise ProjectError("项目精选命令条目无效")
                name, command = self._validate_script(row.get("name"), row.get("command"))
                if name in names:
                    raise ProjectError("精选命令名称重复: " + name)
                names.add(name)
                relative, cwd = self._script_directory(row.get("cwd", "."))
                self._validate_portable_command(command, cwd)
                interactive = row.get("interactive", False)
                if type(interactive) is not bool:
                    raise ProjectError("精选命令 interactive 必须为布尔值")
                matched = min((item for item in candidates.values()
                               if item["source"] != "legacy" and item["command"] == command and item["_cwd"] == cwd),
                              key=lambda item: item["label"] != name, default=None)
                stamps = [self._dependency_stamp(command, cwd)]
                words = shlex.split(command)
                for candidate in candidates.values():
                    if candidate["source"] == "legacy" or candidate["_cwd"] != cwd:
                        continue
                    invocation = shlex.split(candidate["command"])
                    # Retain source fingerprints for verified wrappers with
                    # extra flags or shell chaining, not only exact matches.
                    if any(words[index:index + len(invocation)] == invocation
                           for index in range(len(words) - len(invocation) + 1)):
                        stamps.extend((candidate["id"],
                                       self._dependency_stamp(candidate["_dependencyCommand"], cwd)))
                dependency = _identity(*stamps)
                key = "curated-" + _identity(self.project_key, str(data["revision"]), name, command,
                                             relative, "interactive" if interactive else "", dependency)
                scripts[key] = {"id": key, "label": name, "command": command, "source": "curated",
                                "kind": self._script_kind(name), "_cwd": cwd,
                                "_argv": matched["_argv"] if matched else ["/bin/sh", "-c", command]}
                if interactive:
                    scripts[key]["interactive"] = True
                if matched and "_env" in matched:
                    scripts[key]["_env"] = matched["_env"]
            except (OSError, ProjectError) as error:
                errors.append(_text(error))
        return scripts, candidates, list(dict.fromkeys(errors)), data["revision"]

    def _public_scripts(self, scripts):
        public = []
        for key, script in scripts.items():
            item = {field: _text(script[field]) for field in ("id", "label", "command", "source", "kind")}
            item["cwd"] = _text(os.path.relpath(script["_cwd"], self.root))
            item["executionCwd"] = _text(script["_cwd"])
            for field in ("legacyConfig", "reviewRequired", "interactive"):
                if field in script:
                    item[field] = script[field]
            run = self._script_runs.get(key)
            if run:
                child = run["child"]
                code = child.poll()
                item.update(state="running" if code is None else "done" if code == 0 else "failed",
                            pid=child.pid, exitCode=code, logFile=_text(run["logFile"]))
            public.append(item)
        return public

    def _snapshot(self, include_candidates=False):
        with self._lock:
            scripts, candidates, errors, revision = {}, {}, [], 0
            if not self._reconcile_cwd():
                self._scripts = {}
                errors.append("工作目录不存在: " + _text(self.cwd))
                snapshot = {"scripts": [], "errors": errors,
                            "project": {"key": self.project_key, "root": self.root,
                                        "config": str(self.config), "revision": 0}}
                if include_candidates:
                    snapshot["candidates"] = []
                return snapshot
            try:
                self._script_project()
                scripts, candidates, errors, revision = self._load_scripts()
            except (OSError, ProjectError) as error:
                errors.append(_text(error))
            self._scripts = scripts
            errors.extend(message for key, message in self._script_failures.items() if key in scripts)
            snapshot = {"scripts": self._public_scripts(scripts), "errors": errors,
                        "project": {"key": self.project_key, "root": self.root,
                                    "config": str(self.config), "revision": revision}}
            if include_candidates:
                snapshot["candidates"] = self._public_scripts(candidates)
            return snapshot

    def script_snapshot(self):
        return self._snapshot()

    def candidate_snapshot(self):
        return self._snapshot(include_candidates=True)

    def set_scripts(self, rows, expected_revision):
        if not isinstance(rows, list):
            raise ProjectError("精选命令必须为数组")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ProjectError("expected_revision 必须为非负整数")
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            self._script_project()
            scripts, names = [], set()
            for row in rows:
                if not isinstance(row, dict) or set(row) - {"name", "command", "cwd", "interactive"}:
                    raise ProjectError("精选命令条目只能包含 name、command、cwd、interactive")
                name, command = self._validate_script(row.get("name"), row.get("command"))
                if name in names:
                    raise ProjectError("精选命令名称重复: " + name)
                names.add(name)
                relative, cwd = self._script_directory(row.get("cwd", "."))
                self._validate_portable_command(command, cwd)
                interactive = row.get("interactive", False)
                if type(interactive) is not bool:
                    raise ProjectError("精选命令 interactive 必须为布尔值")
                entry = {"name": name, "command": command, "cwd": relative}
                if interactive:
                    entry["interactive"] = True
                scripts.append(entry)
            self.config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.config.parent, 0o700)
            os.chmod(self.config.parent.parent, 0o700)
            fd = os.open(self.config.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a+b") as lock:
                os.fchmod(lock.fileno(), 0o600)
                fcntl.flock(lock, fcntl.LOCK_EX)
                current = self._curated_config()
                if current["revision"] != expected_revision:
                    raise ProjectError("项目命令 revision 已变化，请重新读取并复核")
                fd, temporary = tempfile.mkstemp(prefix=".project-", dir=self.config.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        json.dump({"v": 2, "project": self.project_key,
                                   "revision": expected_revision + 1, "scripts": scripts},
                                  stream, ensure_ascii=False)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, self.config)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            return self.script_snapshot()

    def run_script(self, id):
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            if not isinstance(id, str) or id not in self._scripts:
                raise ProjectError("命令不在当前项目快照中")
            self._script_project()
            current, _, errors, _ = self._load_scripts()
            if id not in current:
                raise ProjectError("命令已变化，请刷新后重试" + (": " + "; ".join(errors) if errors else ""))
            script = current[id]
            running = self._script_runs.get(id)
            if running and running["child"].poll() is None:
                return "仍在运行 %s · PID %d · %s" % (_text(script["label"]), running["child"].pid, running["logFile"])
            fd, path = tempfile.mkstemp(prefix="script-", suffix=".log", dir=self.state_dir)
            try:
                with os.fdopen(fd, "ab", buffering=0) as log:
                    os.fchmod(log.fileno(), 0o600)
                    environment = dict(self._env, **script.get("_env", {}))
                    environment["OMP_CONFIG_SYNC"] = "0"
                    child = subprocess.Popen(script["_argv"], cwd=script["_cwd"], env=environment,
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                             start_new_session=True, close_fds=True)
            except OSError as error:
                with open(path, "ab") as log:
                    log.write((_text(error) + "\n").encode("utf-8", "replace"))
                message = "启动失败: " + _text(error) + "；日志: " + path
                self._script_runs.pop(id, None)
                self._script_failures[id] = message
                raise ProjectError(message) from error
            self._children.append(child)
            self._script_runs[id] = {"child": child, "logFile": path,
                                     "label": script["label"], "command": script["command"],
                                     "cwd": script["_cwd"]}
            self._script_failures.pop(id, None)
        _invalidate_process_caches()
        return "已启动 %s · PID %d · %s" % (_text(script["label"]), child.pid, path)

    def script_launch_spec(self, id):
        """Re-verify a curated script before launching it in an interactive Rex terminal pane."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            if not isinstance(id, str) or id not in self._scripts:
                raise ProjectError("命令不在当前项目快照中")
            self._script_project()
            current, _, errors, _ = self._load_scripts()
            if id not in current:
                raise ProjectError("命令已变化，请刷新后重试" + (": " + "; ".join(errors) if errors else ""))
            script = current[id]
            return {
                "id": id,
                "label": _text(script["label"]),
                "command": _text(script["command"]),
                "cwd": script["_cwd"],
                "argv": list(script["_argv"]),
                "env": dict(script.get("_env", {})),
            }

    def open_task(self, id):
        """Authorize a selected script run, retaining this exact invocation."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            if not isinstance(id, str) or id not in self._scripts:
                raise ProjectError("命令不在当前项目快照中")
            self._script_project()
            current, _, errors, _ = self._load_scripts()
            if id not in current:
                raise ProjectError("命令已变化，请刷新后重试" + (": " + "; ".join(errors) if errors else ""))
            run = self._script_runs.get(id)
            if not run:
                raise ProjectError("脚本暂无运行记录")
            return dict(run, id=id)

    def stop_script_task(self, id, force=False):
        """Stop a running background project script (SIGTERM or SIGKILL)."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            run = self._script_runs.get(id)
        if not run:
            raise ProjectError("脚本未在运行")
        child = run["child"]
        if child.poll() is not None:
            raise ProjectError("脚本已停止")
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError as error:
            raise ProjectError("脚本已停止") from error
        except OSError:
            try:
                child.kill() if force else child.terminate()
            except ProcessLookupError as error:
                raise ProjectError("脚本已停止") from error
            except OSError as error:
                raise ProjectError("无法停止脚本: " + _text(error)) from error
        _invalidate_process_caches()
        verb = "已强制终止" if force else "已发送停止信号"
        return "%s %s · PID %d" % (verb, _text(run["label"]), child.pid)

    def restart_script_task(self, id):
        """Stop a running background script if needed, then start a fresh run."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            run = self._script_runs.get(id)
        if run and run["child"].poll() is None:
            child = run["child"]
            try:
                self.stop_script_task(id, force=False)
            except ProjectError:
                pass
            try:
                child.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                try:
                    self.stop_script_task(id, force=True)
                except ProjectError:
                    pass
                try:
                    child.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        self.run_script(id)
        return self.open_task(id)

    def task_snapshot(self, task):
        """Read only a bounded file tail; never scrape a terminal."""
        child = task["child"]
        code = child.poll()
        snapshot = {key: _text(task[key]) for key in ("id", "label", "command", "cwd", "logFile")}
        snapshot.update(kind="script", pid=child.pid,
                        state="running" if code is None else "done" if code == 0 else "failed",
                        exitCode=code, stoppable=(code is None), restartable=True,
                        text="", offset=0, truncated=False)
        fd = os.open(task["logFile"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ProjectError("任务日志不是私有普通文件")
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            cached = task.get("_tail")
            if cached and cached[0] == stamp:
                snapshot.update(text=cached[1], offset=cached[2], truncated=cached[2] > 0)
                return snapshot
            offset = max(0, info.st_size - self.TASK_TAIL_LIMIT)
            stream.seek(offset)
            raw = stream.read(self.TASK_TAIL_LIMIT)
        if offset:
            # A tail can begin in the middle of UTF-8 or an output line.
            newline = raw.find(b"\n")
            if newline >= 0:
                offset += newline + 1
                raw = raw[newline + 1:]
        snapshot.update(text=_text(raw.decode("utf-8", "replace")), offset=offset,
                        truncated=offset > 0)
        task["_tail"] = (stamp, snapshot["text"], offset)
        return snapshot

    EDITOR_SPECS = (
        ("cursor", "Cursor", "editor", "cursor", ("Cursor.app",), ("Cursor",)),
        ("code", "VS Code", "editor", "code", ("Visual Studio Code.app",), ("Electron",)),
        ("code-insiders", "VS Code Insiders", "editor", "code-insiders", ("Visual Studio Code - Insiders.app",), ("Electron",)),
        ("antigravity", "Antigravity", "editor", "antigravity", ("Antigravity.app",), ("Antigravity",)),
        ("grok-build", "Grok Build", "editor", None, ("Grok Build.app",), ("Grok Build", "Electron")),
        ("zed", "Zed", "editor", "zed", ("Zed.app",), ("zed",)),
        ("windsurf", "Windsurf", "editor", "windsurf", ("Windsurf.app",), ("Electron", "Windsurf")),
        ("trae", "Trae", "editor", "trae", ("Trae.app",), ("Electron", "Trae")),
        ("kiro", "Kiro", "editor", "kiro", ("Kiro.app",), ("Electron", "Kiro")),
        ("xcode", "Xcode", "editor", None, ("Xcode.app",), ("Xcode",)),
        ("sublime", "Sublime Text", "editor", "subl", ("Sublime Text.app",), ("sublime_text",)),
        ("nova", "Nova", "editor", "nova", ("Nova.app",), ("Nova",)),
        ("fleet", "Fleet", "editor", "fleet", ("Fleet.app",), ("Fleet",)),
        ("coteditor", "CotEditor", "editor", "cot", ("CotEditor.app",), ("CotEditor",)),
        ("webstorm", "WebStorm", "editor", "webstorm", ("WebStorm.app",), ("webstorm",)),
        ("idea", "IntelliJ IDEA", "editor", "idea", ("IntelliJ IDEA.app", "IntelliJ IDEA CE.app"), ("idea",)),
        ("pycharm", "PyCharm", "editor", "pycharm", ("PyCharm.app", "PyCharm CE.app"), ("pycharm",)),
        ("goland", "GoLand", "editor", "goland", ("GoLand.app",), ("goland",)),
        ("rustrover", "RustRover", "editor", "rustrover", ("RustRover.app",), ("rustrover",)),
        ("clion", "CLion", "editor", "clion", ("CLion.app",), ("clion",)),
        ("rider", "Rider", "editor", "rider", ("Rider.app",), ("rider",)),
        ("android-studio", "Android Studio", "editor", "studio", ("Android Studio.app",), ("studio",)),
        ("finder", "Finder", "files", None, (), ()),
        ("iterm", "iTerm", "terminal", None, ("iTerm.app",), ("iTerm2",)),
        ("warp", "Warp", "terminal", None, ("Warp.app",), ("stable", "Warp")),
        ("terminal-app", "Terminal.app", "terminal", None, ("Terminal.app",), ("Terminal",)),
    )

    @classmethod
    def _app_dirs(cls):
        return (
            Path("/Applications"),
            Path.home() / "Applications",
            Path.home() / "Applications" / "JetBrains Toolbox",
            Path("/System/Applications"),
            Path("/System/Applications/Utilities"),
        )

    @staticmethod
    def _bundle_present(app, binaries=()):
        if any((app / "Contents" / "MacOS" / binary).is_file() for binary in binaries):
            return True
        return (app / "Contents" / "Info.plist").is_file()

    @classmethod
    def is_valid_custom_editor(cls, value):
        if not isinstance(value, str):
            return False
        if value.startswith("app:"):
            name = value[4:].strip()
            if not name or len(name) > 120 or "/" in name or "\\" in name or ".." in name:
                return False
            return not any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        if value.startswith("cmd:"):
            cmd = value[4:].strip()
            if not cmd or len(cmd) > 256:
                return False
            if any(ch in cmd for ch in ("\0", "\n", "\r", ";", "&", "|", "$", "`", ">", "<", "*", "?", " ", "\t")):
                return False
            return not any(ord(ch) < 32 or ord(ch) == 127 for ch in cmd)
        return False

    @classmethod
    def custom_editor_label(cls, value):
        if not isinstance(value, str):
            return ""
        if value.startswith("app:"):
            name = value[4:].strip()
            return name[:-4] if name.lower().endswith(".app") else name
        if value.startswith("cmd:"):
            cmd = value[4:].strip()
            return os.path.basename(cmd) or cmd
        return ""

    @classmethod
    def installed_macos_apps(cls):
        """List installed .app bundles from user and system Applications folders."""
        has_open = Path("/usr/bin/open").is_file() and os.access("/usr/bin/open", os.X_OK)
        if not has_open:
            return []
        known_bundles = set()
        for _, _, _, _, bundles, _ in cls.EDITOR_SPECS:
            for bundle in bundles:
                known_bundles.add(bundle.lower())
        seen = set()
        apps = []
        for directory in (Path("/Applications"), Path.home() / "Applications", Path.home() / "Applications" / "JetBrains Toolbox"):
            if not directory.is_dir():
                continue
            try:
                entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if not name.endswith(".app") or name.startswith("."):
                    continue
                if name.lower() in known_bundles or name.lower() in seen:
                    continue
                if not cls._bundle_present(entry):
                    continue
                label = name[:-4]
                app_id = "app:" + label
                if not cls.is_valid_custom_editor(app_id):
                    continue
                seen.add(name.lower())
                apps.append({"id": app_id, "label": label, "category": "app", "available": True})
        return apps

    def _xcode_target(self):
        base = Path(self.cwd)
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return self.cwd
        for suffix in (".xcworkspace", ".xcodeproj"):
            for item in entries:
                if item.name.endswith(suffix) and item.is_dir():
                    return str(item)
        package = base / "Package.swift"
        if package.is_file():
            return str(package)
        return self.cwd

    @classmethod
    def available_editors(cls, env=None):
        """Detect installed editors, Finder, and external terminals on this host."""
        path_env = (env if env is not None else os.environ).get("PATH", "")
        has_open = Path("/usr/bin/open").is_file() and os.access("/usr/bin/open", os.X_OK)
        app_dirs = cls._app_dirs()
        available = []
        for key, label, category, executable, bundles, binaries in cls.EDITOR_SPECS:
            found = False
            if key == "finder":
                found = has_open or bool(shutil.which("xdg-open", path=path_env))
            elif executable and shutil.which(executable, path=path_env):
                found = True
            elif bundles and has_open:
                for directory in app_dirs:
                    for bundle in bundles:
                        app = directory / bundle
                        if cls._bundle_present(app, binaries):
                            found = True
                            break
                    if found:
                        break
            if found:
                available.append({"id": key, "label": label, "category": category, "available": True})
        return available

    def _resolve_custom_editor(self, preferred):
        if not self.is_valid_custom_editor(preferred):
            return None
        label = self.custom_editor_label(preferred)
        if preferred.startswith("app:"):
            has_open = Path("/usr/bin/open").is_file() and os.access("/usr/bin/open", os.X_OK)
            if not has_open:
                return preferred, label, "app", None
            raw_name = preferred[4:].strip()
            bundle_name = raw_name if raw_name.lower().endswith(".app") else raw_name + ".app"
            for directory in self._app_dirs():
                candidate = directory / bundle_name
                if self._bundle_present(candidate):
                    return preferred, label, "app", ["/usr/bin/open", "-a", str(candidate), self.cwd]
            return preferred, label, "app", None
        cmd = preferred[4:].strip()
        if os.path.isabs(cmd):
            if Path(cmd).is_file() and os.access(cmd, os.X_OK):
                return preferred, label, "custom", [cmd, self.cwd]
            return preferred, label, "custom", None
        resolved = shutil.which(cmd, path=self._env.get("PATH", ""))
        if resolved:
            return preferred, label, "custom", [resolved, self.cwd]
        return preferred, label, "custom", None

    def _resolve_editor(self, spec):
        key, label, category, executable, bundles, binaries = spec
        has_open = Path("/usr/bin/open").is_file() and os.access("/usr/bin/open", os.X_OK)
        if key == "finder":
            if has_open:
                return key, label, category, ["/usr/bin/open", self.cwd]
            xdg = shutil.which("xdg-open", path=self._env.get("PATH", ""))
            if xdg:
                return key, label, category, [xdg, self.cwd]
            return key, label, category, None
        if executable:
            command = shutil.which(executable, path=self._env.get("PATH", ""))
            if command:
                return key, label, category, [command, self.cwd]
        if bundles and has_open:
            for directory in self._app_dirs():
                for bundle in bundles:
                    app = directory / bundle
                    if self._bundle_present(app, binaries):
                        target = self._xcode_target() if key == "xcode" else self.cwd
                        return key, label, category, ["/usr/bin/open", "-a", str(app), target]
        return key, label, category, None

    def _editor(self, preferred="auto"):
        if self.is_valid_custom_editor(preferred):
            resolved = self._resolve_custom_editor(preferred)
            if resolved:
                return resolved[0], resolved[1], resolved[3]
            return None
        for spec in self.EDITOR_SPECS:
            key = spec[0]
            if preferred not in ("auto", key):
                continue
            resolved = self._resolve_editor(spec)
            if resolved[3] is not None:
                return resolved[0], resolved[1], resolved[3]
            if preferred == key:
                return resolved[0], resolved[1], None
        return None

    def editor_info(self, preferred="auto"):
        editor = self._editor(preferred)
        return {"id": editor[0], "label": editor[1], "available": editor[2] is not None} if editor else None

    @staticmethod
    def _can_use_editors_cache():
        return shutil.which is _ORIG_WHICH and Path.is_file is _ORIG_PATH_IS_FILE and os.access is _ORIG_OS_ACCESS

    def _can_use_process_cache(self):
        return "_run" not in self.__dict__ and subprocess.run is _ORIG_SUBPROCESS_RUN

    def editors_info(self):
        use_cache = self._can_use_editors_cache()
        cache_key = self._env.get("PATH", "")
        now = time.monotonic()
        if use_cache:
            with _editors_cache_guard:
                cached = _editors_cache.get(cache_key)
                if cached is not None and now < cached[0]:
                    return [dict(item) for item in cached[1]]
        available = []
        for spec in self.EDITOR_SPECS:
            key, label, category, command = self._resolve_editor(spec)
            if command is not None:
                available.append({"id": key, "label": label, "category": category, "available": True})
        if use_cache:
            with _editors_cache_guard:
                _editors_cache[cache_key] = (now + EDITORS_CACHE_TTL, available)
        return [dict(item) for item in available]

    def open_editor(self, preferred="auto"):
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            if not os.path.isdir(self.cwd) and not self._reconcile_cwd():
                raise ProjectError("工作目录不存在: " + _text(self.cwd))
            editor = self._editor(preferred)
            if editor is None:
                raise ProjectError("No supported editor found.")
            if editor[2] is None:
                raise ProjectError(editor[1] + " is not installed on this host.")
            self._run(editor[2])
            return "已打开 " + editor[1]

    def commit(self, message):
        if not isinstance(message, str) or not message.strip() or "\0" in message or len(message) > 65536:
            raise ProjectError("提交信息不能为空、含 NUL 或超过 65536 字符")
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            if not os.path.isdir(self.cwd) and not self._reconcile_cwd():
                raise ProjectError("工作目录不存在: " + _text(self.cwd))
            if not self._repository():
                raise ProjectError("当前目录不是 Git 仓库")
            baseline, _ = self._baseline()
            staged = self._git("diff", "--cached", "--quiet", "--no-ext-diff", baseline, "--", allowed=(0, 1))
            if staged.returncode == 0:
                raise ProjectError("没有已暂存的改动")
            # No add, -a, pathspec, hook bypass, or generated message. Let Git
            # retain its native staged-content and hook/error behavior.
            result = self._git("commit", "--file=-", input=message.encode("utf-8"), timeout=120)
            return _text(result.stdout.decode("utf-8", "replace").strip()) or "提交完成"

    def diff(self):
        if not os.path.isdir(self.cwd) and not self._reconcile_cwd():
            raise ProjectError("工作目录不存在: " + _text(self.cwd))
        if not self._repository():
            raise ProjectError("当前目录不是 Git 仓库")
        baseline, exists = self._baseline()
        # Spool instead of buffering potentially huge patches. The display has a
        # documented cap; numeric refresh never copies patch contents.
        with tempfile.TemporaryFile() as output:
            args = ["git", "--no-pager", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--find-renames", baseline, "--"]
            try:
                result = subprocess.run(args, cwd=self.root, env=self._env, stdout=output,
                                        stderr=subprocess.PIPE, timeout=10)
            except subprocess.TimeoutExpired as error:
                raise ProjectError("Git diff 超时（10s）") from error
            except OSError as error:
                raise ProjectError(_text(error)) from error
            if result.returncode:
                raise ProjectError(_text(result.stderr.decode("utf-8", "replace")))
            output.seek(0)
            raw = output.read(self.DIFF_LIMIT + 1)
        text = ("相对 HEAD（暂存 + 未暂存）\n" if exists else "HEAD 尚不存在；相对空树（暂存 + 未暂存）\n")
        text += raw[:self.DIFF_LIMIT].decode("utf-8", "replace")
        if len(raw) > self.DIFF_LIMIT:
            text += "\n[Diff 超过 512KiB，显示已截断]\n"
        status = _status(self._git("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=self.root).stdout)
        untracked = [path for path, code in status.items() if "?" in code]
        if untracked:
            text += "\n未跟踪文件（计入 Changes 数量；不展开文件正文）:\n"
            budget = self.DIFF_LIMIT
            for path in untracked:
                line = "  " + _text(path) + "\n"
                budget -= len(line.encode("utf-8", "replace"))
                if budget < 0:
                    text += "[未跟踪文件列表已截断]\n"
                    break
                text += line
        return _text(text)

    def _history(self, limit):
        result = self._git("log", "-n", str(limit), "--pretty=format:%H%x1f%s%x1e", allowed=(0, 128))
        if result.returncode:
            return []
        commits = []
        for record in result.stdout.decode("utf-8", "replace").split("\x1e"):
            record = record.strip("\r\n")
            if not record:
                continue
            sha, separator, subject = record.partition("\x1f")
            sha = sha.strip()
            if not separator or _COMMIT.fullmatch(sha) is None:
                continue
            subject = _text(subject).replace("\n", " ").strip() or sha[:7]
            commits.append({"id": sha, "short": sha[:7], "subject": subject})
        return commits

    def show_commit(self, sha):
        if not isinstance(sha, str) or _COMMIT.fullmatch(sha) is None:
            raise ProjectError("提交哈希无效")
        if not self._repository():
            raise ProjectError("当前目录不是 Git 仓库")
        kind = self._git("cat-file", "-t", "--", sha, allowed=(0, 128))
        if kind.returncode or kind.stdout.strip() != b"commit":
            raise ProjectError("不是提交")
        subject = _text(self._git("log", "-1", "--pretty=format:%s", sha).stdout.decode("utf-8", "replace"))
        title = _clip((sha[:7] + " " + subject.replace("\n", " ")).strip(), 80)
        with tempfile.TemporaryFile() as output:
            args = ["git", "--no-pager", "show", "-m", "--first-parent", "--no-color", "--no-ext-diff",
                    "--no-textconv", "--find-renames", "--pretty=format:", sha]
            try:
                result = subprocess.run(args, cwd=self.root, env=self._env, stdout=output,
                                        stderr=subprocess.PIPE, timeout=10)
            except subprocess.TimeoutExpired as error:
                raise ProjectError("Git show 超时（10s）") from error
            except OSError as error:
                raise ProjectError(_text(error)) from error
            if result.returncode:
                raise ProjectError(_text(result.stderr.decode("utf-8", "replace")))
            output.seek(0)
            raw = output.read(self.DIFF_LIMIT + 1)
        text = raw[:self.DIFF_LIMIT].decode("utf-8", "replace")
        if len(raw) > self.DIFF_LIMIT:
            text += "\n[Diff 超过 512KiB，显示已截断]\n"
        return {"title": title, "text": _text(text)}

    def _supervisor_rows(self):
        if self.omp_executable is None:
            return [], None
        now = time.monotonic()
        if self._supervisor_at is not None and now - self._supervisor_at < self.SUPERVISOR_INTERVAL:
            return self._supervisor, self._supervisor_error
        self._supervisor_at = now
        try:
            raw = self._run([self.omp_executable, "ps", "--plain", "--json", "--dir", self.cwd], cwd=self._safe_cwd()).stdout
            output = json.loads(raw)
            board = isinstance(output, dict)
            reports = output.get("reports") if board else output
            if not isinstance(reports, list):
                raise ProjectError("omp ps JSON reports 格式无效")
            rows = []
            for report in reports:
                if not isinstance(report, dict):
                    raise ProjectError("omp ps JSON scope 格式无效")
                if board:
                    scope = report.get("scope")
                    if not isinstance(scope, dict):
                        raise ProjectError("omp ps JSON scope 格式无效")
                    kind, directory, entries = scope.get("kind"), scope.get("dir"), report.get("units")
                else:
                    kind, directory, entries = report.get("kind"), report.get("projectDir"), report.get("daemons")
                if kind != "project" or not isinstance(directory, str) or os.path.realpath(directory) != self.cwd:
                    continue
                if not isinstance(entries, list):
                    raise ProjectError("omp ps JSON 服务列表格式无效")
                for row in entries:
                    if not isinstance(row, dict):
                        raise ProjectError("omp ps JSON 服务格式无效")
                    cwd = row.get("cwd")
                    if row.get("state") in ("exited", "failed") or not isinstance(cwd, str) or not _within(cwd, self.root):
                        continue
                    pids, name = (row.get("pids"), row.get("label") or row.get("key")) if board else (
                        (row.get("pid"),), row.get("name"))
                    if not isinstance(pids, (list, tuple)):
                        raise ProjectError("omp ps JSON 服务进程列表格式无效")
                    rows.extend({"pid": pid, "name": name} for pid in pids if type(pid) is int and pid > 0)
            self._supervisor, self._supervisor_error = rows, None
        except (ProjectError, ValueError, TypeError) as error:
            # Never call a failed refresh an empty successful observation, and
            # never retain a stale row as if it were a current listener.
            self._supervisor, self._supervisor_error = [], "服务采集: " + _text(error)
        return self._supervisor, self._supervisor_error

    @staticmethod
    def _process_table(raw):
        processes = {}
        for line in raw.decode("utf-8", "replace").splitlines():
            fields = line.split(None, 7)
            if len(fields) != 8:
                continue
            try:
                pid, parent = int(fields[0]), int(fields[1])
            except ValueError:
                continue
            processes[pid] = {"parent": parent, "start": " ".join(fields[2:7]), "command": fields[7]}
        return processes

    @staticmethod
    def _descendants(processes, roots):
        children = {}
        for pid, info in processes.items():
            children.setdefault(info["parent"], []).append(pid)
        result, pending = set(roots), list(roots)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in result:
                    result.add(child)
                    pending.append(child)
        return result

    def _lsof(self, pids, *arguments):
        result = self._run(["lsof", "-nP", "-a", "-p", ",".join(map(str, sorted(pids))), *arguments], cwd=self._safe_cwd(), allowed=(0, 1))
        if result.returncode == 1 and result.stderr.strip():
            raise ProjectError(_text(result.stderr.decode("utf-8", "replace").strip()))
        return result.stdout.decode("utf-8", "replace")

    def _cached_cwds(self, pids, processes):
        now = time.monotonic()
        result = {}
        missing = []
        with _lsof_cache_guard:
            for pid in pids:
                info = processes.get(pid)
                if info is None:
                    continue
                key = (pid, info["start"])
                entry = _lsof_cwd_cache.get(key)
                if entry is not None and now < entry[0]:
                    if entry[1] is not None:
                        result[pid] = entry[1]
                else:
                    missing.append(pid)
        for offset in range(0, len(missing), 128):
            batch = missing[offset:offset + 128]
            cwd_text = self._lsof(batch, "-d", "cwd", "-Fpfn")
            found = {}
            current_pid = None
            for line in cwd_text.splitlines():
                if line.startswith("p") and line[1:].isdigit():
                    current_pid = int(line[1:])
                elif line.startswith("n") and current_pid is not None:
                    found[current_pid] = line[1:]
            expires = time.monotonic() + LSOF_CWD_TTL
            with _lsof_cache_guard:
                if len(_lsof_cwd_cache) > 2048:
                    _lsof_cwd_cache.clear()
                for pid in batch:
                    info = processes.get(pid)
                    if info is not None:
                        value = found.get(pid)
                        _lsof_cwd_cache[(pid, info["start"])] = (expires, value)
                        if value is not None:
                            result[pid] = value
        return result

    def _cached_tcp_listeners(self):
        now = time.monotonic()
        with _lsof_cache_guard:
            if _lsof_listeners_cache["by_pid"] is not None and now < _lsof_listeners_cache["expires_at"]:
                return _lsof_listeners_cache["by_pid"]
        raw = self._run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-FpnT"], cwd=self._safe_cwd(), allowed=(0, 1))
        if raw.returncode == 1 and raw.stderr.strip():
            raise ProjectError(_text(raw.stderr.decode("utf-8", "replace").strip()))
        by_pid = {}
        current_pid = None
        for line in raw.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("p") and line[1:].isdigit():
                current_pid = int(line[1:])
            elif line.startswith("n") and current_pid is not None:
                by_pid.setdefault(current_pid, []).append(line[1:])
        with _lsof_cache_guard:
            _lsof_listeners_cache["by_pid"] = by_pid
            _lsof_listeners_cache["expires_at"] = time.monotonic() + LSOF_LISTENERS_TTL
        return by_pid

    @classmethod
    def _is_agent_process(cls, info):
        return os.path.basename(info["command"]).lower() in cls.AGENT_EXECUTABLES

    @staticmethod
    def _parse_etime(text):
        days = 0
        if "-" in text:
            day_text, text = text.split("-", 1)
            if not day_text.isdigit():
                return 0
            days = int(day_text)
        parts = text.split(":")
        if not parts or any(not part.isdigit() for part in parts):
            return 0
        numbers = [int(part) for part in parts]
        if len(numbers) == 2:
            hours, minutes, seconds = 0, numbers[0], numbers[1]
        elif len(numbers) == 3:
            hours, minutes, seconds = numbers
        else:
            return 0
        return days * 86400 + hours * 3600 + minutes * 60 + seconds

    _MCP_HELPER_RE = re.compile(
        r"(?:^|[/\s._-])(?:mcp[-_.]?(?:server|proxy|bridge|host|client|stdio|daemon)|[a-z0-9_-]+[-_.]mcp)(?:$|[/\s._@])",
        re.I,
    )
    _INTERNAL_HELPER_BASENAMES = frozenset((
        "codex-code-mode-host", "node_repl", "codex-mcp", "mcp-server", "mcp-proxy",
        "typescript-language-server", "rust-analyzer", "pyright-langserver", "gopls", "clangd", "sourcekit-lsp",
        "pbcopy", "pbpaste", "osascript",
    ))

    @classmethod
    def _is_internal_agent_helper(cls, command, args):
        base = os.path.basename(command).lower()
        if not base or base.startswith("(") or base in cls.AGENT_EXECUTABLES:
            return True
        if base in cls._INTERNAL_HELPER_BASENAMES:
            return True
        lower_args = args.lower()
        if any(marker in lower_args for marker in (
                "/.gemini/config/plugins/", "/.codex/plugins/", "/.codex/packages/", "/.claude/plugins/",
                "/.openviking/", "/.opencode/plugins/", "/.pi/agent/", "/.omp/agent/",
                "/cua_node/", "/mcp.mjs", "/mcp.js", "/mcp.ts", "/mcp-proxy",
                "/mcp/server", "/servers/mcp-", "-mcp/", "_mcp/",
                "--listen grpc+stdio://",
                "xcodebuildmcp", "chrome-devtools-mcp", "review-mcp", "@modelcontextprotocol",
                "rex-workspace/scripts/server.py")):
            return True
        if cls._MCP_HELPER_RE.search(lower_args):
            return True
        try:
            words = shlex.split(args)
        except ValueError:
            words = args.split()
        if any(word.lower() == "mcp" or word.lower().endswith("-mcp") or "mcp@" in word.lower() for word in words):
            return True
        return False

    @staticmethod
    def _task_label(command, args):
        base = os.path.basename(command) or command
        try:
            words = shlex.split(args)
        except ValueError:
            words = args.split()
        if len(words) >= 2:
            runner = os.path.basename(words[0]).lower()
            target = next((word for word in words[1:] if not word.startswith("-")), "")
            if runner in ("node", "nodejs", "bun", "python", "python3", "python3.9", "sh", "zsh", "bash") and target:
                target_path = Path(target)
                stem = target_path.name
                if stem in ("index.ts", "index.js", "main.py", "cli.ts", "cli.js"):
                    for parent in target_path.parents:
                        if parent.name not in ("", "src", "dist", "bin", "scripts"):
                            stem = parent.name
                            break
                if stem:
                    return _text(f"{runner} {stem}")[:64]
            if runner in ("npm", "pnpm", "yarn", "cargo", "uv", "go", "make", "just") and target:
                sub = " ".join(words[1:3]) if len(words) >= 3 and words[1] == "run" else target
                return _text(f"{runner} {sub}")[:64]
        return _text(base)[:64]

    def _detailed_processes(self, *, use_cache=True):
        can_cache = use_cache and self._can_use_process_cache()
        if can_cache:
            now = time.monotonic()
            with _process_cache_guard:
                if _process_cache["detailed"] is not None and now < _process_cache["expires_at"]:
                    return _process_cache["detailed"]
        raw = self._run(["ps", "-axo", "pid=,ppid=,uid=,etime=,lstart=,args="], cwd=self._safe_cwd()).stdout
        processes = {}
        basic = {}
        for line in raw.decode("utf-8", "replace").splitlines():
            fields = line.split(None, 9)
            if len(fields) != 10:
                continue
            try:
                pid, parent, uid = int(fields[0]), int(fields[1]), int(fields[2])
            except ValueError:
                continue
            etime = fields[3]
            start = " ".join(fields[4:9])
            args = fields[9].strip()
            if not args:
                continue
            command = args.split(None, 1)[0]
            processes[pid] = {"parent": parent, "uid": uid, "etime": etime,
                              "elapsed": self._parse_etime(etime), "start": start,
                              "command": command, "args": args}
            basic[pid] = {"parent": parent, "start": start, "command": command}
        if can_cache:
            with _process_cache_guard:
                _process_cache["detailed"] = processes
                _process_cache["basic"] = basic
                _process_cache["expires_at"] = time.monotonic() + PROCESS_CACHE_TTL
        return processes

    def _basic_processes(self):
        now = time.monotonic()
        with _process_cache_guard:
            if _process_cache["basic"] is not None and now < _process_cache["expires_at"]:
                return _process_cache["basic"]
        self._detailed_processes(use_cache=True)
        with _process_cache_guard:
            return _process_cache["basic"] or {}

    @staticmethod
    def _format_elapsed(seconds):
        seconds = max(0, int(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def _agy_hook_state_path(self):
        if not self.anchor or not self.hook_state_dir:
            return None
        if self.provider == "agy":
            return self.hook_state_dir / "agy-tasks" / (agy_tasks._digest(self.anchor) + ".json")
        normalized = agent_hooks.normalize_provider(self.provider)
        if self.provider != "omp" and normalized in agent_hooks.PROVIDERS:
            return self.hook_state_dir / "agent-tasks" / f"{normalized}-{agy_tasks._digest(self.anchor)}.json"
        return None

    def _hook_pr_state_path(self):
        if not self.anchor or not self.hook_state_dir:
            return None
        if self.provider == "agy":
            return self.hook_state_dir / "agy-tasks" / (agy_tasks._digest(self.anchor) + ".json")
        normalized = agent_hooks.normalize_provider(self.provider)
        if normalized in agent_hooks.PROVIDERS:
            return self.hook_state_dir / "agent-tasks" / f"{normalized}-{agy_tasks._digest(self.anchor)}.json"
        return None

    def _load_hook_pr_state(self):
        path = self._hook_pr_state_path()
        if path is None or not path.is_file():
            return "", [], [], {}, 0.0
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return "", [], [], {}, 0.0
        try:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    return "", [], [], {}, 0.0
                raw = stream.read(1024 * 1024)
            data = json.loads(raw)
        except (OSError, ValueError):
            return "", [], [], {}, 0.0
        if not isinstance(data, dict):
            return "", [], [], {}, 0.0
        session_token = str(data.get("conversationId") or data.get("sessionId") or "")
        repos = [r for r in (data.get("trackedRepos") or []) if isinstance(r, str) and os.path.isabs(r)][-32:]
        prs = [u for u in (data.get("trackedPrs") or []) if isinstance(u, str) and u.startswith("https://")][-64:]
        raw_modes = data.get("prRepoModes")
        repo_modes = {}
        if isinstance(raw_modes, dict):
            for k, v in raw_modes.items():
                if isinstance(k, str) and os.path.isabs(k) and v in ("gh_pr", "git_push"):
                    repo_modes[k] = v
        try:
            wake_at = float(data.get("prWakeAt") or 0.0)
        except (TypeError, ValueError):
            wake_at = 0.0
        return session_token, repos, prs, repo_modes, wake_at

    def _discover_child_git_roots(self):
        if self.root != self.cwd or (Path(self.cwd) / ".git").exists():
            return []
        now = time.monotonic()
        with self._pr_lock:
            cached = self._child_git_roots_cache
            if cached is not None and (now - cached[0]) < 15.0:
                return list(cached[1])
        roots = []
        try:
            with os.scandir(self.cwd) as entries:
                candidates = sorted(entries, key=lambda e: e.name)
            for entry in candidates:
                if entry.name.startswith(".") or entry.name == "node_modules":
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                    if (Path(entry.path) / ".git").exists():
                        real = os.path.realpath(entry.path)
                        if real not in roots:
                            roots.append(real)
                            if len(roots) >= 16:
                                break
                except OSError:
                    continue
        except OSError:
            roots = []
        with self._pr_lock:
            self._child_git_roots_cache = (now, list(roots))
        return roots

    def _load_agy_hook_state(self):
        path = self._agy_hook_state_path()
        if path is None or not path.is_file():
            return None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    return None
                raw = stream.read(1024 * 1024)
            data = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        self._agy_transcript_path = data.get("transcriptPath") or ""
        if not isinstance(data.get("tasks"), dict):
            return None
        if self.provider == "agy":
            agy_tasks.reconcile_transcript(data)
            self._agy_transcript_path = data.get("transcriptPath") or self._agy_transcript_path
        return data

    def _collect_agent_processes(self):
        uid = os.getuid()
        try:
            processes = self._detailed_processes()
        except (OSError, ProjectError):
            return {}, []
        if self.omp_pid not in processes:
            return processes, []
        children = {}
        for pid, info in processes.items():
            if info["uid"] == uid:
                children.setdefault(info["parent"], []).append(pid)
        agent_roots = {self.omp_pid}
        for child_pid in children.get(self.omp_pid, ()):
            if self._is_agent_process(processes[child_pid]):
                agent_roots.add(child_pid)
        with self._lock:
            script_pids = {child.pid for child in self._children if child.poll() is None}
        direct = []
        for root_pid in sorted(agent_roots):
            for child_pid in children.get(root_pid, ()):
                if child_pid in agent_roots or child_pid in script_pids:
                    continue
                info = processes[child_pid]
                if self._is_internal_agent_helper(info["command"], info["args"]):
                    continue
                target_pid = child_pid
                if os.path.basename(info["command"]).lower() in self.SHELL_EXECUTABLES:
                    sub = [p for p in children.get(child_pid, ())
                           if not self._is_internal_agent_helper(processes[p]["command"], processes[p]["args"])]
                    if len(sub) == 1:
                        target_pid = sub[0]
                if self._is_internal_agent_helper(processes[target_pid]["command"], processes[target_pid]["args"]):
                    continue
                direct.append((child_pid, target_pid))
        return processes, direct

    _MATCH_STOP_TOKENS = frozenset((
        "bin", "usr", "opt", "var", "tmp", "private", "users", "home", "local", "share",
        "src", "dist", "app", "lib", "etc", "dev", "null", "env",
        "sh", "zsh", "bash", "node", "nodejs", "bun", "python", "python3",
        "cat", "sed", "awk", "tail", "head", "grep", "rg", "ls", "find", "echo", "date", "git",
        "mjs", "cjs", "json", "jsonl", "log", "txt", "true", "false",
    ))

    @classmethod
    def _match_hook_process(cls, command_text, processes, candidates, claimed):
        raw_cmd = (command_text or "").strip()
        if not raw_cmd:
            return None
        tokens = [
            tok for tok in re.findall(r"[A-Za-z0-9._/-]{3,}", raw_cmd)
            if tok not in ("/bin/sh", "/bin/zsh", "/bin/bash")
            and tok.lower().strip("./-") not in cls._MATCH_STOP_TOKENS
        ]
        if not tokens:
            return None
        best_pid, best_score = None, 0
        for top_pid, display_pid in candidates:
            if display_pid in claimed:
                continue
            combined = processes[top_pid]["args"] + " " + processes[display_pid]["args"]
            if raw_cmd in combined:
                return display_pid
            combined_words = set(re.findall(r"[A-Za-z0-9._/-]{3,}", combined))
            score = sum(1 for tok in tokens if tok in combined_words)
            if score > best_score:
                best_pid, best_score = display_pid, score
        if best_pid is not None and best_score >= max(1, min(2, len(tokens))):
            return best_pid
        return None

    def _agent_observations(self):
        """Observe live agent tasks and subagents via lifecycle hooks, enriched with OS process verification."""
        hook_supported = self.provider == "agy" or (
            self.provider != "omp" and agent_hooks.normalize_provider(self.provider) in agent_hooks.PROVIDERS
        )
        if not hook_supported:
            with self._lock:
                self._agent_task_map = {}
                self._agent_tasks_by_id = {}
                self._subagent_transcript_paths = []
            return [], [], []

        now = time.time()
        hook_state = self._load_agy_hook_state()
        if self.provider != "agy" and not hook_state:
            with self._lock:
                self._agent_task_map = {}
                self._agent_tasks_by_id = {}
                self._subagent_transcript_paths = []
            return [], [], []
        has_hook_commands = bool(
            hook_state and any(
                isinstance(item, dict) and item.get("state") == "running" and (item.get("kind") or "command") == "command"
                for item in hook_state.get("tasks", {}).values()
            )
        )
        processes, direct = self._collect_agent_processes() if (self.provider == "agy" or has_hook_commands) else ({}, [])

        tasks, subagents, mapping, claimed = [], [], {}, set()
        subagent_watch = []
        if hook_state:
            transcript_path = hook_state.get("transcriptPath") or ""
            parent_conv_id = hook_state.get("conversationId") or hook_state.get("sessionId") or ""
            for raw in hook_state.get("tasks", {}).values():
                if not isinstance(raw, dict):
                    continue
                task_session = str(raw.get("sessionId") or "")
                if parent_conv_id and task_session and task_session != parent_conv_id:
                    continue
                kind = raw.get("kind") or "command"
                raw_state = raw.get("state") or "running"
                task_id = str(raw.get("id") or "")
                if not task_id:
                    continue
                started_at = float(raw.get("startedAt") or now)
                finished_at = float(raw.get("finishedAt") or 0) if raw.get("finishedAt") else 0.0

                if kind == "subagent":
                    if raw_state != "running" and now - (finished_at or started_at) > agy_tasks.FINISHED_RETENTION_SECONDS:
                        continue
                    label = _text(raw.get("label") or "Subagent")[:64]
                    subagent_id = _text(raw.get("subagentId") or "")
                    raw_log = raw.get("logFile") or ""
                    resolved_log = self._resolve_subagent_log_path(raw_log, subagent_id, hook_state)
                    parsed, _, _ = self._parse_subagent_progress(
                        resolved_log,
                        parent_conv_id=parent_conv_id,
                        fallback_prompt=raw.get("command") or "",
                        fallback_model=raw.get("model") or "",
                        hook_task=raw,
                        detail=False,
                    )
                    sub_parent = str(parsed.get("parentSessionId") or "")
                    if not sub_parent and self.provider == "codex" and resolved_log and os.path.isabs(resolved_log):
                        sub_parent = agent_hooks._read_codex_session_meta(resolved_log).get("parent_session_id") or ""
                    if parent_conv_id and sub_parent and sub_parent != parent_conv_id:
                        continue
                    effective_state = raw_state
                    effective_finished_at = finished_at
                    if raw_state == "running" and parsed.get("lifecycleState") in ("done", "stopped"):
                        effective_state = parsed["lifecycleState"]
                        effective_finished_at = float(parsed.get("completedAt") or 0.0)
                        if not effective_finished_at and resolved_log and os.path.isabs(resolved_log):
                            try:
                                effective_finished_at = os.path.getmtime(resolved_log)
                            except OSError:
                                effective_finished_at = now
                        if not effective_finished_at:
                            effective_finished_at = now
                    if effective_state != "running" and now - (effective_finished_at or started_at) > agy_tasks.FINISHED_RETENTION_SECONDS:
                        continue
                    end_at = effective_finished_at if (effective_state != "running" and effective_finished_at) else now
                    age = max(0.0, end_at - started_at)
                    elapsed = self._format_elapsed(age)
                    started = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started_at))
                    steps_done = parsed["stepsDone"]
                    steps_total = parsed["stepsTotal"]
                    if effective_state == "running":
                        if steps_total > 0:
                            detail = f"{steps_done}/{steps_total}"
                        else:
                            detail = elapsed or "running"
                        if resolved_log and os.path.isabs(resolved_log):
                            subagent_watch.append(resolved_log)
                    else:
                        detail = effective_state
                    entry = {
                        "id": task_id,
                        "label": label,
                        "command": _text(parsed["prompt"] or raw.get("command") or ""),
                        "cwd": _text(raw.get("cwd") or ""),
                        "logFile": _text(resolved_log),
                        "taskId": "",
                        "subagentId": subagent_id,
                        "typeName": _text(raw.get("typeName") or ""),
                        "model": _text(parsed["model"] or raw.get("model") or ""),
                        "pid": None,
                        "started": started,
                        "startedAt": started_at,
                        "elapsed": elapsed,
                        "detail": detail,
                        "activity": _text(parsed["currentActivity"]),
                        "stepsDone": steps_done,
                        "stepsTotal": steps_total,
                        "turnCount": parsed["turnCount"],
                        "toolCount": parsed["toolCount"],
                        "tokens": _text(parsed["tokens"]),
                        "state": effective_state,
                        "kind": "subagent",
                        "stoppable": False,
                        "transcriptPath": transcript_path,
                        "parentConversationId": parent_conv_id,
                    }
                    subagents.append(entry)
                    continue

                if raw_state != "running":
                    continue
                age = max(0.0, now - started_at)
                if raw.get("phase") == "starting" and not raw.get("background") and age < 2.0:
                    continue
                label = _text(raw.get("label") or kind)[:64]
                pid = None
                started = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(started_at))
                elapsed = self._format_elapsed(age)
                stoppable = False
                if kind == "command" and direct:
                    matched_pid = self._match_hook_process(raw.get("command") or "", processes, direct, claimed)
                    if matched_pid is not None:
                        claimed.add(matched_pid)
                        info = processes[matched_pid]
                        pid = matched_pid
                        started = _text(info["start"])
                        elapsed = _text(info["etime"])
                        stoppable = True
                        mapping[task_id] = {"pid": matched_pid, "start": info["start"], "label": label}
                if kind == "command" and pid is None:
                    if not raw.get("background"):
                        # Drop phantom non-background command tasks that missed PostToolUse and have no live OS process.
                        if self.provider != "agy":
                            continue
                        if not raw.get("logFile") and age > 30.0:
                            continue
                    # Drop stale orphaned/dead command tasks (including background commands from prior runs)
                    # that have no live OS process and whose log has stopped updating.
                    if age > 60.0:
                        log_path = raw.get("logFile") or ""
                        log_active = False
                        if log_path and os.path.isabs(log_path):
                            try:
                                log_active = (now - os.path.getmtime(log_path)) <= 60.0
                            except OSError:
                                log_active = False
                        if not log_active:
                            continue
                if kind == "schedule":
                    if raw.get("cron"):
                        detail = "cron"
                    else:
                        dur = raw.get("durationSeconds")
                        if not raw.get("isDaemon") and isinstance(dur, (int, float)) and dur > 0 and age > float(dur) + 15.0:
                            continue
                        if isinstance(dur, (int, float)) and dur > 0:
                            rem = max(0, int(round(float(dur) - age)))
                            if rem < 60:
                                detail = f"timer {rem}s"
                            elif rem < 3600:
                                detail = f"timer {rem // 60}m{rem % 60:02d}s"
                            else:
                                detail = f"timer {rem // 3600}h{(rem % 3600) // 60:02d}m"
                        else:
                            detail = "timer"
                elif kind == "workflow":
                    detail = "workflow"
                else:
                    detail = elapsed
                entry = {
                    "id": task_id,
                    "label": label,
                    "command": _text(raw.get("command") or ""),
                    "cwd": _text(raw.get("cwd") or ""),
                    "logFile": _text(raw.get("logFile") or ""),
                    "taskId": _text(raw.get("taskId") or ""),
                    "subagentId": "",
                    "cron": _text(raw.get("cron") or ""),
                    "durationSeconds": raw.get("durationSeconds"),
                    "pid": pid,
                    "started": started,
                    "startedAt": started_at,
                    "elapsed": elapsed,
                    "detail": detail,
                    "state": "running",
                    "kind": kind,
                    "stoppable": stoppable,
                    "transcriptPath": transcript_path,
                }
                tasks.append(entry)

        fallback_pairs = [
            (top_pid, display_pid) for top_pid, display_pid in direct
            if self.provider == "agy" and display_pid not in claimed and processes[top_pid]["elapsed"] >= 2
        ]
        if fallback_pairs:
            inspect_pids = sorted({pid for pair in fallback_pairs for pid in pair})
            cwds = {}
            try:
                if self._can_use_process_cache():
                    cwds = self._cached_cwds(inspect_pids, processes)
                else:
                    cwd_text = self._lsof(inspect_pids, "-d", "cwd", "-Fpfn")
                    current_pid = None
                    for line in cwd_text.splitlines():
                        if line.startswith("p") and line[1:].isdigit():
                            current_pid = int(line[1:])
                        elif line.startswith("n") and current_pid is not None:
                            cwds[current_pid] = line[1:]
            except (OSError, ProjectError):
                pass
            seen = set()
            for top_pid, display_pid in fallback_pairs:
                if display_pid in seen:
                    continue
                seen.add(display_pid)
                info = processes[display_pid]
                cwd = cwds.get(display_pid) or cwds.get(top_pid) or ""
                task_id = "proc-" + _identity(str(display_pid), info["start"])
                label = self._task_label(info["command"], info["args"])
                entry = {
                    "id": task_id,
                    "label": label,
                    "command": _text(info["args"]),
                    "cwd": _text(cwd),
                    "logFile": "",
                    "pid": display_pid,
                    "started": _text(info["start"]),
                    "elapsed": _text(info["etime"]),
                    "detail": _text(info["etime"]),
                    "state": "running",
                    "kind": "process",
                    "stoppable": True,
                }
                tasks.append(entry)
                mapping[task_id] = {"pid": display_pid, "start": info["start"], "label": label}

        tasks.sort(key=lambda item: (item["label"].lower(), item.get("pid") or 0, item["id"]))
        subagents.sort(key=lambda item: (item["state"] != "running", -float(item.get("startedAt") or 0), item["label"].lower(), item["id"]))
        with self._lock:
            self._agent_task_map = mapping
            self._agent_tasks_by_id = {item["id"]: dict(item) for item in (*tasks, *subagents)}
            self._subagent_transcript_paths = subagent_watch[:8]
            active_logs = {item["logFile"] for item in subagents if item.get("logFile")}
            if len(self._subagent_parse_cache) > 16:
                self._subagent_parse_cache = {
                    k: v for k, v in self._subagent_parse_cache.items() if k in active_logs
                }
        return tasks, subagents, []

    def _agent_tasks(self):
        tasks, _, errors = self._agent_observations()
        return tasks, errors

    def open_agent_task(self, id):
        """Retain a live AGY task descriptor for the floating details and log preview."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            task = self._agent_tasks_by_id.get(id)
            if not task:
                raise ProjectError("任务已停止，请刷新")
            return dict(task)

    def _read_user_file_tail(self, path, cached=None, limit=None):
        max_bytes = self.TASK_TAIL_LIMIT if limit is None else limit
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ProjectError("任务日志不是当前用户的普通文件")
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if cached and cached[0] == stamp:
                return stamp, cached[1], cached[2]
            offset = max(0, info.st_size - max_bytes)
            if offset:
                stream.seek(offset)
            raw = stream.read(max_bytes)
        if offset:
            newline = raw.find(b"\n")
            if newline >= 0:
                offset += newline + 1
                raw = raw[newline + 1:]
        return stamp, raw.decode("utf-8", "replace"), offset

    def _resolve_subagent_log_path(self, raw_log, subagent_id, hook_state):
        resolved = agy_tasks.compact_transcript_path(raw_log or "")
        if resolved and os.path.isabs(resolved) and os.path.exists(resolved):
            return resolved
        if subagent_id and isinstance(hook_state, dict):
            fallback = ""
            if self.provider == "agy" and hook_state.get("artifactDir"):
                fallback = agy_tasks._subagent_transcript_for(hook_state["artifactDir"], subagent_id)
            else:
                hook_provider = agent_hooks.normalize_provider(self.provider)
                if hook_provider == "claude":
                    fallback = agent_hooks._derive_claude_subagent_transcript(
                        hook_state.get("transcriptPath") or "", subagent_id,
                    )
                elif hook_provider == "codex":
                    fallback = agent_hooks._find_codex_rollout(
                        subagent_id, parent_transcript=hook_state.get("transcriptPath") or "",
                    )
            if fallback:
                return fallback
        return resolved

    def _parse_subagent_progress(self, log_file, *, parent_conv_id="", fallback_prompt="", fallback_model="", hook_task=None, detail=False):
        resolved = agy_tasks.compact_transcript_path(log_file)
        if not resolved or not os.path.isabs(resolved) or not os.path.exists(resolved):
            if self.provider == "agy":
                return agy_tasks.parse_subagent_transcript(
                    "", parent_conv_id=parent_conv_id, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail,
                ), 0, False
            return agent_hooks.parse_transcript(
                "", provider=self.provider, fallback_prompt=fallback_prompt, fallback_model=fallback_model, hook_task=hook_task, detail=detail,
            ), 0, False
        try:
            cache_slot = (resolved, bool(detail))
            with self._lock:
                cached_entry = self._subagent_parse_cache.get(cache_slot)
            cached_tail = (cached_entry[0], cached_entry[1], cached_entry[2]) if cached_entry else None
            limit = agy_tasks.DETAIL_TRANSCRIPT_BYTES if detail else agy_tasks.SUBAGENT_TRANSCRIPT_BYTES
            stamp, raw_text, offset = self._read_user_file_tail(
                resolved, cached=cached_tail, limit=limit,
            )
            full_stamp = ()
            if detail and self.provider == "agy":
                full_path = agy_tasks.full_transcript_path(resolved)
                if full_path:
                    try:
                        fstat = os.stat(full_path)
                        full_stamp = (fstat.st_mtime_ns, fstat.st_size)
                    except OSError:
                        full_stamp = ()
            hook_sig = (
                len((hook_task or {}).get("events") or ()),
                len((hook_task or {}).get("steps") or ()),
                (hook_task or {}).get("lastActiveAt"),
            ) if self.provider != "agy" else ()
            cache_key = (self.provider, bool(detail), parent_conv_id, fallback_prompt, fallback_model, hook_sig, full_stamp)
            if cached_entry and cached_entry[0] == stamp and cached_entry[3] == cache_key:
                return cached_entry[4], offset, offset > 0
            if self.provider == "agy":
                effective_text = agy_tasks.hydrate_subagent_transcript(resolved, raw_text) if detail else raw_text
                parsed = agy_tasks.parse_subagent_transcript(
                    effective_text,
                    parent_conv_id=parent_conv_id,
                    fallback_prompt=fallback_prompt,
                    fallback_model=fallback_model,
                    detail=detail,
                )
            else:
                parsed = agent_hooks.parse_transcript(
                    raw_text,
                    provider=self.provider,
                    fallback_prompt=fallback_prompt,
                    fallback_model=fallback_model,
                    hook_task=hook_task,
                    detail=detail,
                )
            with self._lock:
                self._subagent_parse_cache[cache_slot] = (stamp, raw_text, offset, cache_key, parsed)
            return parsed, offset, offset > 0
        except (OSError, ProjectError):
            if self.provider == "agy":
                return agy_tasks.parse_subagent_transcript(
                    "", parent_conv_id=parent_conv_id, fallback_prompt=fallback_prompt, fallback_model=fallback_model, detail=detail,
                ), 0, False
            return agent_hooks.parse_transcript(
                "", provider=self.provider, fallback_prompt=fallback_prompt, fallback_model=fallback_model, hook_task=hook_task, detail=detail,
            ), 0, False

    @staticmethod
    def _format_subagent_log(raw_text):
        return agy_tasks.parse_subagent_transcript(raw_text)["text"]

    def agent_task_snapshot(self, task):
        """Read live status and bounded log/transcript tail for an AGY task."""
        task_id = task["id"]
        kind = task.get("kind") or "command"
        state = task.get("state") or "running"
        exit_code = None
        pid = task.get("pid")
        started = task.get("started") or ""
        elapsed = task.get("elapsed") or ""
        log_file = task.get("logFile") or ""
        stoppable = bool(task.get("stoppable"))
        subagent_id = task.get("subagentId") or ""
        model = task.get("model") or ""
        parent_conv_id = task.get("parentConversationId") or ""

        hook_state = self._load_agy_hook_state()
        matched = None
        if hook_state and kind != "process":
            parent_conv_id = hook_state.get("conversationId") or hook_state.get("sessionId") or parent_conv_id
            matched = next((item for item in hook_state.get("tasks", {}).values()
                            if isinstance(item, dict) and item.get("id") == task_id), None)
            if matched:
                state = matched.get("state") or "running"
                exit_code = matched.get("exitCode")
                if matched.get("subagentId"):
                    subagent_id = _text(matched["subagentId"])
                    task["subagentId"] = subagent_id
                if matched.get("model") and not model:
                    model = _text(matched["model"])
                    task["model"] = model
                if matched.get("logFile"):
                    log_file = _text(matched["logFile"])
                    task["logFile"] = log_file
                elif kind == "subagent" and subagent_id and hook_state.get("artifactDir") and self.provider == "agy":
                    log_file = _text(agy_tasks._subagent_transcript_for(hook_state["artifactDir"], subagent_id))
                    task["logFile"] = log_file
                if matched.get("startedAt"):
                    end_at = float(matched.get("finishedAt") or time.time()) if state != "running" else time.time()
                    elapsed = self._format_elapsed(end_at - float(matched["startedAt"]))
            else:
                state = "done"

        if kind == "subagent":
            resolved_log = self._resolve_subagent_log_path(log_file, subagent_id, hook_state)
            parsed, offset, truncated = self._parse_subagent_progress(
                resolved_log,
                parent_conv_id=parent_conv_id,
                fallback_prompt=task.get("command") or "",
                fallback_model=model,
                hook_task=matched or task,
                detail=True,
            )
            return {
                "id": _text(task_id),
                "label": _text(task.get("label") or task_id),
                "kind": "subagent",
                "subagentId": _text(subagent_id),
                "typeName": _text(task.get("typeName") or ""),
                "model": _text(parsed["model"] or model),
                "command": _text(parsed["prompt"] or task.get("command") or ""),
                "cwd": _text(task.get("cwd") or ""),
                "logFile": _text(resolved_log),
                "pid": None,
                "started": _text(started),
                "elapsed": _text(elapsed),
                "lastUpdated": _text(parsed["lastUpdated"]),
                "state": _text(state),
                "exitCode": exit_code,
                "stoppable": False,
                "steps": parsed["steps"],
                "stepsDone": parsed["stepsDone"],
                "stepsTotal": parsed["stepsTotal"],
                "turnCount": parsed["turnCount"],
                "toolCount": parsed["toolCount"],
                "tokens": _text(parsed["tokens"]),
                "currentActivity": _text(parsed["currentActivity"]),
                "activeTasks": parsed["activeTasks"],
                "events": parsed["events"],
                "text": _text(parsed["text"]),
                "offset": offset,
                "truncated": truncated,
            }

        if pid is not None:
            with self._lock:
                record = self._agent_task_map.get(task_id)
            try:
                processes = self._detailed_processes()
                info = processes.get(pid)
                expected_start = record["start"] if record else started
                if info and info["uid"] == os.getuid() and (not expected_start or info["start"] == expected_start):
                    elapsed = _text(info["etime"])
                    stoppable = True
                else:
                    stoppable = False
                    if kind == "process":
                        state = "done"
            except (OSError, ProjectError):
                stoppable = False
        else:
            stoppable = False

        if state != "running":
            stoppable = False

        body = ""
        offset = 0
        truncated = False
        if log_file and os.path.isabs(log_file) and os.path.exists(log_file):
            try:
                stamp, raw_text, offset = self._read_user_file_tail(log_file, cached=task.get("_tail"))
                task["_tail"] = (stamp, raw_text, offset)
                truncated = offset > 0
                body = _text(raw_text)
            except (OSError, ProjectError) as error:
                body = f"[无法读取日志: {_text(error)}]"
        elif kind == "schedule":
            lines = []
            if task.get("cron"):
                lines.append(f"Schedule  cron {task['cron']}")
            elif task.get("durationSeconds") is not None:
                lines.append(f"Schedule  timer {task['durationSeconds']}s")
            if task.get("taskId"):
                lines.append(f"Task ID   {task['taskId']}")
            if task.get("command"):
                lines.append("")
                lines.append(task["command"])
            body = "\n".join(lines)
        elif kind == "process":
            body = "[OS 进程模式：无 AGY 日志文件，可按 x 停止进程]"

        return {
            "id": _text(task_id),
            "label": _text(task.get("label") or task_id),
            "kind": _text(kind),
            "command": _text(task.get("command") or ""),
            "cwd": _text(task.get("cwd") or ""),
            "logFile": _text(log_file),
            "pid": pid,
            "started": _text(started),
            "elapsed": _text(elapsed),
            "state": _text(state),
            "exitCode": exit_code,
            "stoppable": stoppable,
            "text": body,
            "offset": offset,
            "truncated": truncated,
        }

    def stop_task(self, id, force=False):
        """Stop either a background project script or a stoppable agent task."""
        with self._lock:
            is_script = isinstance(id, str) and id in self._script_runs
        if is_script:
            return self.stop_script_task(id, force=force)
        return self.stop_agent_task(id, force=force)

    def stop_agent_task(self, id, force=False):
        """Send SIGTERM/SIGKILL only after re-verifying exact UID, start time, and session ancestry."""
        with self._lock:
            if self._closed:
                raise ProjectError("项目观察已关闭")
            record = self._agent_task_map.get(id)
        if not record:
            raise ProjectError("任务已停止或无直接可终止的本地进程")
        pid, expected_start, label = record["pid"], record["start"], record["label"]
        processes = self._detailed_processes(use_cache=False)
        info = processes.get(pid)
        if not info or info["uid"] != os.getuid() or info["start"] != expected_start:
            raise ProjectError("任务进程已退出或身份已变化")
        if self._is_internal_agent_helper(info["command"], info["args"]):
            raise ProjectError("拒绝停止 Agent 本体或内部插件进程")
        descendants = self._descendants(processes, {self.omp_pid}) - {self.omp_pid}
        if pid not in descendants:
            raise ProjectError("该进程不属于当前 Agent 会话")
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.kill(pid, sig)
        except ProcessLookupError as error:
            raise ProjectError("任务已停止") from error
        except OSError as error:
            raise ProjectError("无法停止任务: " + _text(error)) from error
        verb = "已强制终止" if force else "已发送停止信号"
        return "%s %s · PID %d" % (verb, _text(label), pid)

    def _servers(self):
        rows, supervisor_error = self._supervisor_rows()
        errors = [supervisor_error] if supervisor_error else []
        use_cache = self._can_use_process_cache()
        processes = self._basic_processes() if use_cache else self._process_table(
            self._run(["ps", "-axo", "pid=,ppid=,lstart=,comm="], cwd=self._safe_cwd()).stdout
        )
        roots = {self.omp_pid}
        labels = {}
        for row in rows:
            if row["pid"] in processes:
                roots.add(row["pid"])
                for pid in self._descendants(processes, {row["pid"]}):
                    labels[pid] = row.get("name") or processes[pid]["command"]
        with self._lock:
            self._children = [child for child in self._children if child.poll() is None]
            child_pids = {child.pid for child in self._children}
            roots.update(child_pids)
        if use_cache and any(pid not in processes for pid in child_pids):
            _invalidate_process_caches()
            processes = self._basic_processes()
        roots.update(pid for pid, start in self._owned_pids.items()
                     if pid in processes and processes[pid]["start"] == start)
        candidates = sorted(self._descendants(processes, roots) - {self.omp_pid})
        candidates = [pid for pid in candidates if pid in processes and not self._is_agent_process(processes[pid])]
        owned, servers = {}, []
        if use_cache:
            if candidates:
                cwds = self._cached_cwds(candidates, processes)
                allowed = {pid for pid in candidates if pid in cwds and _within(cwds[pid], self.root)}
                for pid in allowed:
                    owned[pid] = processes[pid]["start"]
                if allowed:
                    listeners_by_pid = self._cached_tcp_listeners()
                    seen = set()
                    for pid in sorted(allowed):
                        for address in listeners_by_pid.get(pid, ()):
                            host, separator, port_text = address.rpartition(":")
                            if not separator or not port_text.isdigit():
                                raise ProjectError("lsof listener 地址无法解析: " + _text(address))
                            port = int(port_text)
                            if not 1 <= port <= 65535 or (pid, port, host) in seen:
                                continue
                            seen.add((pid, port, host))
                            url_host = "127.0.0.1" if host in ("*", "0.0.0.0") else host
                            if url_host in ("[::]", "::"):
                                url_host = "[::1]"
                            if ":" in url_host and not url_host.startswith("["):
                                url_host = "[" + url_host + "]"
                            servers.append({"id": "server-" + _identity(str(pid), processes[pid]["start"], host, str(port)),
                                            "label": _text(labels.get(pid) or os.path.basename(processes[pid]["command"])),
                                            "pid": pid, "port": port, "url": "http://%s:%d" % (url_host, port),
                                            "status": "listening"})
        else:
            for offset in range(0, len(candidates), 128):
                batch = candidates[offset:offset + 128]
                # cwd output is also field-oriented; spaces in paths stay intact.
                cwd_text = self._lsof(batch, "-d", "cwd", "-Fpfn")
                pid, allowed = None, set()
                for line in cwd_text.splitlines():
                    if line.startswith("p") and line[1:].isdigit():
                        pid = int(line[1:])
                    elif line.startswith("n") and pid is not None and _within(line[1:], self.root):
                        allowed.add(pid)
                for pid in allowed:
                    owned[pid] = processes[pid]["start"]
                if not allowed:
                    continue
                listeners = self._lsof(allowed, "-iTCP", "-sTCP:LISTEN", "-FpnT")
                pid = None
                seen = set()
                for line in listeners.splitlines():
                    if line.startswith("p") and line[1:].isdigit():
                        pid = int(line[1:])
                    elif line.startswith("n") and pid in allowed:
                        address = line[1:]
                        host, separator, port_text = address.rpartition(":")
                        if not separator or not port_text.isdigit():
                            raise ProjectError("lsof listener 地址无法解析: " + _text(address))
                        port = int(port_text)
                        if not 1 <= port <= 65535 or (pid, port, host) in seen:
                            continue
                        seen.add((pid, port, host))
                        # Use an actual local interface, not an invented external
                        # hostname; wildcard listeners are reachable via loopback.
                        url_host = "127.0.0.1" if host in ("*", "0.0.0.0") else host
                        if url_host in ("[::]", "::"):
                            url_host = "[::1]"
                        if ":" in url_host and not url_host.startswith("["):
                            url_host = "[" + url_host + "]"
                        servers.append({"id": "server-" + _identity(str(pid), processes[pid]["start"], host, str(port)),
                                        "label": _text(labels.get(pid) or os.path.basename(processes[pid]["command"])),
                                        "pid": pid, "port": port, "url": "http://%s:%d" % (url_host, port),
                                        "status": "listening"})
        self._owned_pids = owned
        return sorted(servers, key=lambda item: (item["port"], item["pid"], item["url"])), errors

    def agy_watch_paths(self):
        """Return AGY/agent hook state and active transcript paths."""
        paths = set()
        if self.hook_state_dir is not None:
            paths.add(self.hook_state_dir)
            for subdir in ("agy-tasks", "agent-tasks"):
                candidate_dir = self.hook_state_dir / subdir
                if candidate_dir.is_dir():
                    paths.add(candidate_dir)
        for hook_state in (self._agy_hook_state_path(), self._hook_pr_state_path()):
            if hook_state is not None:
                paths.update((hook_state.parent, hook_state))
                if not hook_state.parent.exists():
                    paths.add(hook_state.parent.parent)
        if self._agy_transcript_path and os.path.isabs(self._agy_transcript_path):
            tx = Path(agy_tasks.compact_transcript_path(self._agy_transcript_path))
            paths.add(tx)
            if tx.parent.is_dir():
                paths.add(tx.parent)
        with self._lock:
            sub_paths = list(self._subagent_transcript_paths)
        for sub_path in sub_paths:
            if sub_path and os.path.isabs(sub_path):
                candidate = Path(sub_path)
                paths.add(candidate)
                if candidate.parent.is_dir():
                    paths.add(candidate.parent)
        return paths

    @staticmethod
    def _remote_ref_watch_paths(remotes_dir):
        paths = set()
        if not remotes_dir.exists():
            return paths
        paths.add(remotes_dir)
        if remotes_dir.is_dir():
            try:
                subdirs = sorted(
                    (entry for entry in os.scandir(remotes_dir) if entry.is_dir(follow_symlinks=False)),
                    key=lambda entry: entry.name,
                )
                for entry in subdirs[:4]:
                    paths.add(Path(entry.path))
            except OSError:
                pass
        return paths

    @staticmethod
    def _extra_repo_watch_paths(repo_root):
        extra = set()
        try:
            root = Path(repo_root)
            dotgit = root / ".git"
            gitdir = dotgit
            if dotgit.is_file():
                with dotgit.open(encoding="utf-8", errors="surrogateescape") as stream:
                    pointer = stream.readline(4096)
                if pointer.startswith("gitdir: "):
                    gitdir = (root / pointer.removeprefix("gitdir: ").rstrip("\r\n")).resolve()
            if (gitdir / "HEAD").exists():
                extra.add(gitdir / "HEAD")
            extra.update(ProjectState._remote_ref_watch_paths(gitdir / "refs/remotes"))
            if (gitdir / "FETCH_HEAD").exists():
                extra.add(gitdir / "FETCH_HEAD")
            common_pointer = gitdir / "commondir"
            if common_pointer.is_file():
                with common_pointer.open(encoding="utf-8", errors="surrogateescape") as stream:
                    common = (gitdir / stream.readline(4096).strip()).resolve()
                extra.update(ProjectState._remote_ref_watch_paths(common / "refs/remotes"))
                if (common / "FETCH_HEAD").exists():
                    extra.add(common / "FETCH_HEAD")
        except (OSError, ValueError):
            pass
        return extra

    def watch_paths(self):
        """Watch checkout roots, common Git metadata and known changed files."""
        root = Path(self.root)
        dotgit = root / ".git"
        paths = {root, Path(self.cwd), dotgit, self.config.parent, self.config}
        paths.update(self.agy_watch_paths())
        gitdir = dotgit
        try:
            if dotgit.is_file():
                with dotgit.open(encoding="utf-8", errors="surrogateescape") as stream:
                    pointer = stream.readline(4096)
                if pointer.startswith("gitdir: "):
                    gitdir = (root / pointer.removeprefix("gitdir: ").rstrip("\r\n")).resolve()
            paths.update((gitdir, gitdir / "HEAD", gitdir / "index", gitdir / "refs", gitdir / "refs/heads"))
            paths.update(self._remote_ref_watch_paths(gitdir / "refs/remotes"))
            if (gitdir / "FETCH_HEAD").exists():
                paths.add(gitdir / "FETCH_HEAD")
            common_pointer = gitdir / "commondir"
            if common_pointer.is_file():
                with common_pointer.open(encoding="utf-8", errors="surrogateescape") as stream:
                    common = (gitdir / stream.readline(4096).strip()).resolve()
                paths.update((common, common / "packed-refs", common / "refs", common / "refs/heads"))
                paths.update(self._remote_ref_watch_paths(common / "refs/remotes"))
                if (common / "FETCH_HEAD").exists():
                    paths.add(common / "FETCH_HEAD")
            checkout = self._checkout_git
            if checkout is not None and checkout.value is not None:
                for entry in checkout.value[2]["entries"][:128]:
                    candidate = root / entry["path"]
                    if _within(candidate, self.root):
                        paths.add(candidate)
                        if _within(candidate.parent, self.root):
                            paths.add(candidate.parent)
            # Watch bounded top-level & second-level source directories so manual edits
            # in subdirectories also wake kqueue without waiting for periodic refresh.
            dir_budget = 96
            watched_dirs = 0
            try:
                with os.scandir(root) as top_entries:
                    first_level = sorted(
                        (e for e in top_entries if not e.name.startswith(".") and e.name not in _SKIP_WATCH_DIRS),
                        key=lambda e: e.name,
                    )
                for entry in first_level:
                    if watched_dirs >= dir_budget:
                        break
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    sub = Path(entry.path)
                    paths.add(sub)
                    watched_dirs += 1
                    try:
                        with os.scandir(sub) as sub_entries:
                            second_level = sorted(
                                (c for c in sub_entries if not c.name.startswith(".") and c.name not in _SKIP_WATCH_DIRS),
                                key=lambda c: c.name,
                            )
                        for child in second_level[:8]:
                            if watched_dirs >= dir_budget:
                                break
                            try:
                                if child.is_dir(follow_symlinks=False):
                                    paths.add(Path(child.path))
                                    watched_dirs += 1
                            except OSError:
                                continue
                    except OSError:
                        continue
            except OSError:
                pass
        except (OSError, ValueError):
            pass  # Deleted or moved checkout: the next full observation reconciles it.
        return paths

    def checkout_events(self):
        events = PathEvents()
        events.sync(self.watch_paths())
        return events

    def invalidate_git(self):
        if self._checkout_git is not None:
            self._checkout_git.dirty_at = time.monotonic()

    def _git_summary(self, history_limit):
        key = (self.root, self._env["XDG_CONFIG_HOME"], self._env.get("PATH"),
               tuple(sorted((k, v) for k, v in self._env.items() if k.startswith("GIT_"))), history_limit)
        with _git_cache_guard:
            cache = _git_cache.get(key)
            if cache is None:
                _git_cache[key] = cache = CheckoutGit()
            self._checkout_git = cache
        with cache.lock:
            now = time.monotonic()
            if cache.checked_at >= cache.dirty_at and now < cache.expires_at:
                return cache.value
            branch = self._git("symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
            name = _text(branch.stdout.decode("utf-8", "replace").strip()) if branch.returncode == 0 else "detached"
            head, changes, errors = self._changes()
            history = self._history(history_limit)
            cache.value = name, head, changes, errors, history
            cache.checked_at, cache.expires_at = now, time.monotonic() + 1
            return cache.value

    def refresh(self, preferred_editor="auto", history_limit=None, show_merged_prs=False):
        if history_limit not in self.HISTORY_CHOICES:
            history_limit = self.HISTORY_LIMIT
        with self._lock:
            cwd_ok = self._reconcile_cwd()
        snapshot = {"host": _text(socket.gethostname()), "cwd": _text(self.cwd), "root": _text(self.root if cwd_ok else self.cwd),
                    "git": False, "branch": "", "head": "",
                    "changes": {"added": 0, "removed": 0, "files": 0, "staged": 0,
                                "reference": "HEAD", "entries": []}, "history": [], "scripts": [], "servers": [],
                    "agentTasks": [], "subagents": []}
        errors = []
        if cwd_ok:
            try:
                snapshot["git"] = self._repository()
                snapshot["root"] = _text(self.root)
                if snapshot["git"]:
                    snapshot["branch"], snapshot["head"], snapshot["changes"], git_errors, snapshot["history"] = self._git_summary(history_limit)
                    errors.extend(git_errors)
                    if not snapshot["changes"]["headExists"]:
                        errors.append("HEAD 尚不存在；Changes 相对空树")
            except (OSError, ValueError, ProjectError) as error:
                errors.append("Git: " + _text(error))
                snapshot["changes"]["incomplete"] = True
        else:
            snapshot["cwdMissing"] = True
            errors.append("工作目录不存在: " + _text(self.cwd))
        prs = self._pr.cached_summaries(include_merged=show_merged_prs)
        if prs:
            snapshot["prs"] = prs
            snapshot["pr"] = prs[0]
        if cwd_ok:
            commands = self.script_snapshot()
            errors.extend(commands["errors"])
            snapshot["scripts"] = commands["scripts"]
            snapshot["scriptProject"] = commands["project"]
        else:
            with self._lock:
                self._scripts = {}
            snapshot["scripts"] = []
            snapshot["scriptProject"] = {"key": self.project_key, "root": self.root,
                                         "config": str(self.config), "revision": 0}
        snapshot["editor"] = self.editor_info(preferred_editor)
        snapshot["editors"] = self.editors_info()
        try:
            snapshot["servers"], server_errors = self._servers()
            errors.extend(server_errors)
        except (OSError, ValueError, ProjectError) as error:
            errors.append("Servers: " + _text(error))
        try:
            snapshot["agentTasks"], snapshot["subagents"], task_errors = self._agent_observations()
            errors.extend(task_errors)
        except (OSError, ValueError, ProjectError) as error:
            errors.append("Tasks: " + _text(error))
        if errors:
            snapshot["error"] = "; ".join(dict.fromkeys(errors))
        return snapshot

    def pr_targets(self, git_ok=False, branch=""):
        session_token, tracked_repos, tracked_prs, repo_modes, wake_at = self._load_hook_pr_state()
        return {
            "session_token": session_token,
            "pr_urls": tracked_prs,
            "probe_repos": tracked_repos,
            "repo_modes": repo_modes,
            "wake_at": wake_at,
            "workspace_cwd": self.cwd,
        }

    def has_pr_targets(self, git_ok=False, branch=""):
        _, tracked_repos, tracked_prs, _, _ = self._load_hook_pr_state()
        return bool(self._pr.cached_summaries() or tracked_prs or tracked_repos)

    def consume_pr_wake(self):
        session_token, tracked_repos, tracked_prs, _, wake_at = self._load_hook_pr_state()
        repos_t = tuple(tracked_repos)
        prs_t = tuple(tracked_prs)
        sig = (session_token, repos_t, prs_t, wake_at)
        action = None
        with self._pr_lock:
            prev_session, prev_repos, prev_prs, prev_wake = self._last_pr_hook_sig
            if sig == self._last_pr_hook_sig:
                return False
            self._last_pr_hook_sig = sig
            self._last_pr_wake_at = wake_at
            is_empty = not repos_t and not prs_t and wake_at == 0.0
            was_non_empty = bool(prev_repos or prev_prs or prev_wake > 0.0)
            if is_empty and was_non_empty:
                action = "reset"
            elif (wake_at > prev_wake) or ((repos_t != prev_repos or prs_t != prev_prs) and (repos_t or prs_t)):
                action = "wake"
        if action == "reset":
            self._pr.reset()
            return True
        if action == "wake":
            self._pr.reset_backoff()
            return True
        return False

    def poll_pull_request(self, branch="", head="", *, git_ok=False, active_key=None, include_details=False, force=False, include_merged=False):
        try:
            targets = self.pr_targets(git_ok, branch)
            self._pr.fetch_all(
                targets,
                self._env,
                active_key=active_key,
                include_details=include_details,
                force=force,
                include_merged=include_merged,
            )
            return self._pr.cached_detail_by_key(active_key or (branch if branch else None), include_merged=include_merged)
        except pull_request.PullRequestError as error:
            raise ProjectError(str(error)) from error

    def reset_pull_request_backoff(self):
        self._pr.reset_backoff()

    def cached_pull_request_detail(self, branch_or_key=None, include_merged=False):
        return self._pr.cached_detail_by_key(branch_or_key, include_merged=include_merged)

    def cached_pull_request_summaries(self, include_merged=False):
        return self._pr.cached_summaries(include_merged=include_merged)

    def pull_request_poll_interval(self, branch=None, detail_open=False):
        return self._pr.poll_interval(branch, detail_open=detail_open)

    def resolve_pull_request_url(self, branch_or_key, request):
        try:
            return self._pr.resolve_url(branch_or_key, request)
        except pull_request.PullRequestError as error:
            raise ProjectError(str(error)) from error

    def build_pull_request_prompt(self, branch_or_key, request):
        try:
            return self._pr.build_prompt(branch_or_key, request, workspace_cwd=self.cwd)
        except pull_request.PullRequestError as error:
            raise ProjectError(str(error)) from error

    def close(self):
        with self._lock:
            self._closed = True
            self._scripts = {}
            # poll reaps finished children only. Live services keep their session,
            # inherited log descriptor and user-owned lifetime after UI exit.
            for child in self._children:
                child.poll()
