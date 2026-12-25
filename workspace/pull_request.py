"""Read-only GitHub Pull Request observation via the `gh` CLI.

All network calls are isolated here and run off the main project refresh path.
PR observation uses session-scoped bound PRs with throttled backoff polling.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from urllib.parse import urlparse


PR_VIEW_FIELDS = (
    "number,title,state,isDraft,url,headRefName,baseRefName,headRefOid,"
    "author,mergeable,mergeStateStatus,reviewDecision,reviewRequests,"
    "latestReviews,reviews,comments,statusCheckRollup,additions,deletions,"
    "changedFiles,body,createdAt,updatedAt,mergedAt,closedAt,labels"
)

GRAPHQL_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          startLine
          originalLine
          originalStartLine
          comments(first: 20) {
            nodes {
              id
              author { login }
              body
              createdAt
              diffHunk
              url
            }
          }
        }
      }
    }
  }
}
""".strip()

BODY_BYTE_LIMIT = 32 * 1024
COMMENT_BYTE_LIMIT = 8 * 1024
DIFF_HUNK_BYTE_LIMIT = 4 * 1024
DETAIL_BYTE_LIMIT = 220 * 1024
MAX_CHECKS = 120
MAX_THREADS = 80
MAX_CONVERSATION = 100
REMOTE_NEGATIVE_TTL = 60.0
GH_TIMEOUT = 8

_CHECK_SORT_ORDER = {"fail": 0, "pending": 1, "pass": 2, "skipped": 3}
_NO_PR_MARKERS = (
    "no pull requests found",
    "no pull request found",
    "could not find pull request",
)
_CHILD_SKIP_BRANCHES = frozenset(("", "detached", "main", "master", "develop", "trunk"))
_SCP_REMOTE_RE = re.compile(r"^(?:[^@/\s]+@)?([A-Za-z0-9.-]+):([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")


class PullRequestError(RuntimeError):
    pass


def _text(value):
    """PR metadata is untrusted terminal text."""
    return "".join(c if c in "\n\t" or not unicodedata.category(c).startswith("C") else "\ufffd"
                   for c in str(value))


def _truncate_bytes(value, limit, suffix="\n… [truncated]"):
    raw = value.encode("utf-8", "replace")
    if len(raw) <= limit:
        return value
    suffix_bytes = suffix.encode("utf-8")
    keep = max(0, limit - len(suffix_bytes))
    trimmed = raw[:keep].decode("utf-8", "ignore")
    return trimmed + suffix


def _author_login(author):
    if isinstance(author, dict):
        login = author.get("login") or author.get("name") or ""
        return _text(login) if login else "ghost"
    if isinstance(author, str) and author:
        return _text(author)
    return "ghost"


def _parse_pr_url(url):
    parsed = urlparse(str(url or ""))
    hostname = parsed.hostname or ""
    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) >= 4 and segments[-2] == "pull" and segments[-1].isdigit():
        return hostname, segments[-4], segments[-3], int(segments[-1])
    return hostname, "", "", None


def _pr_key(hostname, owner, repo, number):
    host = (hostname or "").lower()
    if owner and repo:
        if host and host != "github.com":
            return f"{host}/{owner}/{repo}#{number}"
        return f"{owner}/{repo}#{number}"
    if repo:
        return f"{repo}#{number}"
    return f"pr#{number}"


def _parse_git_remote_url(url):
    raw = str(url or "").strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        parts = [seg for seg in (parsed.path or "").split("/") if seg]
        if host and len(parts) >= 2:
            owner = parts[-2].lower()
            repo = parts[-1]
            if repo.endswith(".git") and len(repo) > 4:
                repo = repo[:-4]
            return host, owner, repo.lower()
        return None
    m = _SCP_REMOTE_RE.match(raw)
    if m:
        return m.group(1).lower(), m.group(2).lower(), m.group(3).lower()
    return None


def _real_path(path):
    if not isinstance(path, str) or not path:
        return ""
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _normalize_state(raw_state, is_draft):
    state = str(raw_state or "").upper()
    if state == "OPEN":
        return "draft" if is_draft else "open"
    if state == "MERGED":
        return "merged"
    if state == "CLOSED":
        return "closed"
    return state.lower() or "open"


def _parse_checks(rollup):
    items = []
    for raw in rollup or []:
        if not isinstance(raw, dict):
            continue
        typename = str(raw.get("__typename") or "")
        is_status_context = typename == "StatusContext" or ("context" in raw and "name" not in raw)
        if is_status_context:
            name = _text(raw.get("context") or "Status")
            workflow = ""
            url = _text(raw.get("targetUrl") or "")
            description = _text(raw.get("description") or "")
            sc_state = str(raw.get("state") or "").upper()
            if sc_state == "SUCCESS":
                state, status_text = "pass", "Passed"
            elif sc_state in ("FAILURE", "ERROR"):
                state = "fail"
                status_text = "Failure" if sc_state == "FAILURE" else "Error"
            else:
                state = "pending"
                status_text = sc_state.replace("_", " ").title() if sc_state else "Pending"
        else:
            name = _text(raw.get("name") or "Check")
            workflow = _text(raw.get("workflowName") or "")
            url = _text(raw.get("detailsUrl") or "")
            description = _text(raw.get("title") or raw.get("description") or "")
            status = str(raw.get("status") or "").upper()
            conclusion = str(raw.get("conclusion") or "").upper()
            if status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or (not conclusion and status != "COMPLETED"):
                state = "pending"
                status_text = status.replace("_", " ").title() if status else "Pending"
            elif conclusion == "SUCCESS":
                state, status_text = "pass", "Passed"
            elif conclusion in ("SKIPPED", "NEUTRAL"):
                state = "skipped"
                status_text = "Skipped" if conclusion == "SKIPPED" else "Neutral"
            elif conclusion in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"):
                state = "fail"
                status_text = conclusion.replace("_", " ").title()
            else:
                state = "pending"
                label = conclusion or status
                status_text = label.replace("_", " ").title() if label else "Pending"
        items.append({
            "name": name,
            "workflow": workflow,
            "state": state,
            "statusText": status_text,
            "description": _truncate_bytes(description, 512),
            "url": url,
        })
    items.sort(key=lambda item: (_CHECK_SORT_ORDER.get(item["state"], 9), item["name"].lower(), item["workflow"].lower()))
    total = len(items)
    passed = sum(1 for item in items if item["state"] == "pass")
    failed = sum(1 for item in items if item["state"] == "fail")
    pending = sum(1 for item in items if item["state"] == "pending")
    skipped = sum(1 for item in items if item["state"] == "skipped")
    if total == 0:
        agg_state = "none"
    elif failed > 0:
        agg_state = "failing"
    elif pending > 0:
        agg_state = "pending"
    else:
        agg_state = "passing"
    summary = {
        "state": agg_state,
        "total": total,
        "passed": passed,
        "failed": failed,
        "pending": pending,
        "skipped": skipped,
    }
    bounded = []
    for idx, item in enumerate(items[:MAX_CHECKS]):
        bounded.append(dict(item, id=f"check-{idx}"))
    return summary, bounded


def _parse_reviewers(latest_reviews, review_requests):
    by_login = {}
    for review in latest_reviews or []:
        if not isinstance(review, dict):
            continue
        author = review.get("author")
        login = _author_login(author) if author else ""
        if not login:
            continue
        state = str(review.get("state") or "COMMENTED").upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "PENDING"):
            state = "COMMENTED"
        by_login[login] = state
    for req in review_requests or []:
        if not isinstance(req, dict):
            continue
        login = req.get("login") or req.get("name") or req.get("slug") or ""
        if login:
            by_login[_text(login)] = "PENDING"
    return [{"login": login, "state": state} for login, state in by_login.items()]


def _parse_conversation(comments, reviews):
    items = []
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        items.append({
            "kind": "comment",
            "author": _author_login(comment.get("author")),
            "time": _text(comment.get("createdAt") or ""),
            "stateLabel": "Comment",
            "body": _truncate_bytes(_text(comment.get("body") or ""), COMMENT_BYTE_LIMIT),
            "url": _text(comment.get("url") or ""),
        })
    for review in reviews or []:
        if not isinstance(review, dict):
            continue
        state = str(review.get("state") or "").upper()
        body = _truncate_bytes(_text(review.get("body") or ""), COMMENT_BYTE_LIMIT)
        if state == "APPROVED":
            kind, state_label = "review_approved", "Approved"
        elif state == "CHANGES_REQUESTED":
            kind, state_label = "review_changes_requested", "Changes requested"
        else:
            if not body.strip():
                continue
            kind, state_label = "review_commented", "Reviewed"
        items.append({
            "kind": kind,
            "author": _author_login(review.get("author")),
            "time": _text(review.get("submittedAt") or review.get("createdAt") or ""),
            "stateLabel": state_label,
            "body": body,
            "url": _text(review.get("url") or ""),
        })
    items.sort(key=lambda item: item["time"])
    bounded = []
    for idx, item in enumerate(items[:MAX_CONVERSATION]):
        bounded.append(dict(item, id=f"conv-{idx}"))
    return bounded


def _normalize_line(value):
    return value if type(value) is int and value > 0 else None


def _sort_threads(threads):
    threads.sort(key=lambda item: (
        bool(item["isResolved"]),
        (item["path"] or "").lower(),
        item["line"] if isinstance(item["line"], int) else 10**9,
        item["id"],
    ))
    return threads[:MAX_THREADS]


def _parse_graphql_threads(payload, pr_url):
    nodes = (
        (((payload or {}).get("data") or {})
         .get("repository") or {})
        .get("pullRequest") or {}
    ).get("reviewThreads", {}).get("nodes") or []
    threads = []
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        raw_comments = (node.get("comments") or {}).get("nodes") or []
        comments = []
        diff_hunk = ""
        thread_url = ""
        for c_idx, comment in enumerate(raw_comments):
            if not isinstance(comment, dict):
                continue
            if not diff_hunk and comment.get("diffHunk"):
                diff_hunk = _truncate_bytes(_text(comment["diffHunk"]), DIFF_HUNK_BYTE_LIMIT)
            if not thread_url and comment.get("url"):
                thread_url = _text(comment["url"])
            comments.append({
                "id": _text(comment.get("id") or f"tc-{idx}-{c_idx}"),
                "author": _author_login(comment.get("author")),
                "time": _text(comment.get("createdAt") or ""),
                "body": _truncate_bytes(_text(comment.get("body") or ""), COMMENT_BYTE_LIMIT),
                "url": _text(comment.get("url") or ""),
            })
        line = _normalize_line(node.get("line")) or _normalize_line(node.get("originalLine"))
        start_line = _normalize_line(node.get("startLine")) or _normalize_line(node.get("originalStartLine"))
        threads.append({
            "id": _text(node.get("id") or f"thread-{idx}"),
            "path": _text(node.get("path") or ""),
            "line": line,
            "startLine": start_line,
            "isResolved": bool(node.get("isResolved")),
            "isOutdated": bool(node.get("isOutdated")),
            "diffHunk": diff_hunk,
            "url": thread_url or _text(pr_url),
            "comments": comments,
        })
    return _sort_threads(threads)


def _parse_rest_threads(raw_comments, pr_url):
    if not isinstance(raw_comments, list):
        return []
    groups = {}
    order = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        root_id = item.get("in_reply_to_id") or item.get("id")
        if root_id is None:
            continue
        key = str(root_id)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)
    threads = []
    for idx, key in enumerate(order):
        group = groups[key]
        first = group[0]
        comments = []
        for c_idx, comment in enumerate(group):
            user = comment.get("user")
            comments.append({
                "id": _text(comment.get("id") or f"rc-{idx}-{c_idx}"),
                "author": _author_login(user),
                "time": _text(comment.get("created_at") or ""),
                "body": _truncate_bytes(_text(comment.get("body") or ""), COMMENT_BYTE_LIMIT),
                "url": _text(comment.get("html_url") or ""),
            })
        line = _normalize_line(first.get("line")) or _normalize_line(first.get("original_line"))
        start_line = _normalize_line(first.get("start_line")) or _normalize_line(first.get("original_start_line"))
        is_outdated = first.get("position") is None and first.get("line") is None
        threads.append({
            "id": _text(f"rest-{key}"),
            "path": _text(first.get("path") or ""),
            "line": line,
            "startLine": start_line,
            "isResolved": False,
            "isOutdated": bool(is_outdated),
            "diffHunk": _truncate_bytes(_text(first.get("diff_hunk") or ""), DIFF_HUNK_BYTE_LIMIT),
            "url": _text(first.get("html_url") or pr_url),
            "comments": comments,
        })
    return _sort_threads(threads)


def _bound_detail_size(detail):
    """Ensure the serialized PR detail stays well under 256 KiB."""
    def encoded_len():
        return len(json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if encoded_len() <= DETAIL_BYTE_LIMIT:
        return detail
    detail["body"] = _truncate_bytes(detail.get("body", ""), 8 * 1024)
    if encoded_len() <= DETAIL_BYTE_LIMIT:
        return detail
    for thread in detail.get("threads", []):
        thread["diffHunk"] = _truncate_bytes(thread.get("diffHunk", ""), 1024)
        for comment in thread.get("comments", []):
            comment["body"] = _truncate_bytes(comment.get("body", ""), 2048)
    for item in detail.get("conversation", []):
        item["body"] = _truncate_bytes(item.get("body", ""), 2048)
    if encoded_len() <= DETAIL_BYTE_LIMIT:
        return detail
    detail["threads"] = detail.get("threads", [])[:30]
    detail["conversation"] = detail.get("conversation", [])[:30]
    detail["checkItems"] = detail.get("checkItems", [])[:50]
    return detail


def _validate_https_url(url):
    if not isinstance(url, str) or not url:
        raise PullRequestError("Pull request URL is unavailable")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise PullRequestError("Pull request URL contains invalid characters")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise PullRequestError("Pull request URL must use https")
    return url


def _snippet(body, limit=220):
    cleaned = " ".join(str(body or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit - 1] + "…"


def _parse_gh_hosts_yml(text):
    """Parse active GitHub username per host from gh CLI hosts.yml without reading tokens."""
    users = {}
    if not isinstance(text, str) or not text:
        return users
    current_host = None
    field_indent = None
    in_users_block = False
    users_child_indent = None
    fallback_user = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            if stripped.endswith(":"):
                host = stripped[:-1].strip().strip("'\"").lower()
                current_host = host or None
                field_indent = None
                in_users_block = False
                users_child_indent = None
            else:
                current_host = None
            continue
        if not current_host:
            continue
        if field_indent is None:
            field_indent = indent
        if indent == field_indent:
            in_users_block = False
            users_child_indent = None
            if stripped.startswith("user:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                if val:
                    users[current_host] = val
            elif stripped == "users:":
                in_users_block = True
        elif in_users_block and indent > field_indent:
            if users_child_indent is None:
                users_child_indent = indent
            if indent == users_child_indent and stripped.endswith(":"):
                candidate = stripped[:-1].strip().strip("'\"")
                if candidate and current_host not in fallback_user:
                    fallback_user[current_host] = candidate
    for host, login in fallback_user.items():
        users.setdefault(host, login)
    return users


class PullRequestObserver:
    """Thread-safe observer and cache for single- and multi-repo pull requests."""

    def __init__(self):
        self._lock = threading.RLock()
        self._cache = {}           # branch -> {"summary": dict, "detail": dict}
        self._by_key = {}          # key -> {"summary": dict, "detail": dict}
        self._ordered_keys = []    # deterministic ordered list of active PR keys
        self._threads_cache = {}   # key -> {"cacheKey": (key, updatedAt), "threads": list, "fetched": bool}
        self._remotes_cache = {}   # root -> (has_remote: bool, checked_at: float)
        self._remote_repos = {}    # root -> (set[(host, owner, repo)], checked_at: float)
        self._bound_prs = {}       # url -> {"url": url, "checkoutRoot": str}
        self._ignored_pr_urls = set()  # PR URLs rejected (e.g. foreign author) in current session
        self._merged_pr_urls = set()   # PR URLs already observed as merged in current session
        self._merged_entries = {}      # key -> {"summary": ..., "detail": ..., "pr_id": ...}
        self._probed_repos = {}    # repo_root -> float wake_at
        self._hosts_yml_cache = {} # path_str -> (mtime_ns, size, dict[host_lower, login])
        self._viewer_api_cache = {}  # host_lower -> (login, checked_at)
        self._session_token = ""
        self._unchanged_polls = 0
        self._error_streak = 0
        self._last_fingerprint = None

    def reset(self):
        with self._lock:
            self._bound_prs = {}
            self._ignored_pr_urls = set()
            self._merged_pr_urls = set()
            self._merged_entries = {}
            self._probed_repos = {}
            self._by_key = {}
            self._ordered_keys = []
            self._cache = {}
            self._threads_cache = {}
            self._session_token = ""
            self._unchanged_polls = 0
            self._error_streak = 0
            self._last_fingerprint = None

    def reset_backoff(self):
        with self._lock:
            self._unchanged_polls = 0
            self._error_streak = 0

    def _has_git_remote(self, root, env, *, force=False):
        now = time.monotonic()
        with self._lock:
            cached = self._remotes_cache.get(root)
            if cached is not None and not force:
                has_remote, checked_at = cached
                if has_remote or (now - checked_at) < REMOTE_NEGATIVE_TTL:
                    return has_remote
        try:
            result = subprocess.run(
                ["git", "--no-pager", "remote"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=4,
            )
            has_remote = result.returncode == 0 and bool(result.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            has_remote = False
        with self._lock:
            self._remotes_cache[root] = (has_remote, now)
        return has_remote

    def _git_remote_repos(self, root, env, *, force=False):
        now = time.monotonic()
        with self._lock:
            cached = self._remote_repos.get(root)
            if cached is not None and not force:
                repos, checked_at = cached
                if repos or (now - checked_at) < REMOTE_NEGATIVE_TTL:
                    return repos
        repos = set()
        try:
            result = subprocess.run(
                ["git", "--no-pager", "remote", "-v"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=4,
            )
            if result.returncode == 0:
                for line in result.stdout.decode("utf-8", "replace").splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        parsed = _parse_git_remote_url(parts[1])
                        if parsed:
                            repos.add(parsed)
        except (OSError, subprocess.TimeoutExpired):
            pass
        with self._lock:
            self._remote_repos[root] = (repos, now)
        return repos

    @staticmethod
    def _read_git_branch(root, env):
        """Fast branch lookup from .git/HEAD, falling back to git symbolic-ref."""
        try:
            dotgit = Path(root) / ".git"
            gitdir = None
            if dotgit.is_dir():
                gitdir = dotgit
            elif dotgit.is_file():
                with dotgit.open(encoding="utf-8", errors="surrogateescape") as stream:
                    pointer = stream.readline(4096)
                if pointer.startswith("gitdir: "):
                    gitdir = (Path(root) / pointer.removeprefix("gitdir: ").rstrip("\r\n")).resolve()
            if gitdir is not None:
                head_file = gitdir / "HEAD"
                if head_file.is_file():
                    raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
                    if raw.startswith("ref: refs/heads/"):
                        return raw.removeprefix("ref: refs/heads/").strip()
                    if raw.startswith("ref: "):
                        return raw.removeprefix("ref: ").strip()
                    if raw:
                        return "detached"
        except OSError:
            pass
        try:
            result = subprocess.run(
                ["git", "--no-pager", "symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=4,
            )
            if result.returncode == 0:
                return result.stdout.decode("utf-8", "replace").strip()
            if result.returncode == 1:
                return "detached"
        except (OSError, subprocess.TimeoutExpired):
            pass
        return ""

    @staticmethod
    def _run_gh(args, root, env, timeout=GH_TIMEOUT, *, allow_cwd_fallback=False):
        gh_env = dict(env, GH_PROMPT_DISABLED="1", NO_COLOR="1")
        kwargs = dict(
            env=gh_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if root:
            kwargs["cwd"] = root
        try:
            return subprocess.run(args, **kwargs)
        except FileNotFoundError:
            if allow_cwd_fallback and root and not os.path.isdir(root):
                home = str(Path.home())
                kwargs["cwd"] = home if os.path.isdir(home) else "/"
                return subprocess.run(args, **kwargs)
            raise

    def _viewer_login(self, hostname, env):
        """Resolve the authenticated gh username for `hostname` from hosts.yml (or cached gh api for token auth)."""
        host = (hostname or "github.com").lower()
        if not isinstance(env, dict):
            return ""
        candidates = []
        gh_cfg = env.get("GH_CONFIG_DIR")
        if isinstance(gh_cfg, str) and gh_cfg:
            candidates.append(Path(gh_cfg) / "hosts.yml")
        xdg = env.get("XDG_CONFIG_HOME")
        if isinstance(xdg, str) and xdg:
            candidates.append(Path(xdg) / "gh" / "hosts.yml")
        home = env.get("HOME")
        if isinstance(home, str) and home:
            candidates.append(Path(home) / ".config" / "gh" / "hosts.yml")
            candidates.append(Path(home) / "Library" / "Application Support" / "gh" / "hosts.yml")

        seen_paths = set()
        for path in candidates:
            path_str = str(path)
            if path_str in seen_paths:
                continue
            seen_paths.add(path_str)
            try:
                info = path.stat()
            except OSError:
                continue
            stamp = (info.st_mtime_ns, info.st_size)
            with self._lock:
                cached = self._hosts_yml_cache.get(path_str)
            if cached is not None and cached[0] == stamp[0] and cached[1] == stamp[1]:
                mapping = cached[2]
            else:
                try:
                    raw_text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                mapping = _parse_gh_hosts_yml(raw_text)
                with self._lock:
                    self._hosts_yml_cache[path_str] = (stamp[0], stamp[1], mapping)
            login = mapping.get(host, "")
            if login:
                return login

        has_token_env = any(isinstance(env.get(k), str) and env.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"))
        if not has_token_env:
            return ""
        now = time.monotonic()
        with self._lock:
            api_cached = self._viewer_api_cache.get(host)
            if api_cached is not None and (now - api_cached[1]) < 300.0:
                return api_cached[0]
        cmd = ["gh", "api"]
        if host != "github.com":
            cmd += ["--hostname", host]
        cmd += ["user", "--jq", ".login"]
        login = ""
        try:
            res = self._run_gh(cmd, None, env, timeout=4, allow_cwd_fallback=True)
            if res.returncode == 0:
                login = res.stdout.decode("utf-8", "replace").strip().splitlines()[0].strip() if res.stdout else ""
        except (OSError, subprocess.TimeoutExpired, IndexError):
            login = ""
        with self._lock:
            self._viewer_api_cache[host] = (login, now)
        return login

    def _is_own_pr(self, raw, hostname, env):
        viewer = self._viewer_login(hostname, env)
        if not viewer:
            return True
        author = _author_login(raw.get("author"))
        return bool(author) and author.lower() == viewer.lower()

    def _fetch_threads(self, root, env, hostname, owner, repo, number, pr_url):
        if not owner or not repo or not number:
            return [], False
        gql_cmd = ["gh", "api", "graphql"]
        if hostname and hostname.lower() != "github.com":
            gql_cmd += ["--hostname", hostname]
        gql_cmd += [
            "-f", f"query={GRAPHQL_THREADS_QUERY}",
            "-f", f"owner={owner}",
            "-f", f"repo={repo}",
            "-F", f"number={number}",
        ]
        try:
            res = self._run_gh(gql_cmd, root, env, allow_cwd_fallback=True)
            if res.returncode == 0:
                payload = json.loads(res.stdout.decode("utf-8", "replace"))
                if isinstance(payload, dict) and not payload.get("errors"):
                    return _parse_graphql_threads(payload, pr_url), True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass

        rest_cmd = ["gh", "api", f"repos/{owner}/{repo}/pulls/{number}/comments"]
        if hostname and hostname.lower() != "github.com":
            rest_cmd += ["--hostname", hostname]
        try:
            res = self._run_gh(rest_cmd, root, env, allow_cwd_fallback=True)
            if res.returncode == 0:
                payload = json.loads(res.stdout.decode("utf-8", "replace"))
                return _parse_rest_threads(payload, pr_url), True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass

        return [], False

    def _build_entry(self, raw, *, checkout_root, env, gh_cwd, active_key=None, include_details=False, force=False):
        number = raw.get("number")
        if type(number) is not int or number <= 0:
            raise PullRequestError("Missing pull request number")

        url = _text(raw.get("url") or "")
        hostname, owner, repo, url_number = _parse_pr_url(url)
        key = _pr_key(hostname, owner, repo, number)
        repo_full_name = f"{owner}/{repo}" if (owner and repo) else (repo or "")
        updated_at = _text(raw.get("updatedAt") or "")
        cache_key = (key, updated_at)

        need_detail_threads = include_details and (active_key is None or key == active_key)
        threads = None
        with self._lock:
            cached_threads = self._threads_cache.get(key)
            if cached_threads is not None and cached_threads["cacheKey"] == cache_key:
                if not force and (not need_detail_threads or cached_threads["fetched"]):
                    threads = list(cached_threads["threads"])
        if threads is None:
            threads, fetched_ok = self._fetch_threads(gh_cwd, env, hostname, owner, repo, url_number or number, url)
            with self._lock:
                self._threads_cache[key] = {
                    "cacheKey": cache_key,
                    "threads": list(threads),
                    "fetched": fetched_ok,
                }

        checks_summary, check_items = _parse_checks(raw.get("statusCheckRollup"))
        reviewers = _parse_reviewers(raw.get("latestReviews"), raw.get("reviewRequests"))
        conversation = _parse_conversation(raw.get("comments"), raw.get("reviews"))

        threads_total = len(threads)
        unresolved = sum(1 for t in threads if not t["isResolved"])
        resolved = threads_total - unresolved
        comments_summary = {
            "total": len(conversation) + threads_total,
            "threadsTotal": threads_total,
            "unresolved": unresolved,
            "resolved": resolved,
        }

        head_ref = str(raw.get("headRefName") or "")
        head_oid = _text(raw.get("headRefOid") or "")
        if len(head_oid) > 7:
            head_oid = head_oid[:7]

        labels = []
        for label in raw.get("labels") or []:
            if isinstance(label, dict) and label.get("name"):
                labels.append(_text(label["name"]))
            elif isinstance(label, str) and label:
                labels.append(_text(label))

        summary = {
            "key": key,
            "repo": _text(repo),
            "repoFullName": _text(repo_full_name),
            "checkoutRoot": _text(checkout_root or ""),
            "number": number,
            "title": _text(raw.get("title") or ""),
            "state": _normalize_state(raw.get("state"), raw.get("isDraft")),
            "url": url,
            "headRefName": _text(head_ref),
            "baseRefName": _text(raw.get("baseRefName") or ""),
            "headRefOid": head_oid,
            "author": _author_login(raw.get("author")),
            "additions": int(raw.get("additions") or 0),
            "deletions": int(raw.get("deletions") or 0),
            "changedFiles": int(raw.get("changedFiles") or 0),
            "mergeable": _text(raw.get("mergeable") or "UNKNOWN"),
            "mergeStateStatus": _text(raw.get("mergeStateStatus") or ""),
            "reviewDecision": _text(raw.get("reviewDecision") or ""),
            "checks": checks_summary,
            "comments": comments_summary,
            "updatedAt": updated_at,
        }

        detail = dict(summary)
        detail.update({
            "loading": False,
            "fetchedAt": time.strftime("%H:%M:%S"),
            "error": "",
            "body": _truncate_bytes(_text(raw.get("body") or ""), BODY_BYTE_LIMIT),
            "labels": labels,
            "reviewers": reviewers,
            "checkItems": check_items,
            "threads": threads,
            "conversation": conversation,
        })
        detail = _bound_detail_size(detail)
        pr_id = ((hostname or "github.com").lower(), owner.lower(), repo.lower(), number)
        return {"summary": summary, "detail": detail, "pr_id": pr_id}

    def _handle_transient_error(self, branch, message, force):
        if force:
            raise PullRequestError(message)
        with self._lock:
            entry = self._cache.get(branch)
            if entry is not None:
                detail = dict(entry["detail"], error=_text(message), loading=False)
                entry["detail"] = detail
                key = detail.get("key")
                if key and key in self._by_key:
                    self._by_key[key] = {"summary": entry["summary"], "detail": detail}
                return dict(detail)
        return None

    def fetch(self, root, branch, head, env, *, include_details=False, force=False):
        if not branch or branch == "detached":
            return None
        if not shutil.which("gh", path=(env or {}).get("PATH")):
            if force:
                raise PullRequestError("gh CLI not found in PATH")
            return None
        if not self._has_git_remote(root, env, force=force):
            if force:
                raise PullRequestError("Repository has no Git remote")
            return None

        cmd = ["gh", "pr", "view", "--json", PR_VIEW_FIELDS]
        try:
            res = self._run_gh(cmd, root, env)
        except subprocess.TimeoutExpired:
            return self._handle_transient_error(branch, f"gh pr view timed out ({GH_TIMEOUT}s)", force)
        except OSError as error:
            return self._handle_transient_error(branch, f"gh pr view failed: {_text(error)}", force)

        if res.returncode != 0:
            combined = (res.stderr + res.stdout).decode("utf-8", "replace").strip()
            lowered = combined.lower()
            if any(marker in lowered for marker in _NO_PR_MARKERS):
                with self._lock:
                    removed = self._cache.pop(branch, None)
                    if removed and removed["summary"].get("key"):
                        old_key = removed["summary"]["key"]
                        self._by_key.pop(old_key, None)
                        self._ordered_keys = [k for k in self._ordered_keys if k != old_key]
                        self._threads_cache.pop(old_key, None)
                return None
            message = _text(combined) or f"gh pr view exited with {res.returncode}"
            return self._handle_transient_error(branch, message, force)

        try:
            raw = json.loads(res.stdout.decode("utf-8", "replace"))
        except ValueError as error:
            return self._handle_transient_error(branch, f"Invalid gh JSON: {_text(error)}", force)
        if not isinstance(raw, dict):
            return self._handle_transient_error(branch, "Unexpected gh pr view payload", force)

        head_ref = str(raw.get("headRefName") or "")
        pr_host = _parse_pr_url(raw.get("url") or "")[0] or "github.com"
        if head_ref != branch or not self._is_own_pr(raw, pr_host, env):
            with self._lock:
                removed = self._cache.pop(branch, None)
                if removed and removed["summary"].get("key"):
                    old_key = removed["summary"]["key"]
                    self._by_key.pop(old_key, None)
                    self._ordered_keys = [k for k in self._ordered_keys if k != old_key]
                    self._threads_cache.pop(old_key, None)
            return None

        try:
            built = self._build_entry(
                raw,
                checkout_root=_real_path(root) if root else "",
                env=env,
                gh_cwd=root,
                active_key=None,
                include_details=include_details,
                force=force,
            )
        except PullRequestError as error:
            return self._handle_transient_error(branch, str(error), force)

        entry = {"summary": built["summary"], "detail": built["detail"]}
        key = built["summary"]["key"]
        with self._lock:
            self._cache[branch] = entry
            self._by_key[key] = entry
            if key not in self._ordered_keys:
                self._ordered_keys = [key, *[k for k in self._ordered_keys if k != key]]
        return dict(built["detail"])

    def _fetch_checkout_raw(self, root, branch, env, *, force=False):
        if not self._has_git_remote(root, env, force=force):
            return None, None
        cmd = ["gh", "pr", "view", "--json", PR_VIEW_FIELDS]
        try:
            res = self._run_gh(cmd, root, env)
        except subprocess.TimeoutExpired:
            return None, f"gh pr view timed out ({GH_TIMEOUT}s)"
        except FileNotFoundError as error:
            if root and not os.path.isdir(root):
                return None, None
            return None, f"gh pr view failed: {_text(error)}"
        except OSError as error:
            return None, f"gh pr view failed: {_text(error)}"
        if res.returncode != 0:
            combined = (res.stderr + res.stdout).decode("utf-8", "replace").strip()
            if any(marker in combined.lower() for marker in _NO_PR_MARKERS):
                return None, None
            return None, _text(combined) or f"gh pr view exited with {res.returncode}"
        try:
            raw = json.loads(res.stdout.decode("utf-8", "replace"))
        except ValueError as error:
            return None, f"Invalid gh JSON: {_text(error)}"
        if not isinstance(raw, dict):
            return None, "Unexpected gh pr view payload"
        if str(raw.get("headRefName") or "") != branch:
            return None, None
        return raw, None

    def _fetch_url_raw(self, pr_url, gh_cwd, env):
        cmd = ["gh", "pr", "view", pr_url, "--json", PR_VIEW_FIELDS]
        try:
            res = self._run_gh(cmd, gh_cwd, env, allow_cwd_fallback=True)
        except subprocess.TimeoutExpired:
            return None, f"gh pr view timed out ({GH_TIMEOUT}s)"
        except OSError as error:
            return None, f"gh pr view failed: {_text(error)}"
        if res.returncode != 0:
            combined = (res.stderr + res.stdout).decode("utf-8", "replace").strip()
            if any(marker in combined.lower() for marker in _NO_PR_MARKERS):
                return None, None
            return None, _text(combined) or f"gh pr view exited with {res.returncode}"
        try:
            raw = json.loads(res.stdout.decode("utf-8", "replace"))
        except ValueError as error:
            return None, f"Invalid gh JSON: {_text(error)}"
        if not isinstance(raw, dict):
            return None, "Unexpected gh pr view payload"
        return raw, None

    def _freeze_merged_raw(self, raw, *, checkout_root="", env=None, gh_cwd=None):
        """Build and cache a frozen merged PR entry without keeping it in active polling."""
        raw_url = _text(raw.get("url") or "")
        built = None
        try:
            built = self._build_entry(
                raw,
                checkout_root=checkout_root,
                env=env,
                gh_cwd=gh_cwd,
                active_key=None,
                include_details=False,
                force=False,
            )
        except PullRequestError:
            built = None
        with self._lock:
            if raw_url:
                self._bound_prs.pop(raw_url, None)
                self._merged_pr_urls.add(raw_url)
            if built is not None:
                key = built["summary"]["key"]
                self._threads_cache.pop(key, None)
                self._merged_entries[key] = built
            elif raw_url:
                rh, ro, rr, rnum = _parse_pr_url(raw_url)
                rkey = _pr_key(rh, ro, rr, rnum) if (ro and rr and rnum) else ""
                if rkey:
                    self._threads_cache.pop(rkey, None)
        return built

    def fetch_all(self, targets, env, *, active_key=None, include_details=False, force=False, include_merged=False):
        """Fetch session-bound PRs with one-shot repo probes, merge freeze, and backoff."""
        if not isinstance(targets, dict):
            return []
        if not shutil.which("gh", path=(env or {}).get("PATH")):
            if force:
                raise PullRequestError("gh CLI not found in PATH")
            return []

        session_token = str(targets.get("session_token") or "")
        primary_root_raw = str(targets.get("primary_root") or "")
        primary_root = _real_path(primary_root_raw) if primary_root_raw else ""
        primary_branch = str(targets.get("primary_branch") or "")
        raw_probe_repos = targets.get("probe_repos")
        if raw_probe_repos is None:
            raw_probe_repos = targets.get("repo_roots") or []
        probe_repos = [_real_path(r) for r in raw_probe_repos if isinstance(r, str) and r]
        child_roots = [_real_path(c) for c in (targets.get("child_roots") or []) if isinstance(c, str) and c]
        pr_urls = [u for u in (targets.get("pr_urls") or []) if isinstance(u, str) and u]
        raw_repo_modes = targets.get("repo_modes") or {}
        repo_modes = {}
        if isinstance(raw_repo_modes, dict):
            for k, v in raw_repo_modes.items():
                if isinstance(k, str) and k and isinstance(v, str):
                    repo_modes[_real_path(k)] = v
        try:
            wake_at = float(targets.get("wake_at") or 0.0)
        except (TypeError, ValueError):
            wake_at = 0.0
        workspace_cwd = str(targets.get("workspace_cwd") or "")
        gh_cwd = workspace_cwd or primary_root or None

        with self._lock:
            if session_token:
                if self._session_token and session_token != self._session_token:
                    self.reset()
                self._session_token = session_token

            newly_bound_urls = set()
            # Step 1: Promote all pr_urls into _bound_prs (preserving known checkoutRoot)
            for pr_url in pr_urls:
                hostname, owner, repo, number = _parse_pr_url(pr_url)
                if not (owner and repo and number):
                    continue
                if (pr_url not in self._bound_prs
                        and pr_url not in self._ignored_pr_urls
                        and pr_url not in self._merged_pr_urls):
                    self._bound_prs[pr_url] = {"url": pr_url, "checkoutRoot": ""}
                    newly_bound_urls.add(pr_url)

            existing_by_key = dict(self._by_key)
            existing_bound_roots = [
                meta.get("checkoutRoot", "")
                for meta in self._bound_prs.values()
                if meta.get("checkoutRoot")
            ]

        known_local_roots = []
        seen_local = set()
        for r in ([primary_root] if primary_root else []) + probe_repos + child_roots + existing_bound_roots:
            if r and r not in seen_local:
                seen_local.add(r)
                known_local_roots.append(r)

        seen_checkouts = set()
        refreshed_by_url = {}
        refreshed_by_pr_id = {}
        legacy_primary = []
        legacy_child = []
        last_error = None
        had_error = False
        fresh_count = 0

        def _probe_checkout(root, branch, *, mode="gh_pr", bind_pr=True, legacy_bucket=None):
            nonlocal last_error, had_error, fresh_count
            if not root or not branch or branch == "detached":
                return
            checkout_id = (root, branch)
            if checkout_id in seen_checkouts:
                return
            seen_checkouts.add(checkout_id)
            raw, err = self._fetch_checkout_raw(root, branch, env, force=force)
            if err:
                last_error = err
                had_error = True
                return
            if raw is None:
                return
            pr_host = _parse_pr_url(raw.get("url") or "")[0] or "github.com"
            if not self._is_own_pr(raw, pr_host, env):
                return
            norm_state = _normalize_state(raw.get("state"), raw.get("isDraft"))
            if norm_state == "merged":
                self._freeze_merged_raw(raw, checkout_root=root, env=env, gh_cwd=root)
                fresh_count += 1
                return
            if mode == "git_push" and norm_state not in ("open", "draft"):
                return
            try:
                built = self._build_entry(
                    raw,
                    checkout_root=root,
                    env=env,
                    gh_cwd=root,
                    active_key=active_key,
                    include_details=include_details,
                    force=force,
                )
            except PullRequestError as error:
                last_error = str(error)
                had_error = True
                return
            fresh_count += 1
            canonical_url = built["summary"]["url"]
            if bind_pr and canonical_url:
                with self._lock:
                    self._bound_prs[canonical_url] = {"url": canonical_url, "checkoutRoot": root}
                refreshed_by_url[canonical_url] = built
            refreshed_by_pr_id[built["pr_id"]] = built
            if legacy_bucket is not None:
                legacy_bucket.append(built)

        # Legacy primary checkout support (only when legacy targets explicitly pass primary_root)
        if primary_root and primary_branch not in ("", "detached"):
            _probe_checkout(primary_root, primary_branch, bind_pr=False, legacy_bucket=legacy_primary)

        # Step 2: One-shot repo probe
        for repo_root in probe_repos:
            with self._lock:
                last_probed = self._probed_repos.get(repo_root, -1.0)
                should_probe = force or (wake_at > last_probed)
                if should_probe:
                    self._probed_repos[repo_root] = max(wake_at, last_probed)
            if not should_probe:
                continue
            branch = primary_branch if (repo_root == primary_root and primary_branch) else self._read_git_branch(repo_root, env)
            if branch and branch != "detached":
                mode = repo_modes.get(repo_root, "gh_pr")
                _probe_checkout(repo_root, branch, mode=mode, bind_pr=True)

        # Step 3: Refresh bound PRs, freezing terminal merged/closed PRs
        with self._lock:
            bound_snapshot = list(self._bound_prs.items())

        seen_pr_ids = set()
        results_primary = []
        for built in legacy_primary:
            if built["pr_id"] not in seen_pr_ids:
                seen_pr_ids.add(built["pr_id"])
                results_primary.append(built)

        results_bound = []
        remote_map = None
        for bound_url, bound_meta in bound_snapshot:
            hostname, owner, repo, number = _parse_pr_url(bound_url)
            if not (owner and repo and number):
                continue
            pr_id = ((hostname or "github.com").lower(), owner.lower(), repo.lower(), number)
            if pr_id in seen_pr_ids:
                continue

            # Reuse payload already refreshed in Step 2
            reused = refreshed_by_url.get(bound_url) or refreshed_by_pr_id.get(pr_id)
            if reused is not None:
                seen_pr_ids.add(pr_id)
                seen_pr_ids.add(reused["pr_id"])
                results_bound.append(reused)
                continue

            key = _pr_key(hostname, owner, repo, number)
            cached = existing_by_key.get(key)
            if cached is not None and cached["summary"].get("state") == "merged":
                with self._lock:
                    self._bound_prs.pop(bound_url, None)
                    self._merged_pr_urls.add(bound_url)
                    self._threads_cache.pop(key, None)
                continue
            if (cached is not None
                    and cached["summary"].get("state") == "closed"
                    and not force
                    and bound_url not in newly_bound_urls):
                seen_pr_ids.add(pr_id)
                results_bound.append({
                    "summary": dict(cached["summary"]),
                    "detail": dict(cached["detail"]),
                    "pr_id": pr_id,
                })
                continue

            bound_root = bound_meta.get("checkoutRoot") or ""
            raw, err = self._fetch_url_raw(bound_url, bound_root or gh_cwd, env)
            if err:
                last_error = err
                had_error = True
                if cached is not None:
                    seen_pr_ids.add(pr_id)
                    detail = dict(cached["detail"], error=_text(err), loading=False)
                    results_bound.append({
                        "summary": dict(cached["summary"]),
                        "detail": detail,
                        "pr_id": pr_id,
                    })
                continue
            if raw is None:
                continue
            pr_host = _parse_pr_url(raw.get("url") or bound_url)[0] or hostname or "github.com"
            if not self._is_own_pr(raw, pr_host, env):
                with self._lock:
                    self._bound_prs.pop(bound_url, None)
                    self._ignored_pr_urls.add(bound_url)
                continue
            norm_state = _normalize_state(raw.get("state"), raw.get("isDraft"))
            if norm_state == "merged":
                with self._lock:
                    self._bound_prs.pop(bound_url, None)
                    self._merged_pr_urls.add(bound_url)
                self._freeze_merged_raw(raw, checkout_root=bound_root, env=env, gh_cwd=bound_root or gh_cwd)
                fresh_count += 1
                continue

            matched_root = bound_root
            if not matched_root:
                if remote_map is None:
                    remote_map = {}
                    for local_root in known_local_roots:
                        for triple in self._git_remote_repos(local_root, env, force=force):
                            remote_map.setdefault(triple, local_root)
                raw_url = _text(raw.get("url") or bound_url)
                rh, ro, rr, _ = _parse_pr_url(raw_url)
                triple = ((rh or hostname or "github.com").lower(), (ro or owner).lower(), (rr or repo).lower())
                matched_root = remote_map.get(triple, "")
                if matched_root:
                    with self._lock:
                        if bound_url in self._bound_prs:
                            self._bound_prs[bound_url]["checkoutRoot"] = matched_root

            try:
                built = self._build_entry(
                    raw,
                    checkout_root=matched_root,
                    env=env,
                    gh_cwd=matched_root or gh_cwd,
                    active_key=active_key,
                    include_details=include_details,
                    force=force,
                )
            except PullRequestError as error:
                last_error = str(error)
                had_error = True
                continue
            fresh_count += 1
            if built["pr_id"] in seen_pr_ids:
                continue
            seen_pr_ids.add(pr_id)
            seen_pr_ids.add(built["pr_id"])
            results_bound.append(built)

        if include_merged:
            with self._lock:
                missing_merged_urls = [
                    u for u in self._merged_pr_urls
                    if not any((e.get("summary") or {}).get("url") == u for e in self._merged_entries.values())
                ]
            for m_url in missing_merged_urls:
                raw, _ = self._fetch_url_raw(m_url, gh_cwd, env)
                if raw is None:
                    continue
                m_host = _parse_pr_url(raw.get("url") or m_url)[0] or "github.com"
                if self._is_own_pr(raw, m_host, env) and _normalize_state(raw.get("state"), raw.get("isDraft")) == "merged":
                    self._freeze_merged_raw(raw, checkout_root="", env=env, gh_cwd=gh_cwd)

        # Legacy child_roots support (only when explicitly passed by legacy callers)
        for child_root in child_roots:
            branch = self._read_git_branch(child_root, env)
            if branch in _CHILD_SKIP_BRANCHES:
                continue
            _probe_checkout(child_root, branch, bind_pr=False, legacy_bucket=legacy_child)
        results_child = []
        for built in legacy_child:
            if built["pr_id"] not in seen_pr_ids:
                seen_pr_ids.add(built["pr_id"])
                results_child.append(built)

        results_bound.sort(key=lambda item: (0 if item["summary"]["state"] in ("open", "draft") else 1))
        results_child.sort(key=lambda item: (0 if item["summary"]["state"] in ("open", "draft") else 1, item["summary"]["key"]))
        ordered = results_primary + results_bound + results_child

        if not ordered and last_error:
            if force:
                raise PullRequestError(last_error)
            with self._lock:
                self._error_streak = min(self._error_streak + 1, 6)
                if self._ordered_keys:
                    details = []
                    for k in self._ordered_keys:
                        entry = self._by_key.get(k)
                        if entry is not None:
                            detail = dict(entry["detail"], error=_text(last_error), loading=False)
                            entry["detail"] = detail
                            details.append(dict(detail))
                    return details
            return []

        if force and had_error and fresh_count == 0 and last_error:
            raise PullRequestError(last_error)

        summaries = [item["summary"] for item in ordered]
        fp = tuple(
            (
                s["key"],
                s["state"],
                s["updatedAt"],
                (s.get("checks") or {}).get("state", ""),
                (s.get("checks") or {}).get("passed", 0),
                (s.get("checks") or {}).get("failed", 0),
                (s.get("checks") or {}).get("pending", 0),
                (s.get("comments") or {}).get("total", 0),
                (s.get("comments") or {}).get("unresolved", 0),
            )
            for s in summaries
        )

        # Step 4: Update cache and backoff state
        with self._lock:
            new_by_key = {}
            new_keys = []
            for item in ordered:
                k = item["summary"]["key"]
                entry = {"summary": item["summary"], "detail": item["detail"]}
                new_by_key[k] = entry
                new_keys.append(k)
            self._by_key = new_by_key
            self._ordered_keys = new_keys
            if primary_branch and primary_branch != "detached":
                if results_primary:
                    self._cache[primary_branch] = {
                        "summary": results_primary[0]["summary"],
                        "detail": results_primary[0]["detail"],
                    }
                elif not last_error:
                    self._cache.pop(primary_branch, None)
            if had_error and fresh_count == 0:
                self._error_streak = min(self._error_streak + 1, 6)
            else:
                self._error_streak = 0
                if not force and self._last_fingerprint is not None and fp == self._last_fingerprint:
                    self._unchanged_polls = min(self._unchanged_polls + 1, 6)
                else:
                    self._unchanged_polls = 0
                    self._last_fingerprint = fp
        return [dict(item["detail"]) for item in ordered]

    def cached_summaries(self, include_merged=False):
        with self._lock:
            if self._ordered_keys:
                active = [
                    dict(self._by_key[k]["summary"])
                    for k in self._ordered_keys
                    if k in self._by_key and self._by_key[k]["summary"].get("state") != "merged"
                ]
            else:
                active = [
                    dict(entry["summary"])
                    for entry in self._cache.values()
                    if isinstance(entry, dict)
                    and isinstance(entry.get("summary"), dict)
                    and entry["summary"].get("state") != "merged"
                ]
            if not include_merged:
                return active
            seen_keys = {s.get("key") for s in active if s.get("key")}
            merged = [
                dict(entry["summary"])
                for key, entry in self._merged_entries.items()
                if key not in seen_keys and isinstance(entry.get("summary"), dict)
            ]
            merged.sort(key=lambda s: (-int(s.get("number") or 0), str(s.get("key") or "")))
            return active + merged

    def cached_detail_by_key(self, key=None, include_merged=False):
        with self._lock:
            if key:
                entry = self._by_key.get(key)
                if entry is not None:
                    return dict(entry["detail"])
                if key in self._merged_entries:
                    return dict(self._merged_entries[key]["detail"])
                entry = self._cache.get(key)
                if entry is not None:
                    return dict(entry["detail"])
                for entry in self._cache.values():
                    if isinstance(entry, dict) and (entry.get("detail") or {}).get("key") == key:
                        return dict(entry["detail"])
            if self._ordered_keys:
                first = self._by_key.get(self._ordered_keys[0])
                if first is not None:
                    return dict(first["detail"])
            if include_merged and self._merged_entries:
                first_key = sorted(
                    self._merged_entries,
                    key=lambda k: (-int((self._merged_entries[k].get("summary") or {}).get("number") or 0), k),
                )[0]
                return dict(self._merged_entries[first_key]["detail"])
            for entry in self._cache.values():
                if isinstance(entry, dict) and isinstance(entry.get("detail"), dict):
                    return dict(entry["detail"])
            return None

    def cached_summary(self, branch):
        if not branch or branch == "detached":
            return None
        with self._lock:
            entry = self._cache.get(branch)
            return dict(entry["summary"]) if entry is not None else None

    def cached_detail(self, branch):
        if not branch or branch == "detached":
            return None
        with self._lock:
            entry = self._cache.get(branch)
            return dict(entry["detail"]) if entry is not None else None

    def poll_interval(self, branch=None, *, detail_open=False):
        """Return next poll interval in seconds, or None when polling should stop."""
        with self._lock:
            open_summaries = [
                item["summary"]
                for item in self._by_key.values()
                if isinstance(item, dict)
                and isinstance(item.get("summary"), dict)
                and item["summary"].get("state") in ("open", "draft")
            ]
            if not open_summaries:
                return None
            if self._error_streak > 0:
                return min(300.0, 60.0 * (2 ** (self._error_streak - 1)))
            has_pending = any(
                (s.get("checks") or {}).get("state") == "pending"
                for s in open_summaries
            )
            base = 20.0 if (detail_open or has_pending) else 45.0
            return min(180.0, round(base * (1.5 ** min(self._unchanged_polls, 4)), 1))

    def _resolve_detail(self, branch_or_key, request):
        req = request if isinstance(request, dict) else {}
        pr_key = req.get("prKey")
        if isinstance(pr_key, str) and pr_key:
            detail = self.cached_detail_by_key(pr_key)
            if detail is not None:
                return detail
        if isinstance(branch_or_key, str) and branch_or_key:
            detail = self.cached_detail_by_key(branch_or_key)
            if detail is not None:
                return detail
        return self.cached_detail_by_key(None)

    def resolve_url(self, branch_or_key, request):
        detail = self._resolve_detail(branch_or_key, request)
        if detail is None:
            raise PullRequestError("No pull request data available for current branch")
        req = request if isinstance(request, dict) else {}
        target = req.get("target")
        item_id = req.get("id")
        pr_url = detail.get("url") or ""
        if not target:
            candidate = pr_url
        elif target == "check":
            item = next((c for c in detail.get("checkItems", []) if c.get("id") == item_id), None)
            if item is None:
                raise PullRequestError("Check item not found")
            candidate = item.get("url") or pr_url
        elif target == "thread":
            item = next((t for t in detail.get("threads", []) if t.get("id") == item_id), None)
            if item is None:
                raise PullRequestError("Review thread not found")
            candidate = item.get("url") or pr_url
        elif target == "comment":
            item = next((c for c in detail.get("conversation", []) if c.get("id") == item_id), None)
            if item is None:
                raise PullRequestError("Conversation item not found")
            candidate = item.get("url") or pr_url
        else:
            raise PullRequestError("Unknown pull request URL target")
        return _validate_https_url(candidate)

    def build_prompt(self, branch_or_key, request, workspace_cwd=""):
        detail = self._resolve_detail(branch_or_key, request)
        if detail is None:
            raise PullRequestError("No pull request data available for current branch")
        req = request if isinstance(request, dict) else {}
        intent = req.get("intent")
        item_id = req.get("id")
        number = detail["number"]
        head = detail.get("headRefName") or (branch_or_key or "")
        base = detail.get("baseRefName") or "main"
        repo_full = detail.get("repoFullName") or ""
        pr_ref = f"{repo_full} PR #{number}" if repo_full else f"PR #{number}"
        checkout_root = detail.get("checkoutRoot") or ""
        ws_real = _real_path(workspace_cwd) if workspace_cwd else ""
        checkout_real = _real_path(checkout_root) if checkout_root else ""
        checkout_suffix = f" (local checkout: {checkout_root})" if (checkout_root and checkout_real != ws_real) else ""

        if intent == "fix-checks":
            checks = detail.get("checkItems", [])
            if item_id:
                selected = [c for c in checks if c.get("id") == item_id]
                if not selected:
                    raise PullRequestError("Check item not found")
            else:
                selected = [c for c in checks if c.get("state") == "fail"]
            lines = [f"Fix the failing CI checks on {pr_ref} ({head} -> {base}){checkout_suffix}:"]
            if selected:
                for chk in selected[:10]:
                    label = f"- {chk['name']}"
                    if chk.get("workflow"):
                        label += f" ({chk['workflow']})"
                    label += f": {chk.get('statusText', chk['state'])}"
                    if chk.get("description"):
                        label += f" — {_snippet(chk['description'], 120)}"
                    lines.append(label)
            else:
                lines.append("- Inspect recent CI status for this branch.")
            lines.append("Inspect the failure details, fix the root cause in this branch, and run relevant tests to verify.")
            return "\n".join(lines)

        if intent == "resolve-conflicts":
            mergeable = detail.get("mergeable") or "UNKNOWN"
            status = detail.get("mergeStateStatus") or ""
            lines = [
                f"Resolve merge conflicts on {pr_ref} ({head} -> {base}, status: {mergeable}{(' / ' + status) if status else ''}){checkout_suffix}.",
                f"Fetch and merge or rebase against `{base}`, resolve all conflicting files cleanly while preserving the PR's intent, and run tests to verify.",
            ]
            return "\n".join(lines)

        if intent == "address-thread":
            thread = next((t for t in detail.get("threads", []) if t.get("id") == item_id), None)
            if thread is None:
                raise PullRequestError("Review thread not found")
            loc = thread.get("path") or "(unknown file)"
            if thread.get("line"):
                loc = f"{loc}:{thread['line']}"
            lines = [f"Address this review comment on {pr_ref} ({head} -> {base}) at `{loc}`{checkout_suffix}:"]
            for comment in (thread.get("comments") or [])[:4]:
                lines.append(f"- @{comment.get('author', 'reviewer')}: {_snippet(comment.get('body', ''), 300)}")
            lines.append("Inspect the code at that location, apply the fix, and verify with tests.")
            return "\n".join(lines)

        if intent == "address-all-comments":
            unresolved = [t for t in detail.get("threads", []) if not t.get("isResolved")]
            changes_req = [
                c for c in detail.get("conversation", [])
                if c.get("kind") == "review_changes_requested" and c.get("body", "").strip()
            ]
            lines = [f"Address all unresolved review feedback on {pr_ref} ({head} -> {base}){checkout_suffix}:"]
            idx = 1
            for thread in unresolved[:12]:
                loc = thread.get("path") or "(file)"
                if thread.get("line"):
                    loc = f"{loc}:{thread['line']}"
                first = (thread.get("comments") or [{}])[0]
                lines.append(f"{idx}. `{loc}` (@{first.get('author', 'reviewer')}): {_snippet(first.get('body', ''), 180)}")
                idx += 1
            for review in changes_req[:5]:
                lines.append(f"{idx}. Review by @{review.get('author', 'reviewer')}: {_snippet(review.get('body', ''), 180)}")
                idx += 1
            if idx == 1:
                lines.append("- Review the latest PR comments and feedback.")
            lines.append("Inspect each item, implement the necessary changes, and verify with tests.")
            return "\n".join(lines)

        raise PullRequestError("Unknown pull request prompt intent")
