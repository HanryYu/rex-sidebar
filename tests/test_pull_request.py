"""Isolated unit tests for GitHub Pull Request observation and helpers."""

import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "rex_workspace_pull_request",
    Path(__file__).resolve().parents[1] / "workspace/pull_request.py",
)
pull_request = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pull_request)


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        args=["gh"],
        returncode=returncode,
        stdout=stdout.encode("utf-8") if isinstance(stdout, str) else stdout,
        stderr=stderr.encode("utf-8") if isinstance(stderr, str) else stderr,
    )


def _sample_pr_json(**overrides):
    data = {
        "number": 42,
        "title": "Add PR sidebar\x1b[31m support",
        "state": "OPEN",
        "isDraft": False,
        "url": "https://github.com/octo/rex-sidebar/pull/42",
        "headRefName": "feat/pr-sidebar",
        "baseRefName": "main",
        "headRefOid": "a1b2c3d4e5f67890",
        "author": {"login": "henry"},
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "CHANGES_REQUESTED",
        "reviewRequests": [
            {"login": "carol"},
            {"login": "bob"},
        ],
        "latestReviews": [
            {"author": {"login": "alice"}, "state": "CHANGES_REQUESTED"},
            {"author": {"login": "bob"}, "state": "APPROVED"},
        ],
        "reviews": [
            {
                "author": {"login": "alice"},
                "state": "CHANGES_REQUESTED",
                "body": "Please fix the edge case.",
                "submittedAt": "2026-12-18T02:10:00Z",
                "url": "https://github.com/octo/rex-sidebar/pull/42#pullrequestreview-1",
            },
            {
                "author": {"login": "dave"},
                "state": "COMMENTED",
                "body": "",
                "submittedAt": "2026-12-18T02:15:00Z",
                "url": "https://github.com/octo/rex-sidebar/pull/42#pullrequestreview-2",
            },
        ],
        "comments": [
            {
                "author": {"login": "henry"},
                "body": "Ready for review!",
                "createdAt": "2026-12-18T02:00:00Z",
                "url": "https://github.com/octo/rex-sidebar/pull/42#issuecomment-1",
            },
        ],
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "unit-tests",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "detailsUrl": "https://github.com/octo/rex-sidebar/actions/runs/1",
            },
            {
                "__typename": "CheckRun",
                "name": "lint",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "detailsUrl": "https://github.com/octo/rex-sidebar/actions/runs/2",
            },
            {
                "__typename": "CheckRun",
                "name": "docs",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
                "detailsUrl": "https://github.com/octo/rex-sidebar/actions/runs/3",
            },
            {
                "__typename": "StatusContext",
                "context": "deploy/preview",
                "state": "PENDING",
                "description": "Building preview",
                "targetUrl": "https://preview.example.com/42",
            },
        ],
        "additions": 340,
        "deletions": 28,
        "changedFiles": 7,
        "body": "Implements PR sidebar.\x00",
        "createdAt": "2026-12-18T01:00:00Z",
        "updatedAt": "2026-12-18T02:30:00Z",
        "mergedAt": None,
        "closedAt": None,
        "labels": [{"name": "enhancement"}, {"name": "ui"}],
    }
    data.update(overrides)
    return data


def _sample_graphql_threads():
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "PRRT_resolved",
                                "isResolved": True,
                                "isOutdated": False,
                                "path": "a.py",
                                "line": 10,
                                "startLine": None,
                                "comments": {
                                    "nodes": [
                                        {
                                            "id": "C1",
                                            "author": {"login": "alice"},
                                            "body": "Looks good now",
                                            "createdAt": "2026-12-18T02:05:00Z",
                                            "diffHunk": "@@ -1,3 +1,4 @@",
                                            "url": "https://github.com/octo/rex-sidebar/pull/42#discussion_r1",
                                        }
                                    ]
                                },
                            },
                            {
                                "id": "PRRT_open",
                                "isResolved": False,
                                "isOutdated": False,
                                "path": "workspace/worker.py",
                                "line": 425,
                                "startLine": 420,
                                "comments": {
                                    "nodes": [
                                        {
                                            "id": "C2",
                                            "author": {"login": "alice"},
                                            "body": "Handle missing branch cleanly.",
                                            "createdAt": "2026-12-18T02:11:00Z",
                                            "diffHunk": "@@ -420,6 +420,10 @@",
                                            "url": "https://github.com/octo/rex-sidebar/pull/42#discussion_r2",
                                        }
                                    ]
                                },
                            },
                        ]
                    }
                }
            }
        }
    }


class PullRequestObserverTests(unittest.TestCase):
    def setUp(self):
        self.observer = pull_request.PullRequestObserver()
        self.env = {"PATH": "/usr/bin:/bin"}

    def test_missing_gh_returns_none_or_raises_when_forced(self):
        with mock.patch.object(pull_request.shutil, "which", return_value=None):
            self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env))
            with self.assertRaises(pull_request.PullRequestError):
                self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, force=True)

    def test_no_git_remote_skips_gh_completely(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="")
            raise AssertionError("gh should not be invoked when repo has no remote")

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env))
            # Cached negative result avoids even calling git remote again immediately
            self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env))
            self.assertEqual(len(calls), 1)

    def test_full_parse_sorting_sanitization_and_thread_cache(self):
        gh_calls = []

        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            gh_calls.append(args)
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(_sample_pr_json()))
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps(_sample_graphql_threads()))
            raise AssertionError(f"unexpected command: {args}")

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            detail = self.observer.fetch("/repo", "feat/pr-sidebar", "a1b2c3d", self.env, include_details=True)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["number"], 42)
            self.assertEqual(detail["state"], "open")
            self.assertEqual(detail["headRefOid"], "a1b2c3d")
            self.assertEqual(detail["title"], "Add PR sidebar\ufffd[31m support")
            self.assertEqual(detail["body"], "Implements PR sidebar.\ufffd")
            self.assertEqual(detail["labels"], ["enhancement", "ui"])
            self.assertEqual(detail["checks"], {
                "state": "failing", "total": 4, "passed": 1, "failed": 1, "pending": 1, "skipped": 1,
            })
            self.assertEqual([c["state"] for c in detail["checkItems"]], ["fail", "pending", "pass", "skipped"])
            self.assertEqual([c["id"] for c in detail["checkItems"]], ["check-0", "check-1", "check-2", "check-3"])
            # Reviewers: alice CHANGES_REQUESTED, bob overridden to PENDING by reviewRequests, carol PENDING
            self.assertEqual(detail["reviewers"], [
                {"login": "alice", "state": "CHANGES_REQUESTED"},
                {"login": "bob", "state": "PENDING"},
                {"login": "carol", "state": "PENDING"},
            ])
            # Threads: unresolved first
            self.assertEqual([t["id"] for t in detail["threads"]], ["PRRT_open", "PRRT_resolved"])
            self.assertEqual(detail["comments"], {"total": 4, "threadsTotal": 2, "unresolved": 1, "resolved": 1})
            # Conversation: chronological ascending, empty COMMENTED review skipped
            self.assertEqual([c["kind"] for c in detail["conversation"]], ["comment", "review_changes_requested"])
            self.assertEqual([c["id"] for c in detail["conversation"]], ["conv-0", "conv-1"])

            # Second poll with same updatedAt reuses thread cache (only gh pr view called)
            gh_calls.clear()
            self.observer.fetch("/repo", "feat/pr-sidebar", "a1b2c3d", self.env, include_details=False)
            self.assertEqual(len(gh_calls), 1)
            self.assertEqual(gh_calls[0][:3], ["gh", "pr", "view"])

    def test_state_variants_and_head_ref_mismatch(self):
        def make_run(payload):
            def fake_run(args, **kwargs):
                if args[:3] == ["git", "--no-pager", "remote"]:
                    return _completed(stdout="origin\n")
                if args[:3] == ["gh", "pr", "view"]:
                    return _completed(stdout=json.dumps(payload))
                return _completed(stdout=json.dumps({"data": {}}))
            return fake_run

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"):
            for raw_state, is_draft, expected in (
                ("OPEN", True, "draft"),
                ("MERGED", False, "merged"),
                ("CLOSED", False, "closed"),
            ):
                payload = _sample_pr_json(state=raw_state, isDraft=is_draft)
                with mock.patch.object(pull_request.subprocess, "run", side_effect=make_run(payload)):
                    detail = self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env)
                    self.assertEqual(detail["state"], expected)

            # Mismatched branch clears cache and returns None
            mismatch = _sample_pr_json(headRefName="other-branch")
            with mock.patch.object(pull_request.subprocess, "run", side_effect=make_run(mismatch)):
                self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env))
                self.assertIsNone(self.observer.cached_summary("feat/pr-sidebar"))

    def test_graphql_ghe_hostname_and_rest_fallback(self):
        seen_cmds = []

        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            seen_cmds.append(args)
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(_sample_pr_json(
                    url="https://git.corp.example.com/team/app/pull/99", number=99
                )))
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stderr="GraphQL unavailable", returncode=1)
            if args[:2] == ["gh", "api"] and "repos/team/app/pulls/99/comments" in args:
                rest_comments = [
                    {
                        "id": 100, "path": "app.py", "line": 12, "user": {"login": "alice"},
                        "body": "Root comment", "created_at": "2026-12-18T02:00:00Z",
                        "diff_hunk": "@@ -10,2 +10,3 @@",
                        "html_url": "https://git.corp.example.com/team/app/pull/99#discussion_r100",
                    },
                    {
                        "id": 101, "in_reply_to_id": 100, "path": "app.py", "line": 12,
                        "user": {"login": "henry"}, "body": "Fixed!",
                        "created_at": "2026-12-18T02:05:00Z",
                        "html_url": "https://git.corp.example.com/team/app/pull/99#discussion_r101",
                    },
                ]
                return _completed(stdout=json.dumps(rest_comments))
            raise AssertionError(f"unexpected: {args}")

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            detail = self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, include_details=True)
            self.assertEqual(len(detail["threads"]), 1)
            self.assertEqual(len(detail["threads"][0]["comments"]), 2)
            gql_cmd = next(cmd for cmd in seen_cmds if cmd[:3] == ["gh", "api", "graphql"])
            self.assertIn("--hostname", gql_cmd)
            self.assertIn("git.corp.example.com", gql_cmd)
            rest_cmd = next(cmd for cmd in seen_cmds if "repos/team/app/pulls/99/comments" in cmd)
            self.assertIn("--hostname", rest_cmd)

    def test_transient_error_preserves_cache_and_no_pr_clears_cache(self):
        def ok_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(_sample_pr_json()))
            return _completed(stdout=json.dumps(_sample_graphql_threads()))

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"):
            with mock.patch.object(pull_request.subprocess, "run", side_effect=ok_run):
                self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env)

            def timeout_run(args, **kwargs):
                if args[:3] == ["git", "--no-pager", "remote"]:
                    return _completed(stdout="origin\n")
                raise subprocess.TimeoutExpired(args, 8)

            with mock.patch.object(pull_request.subprocess, "run", side_effect=timeout_run):
                kept = self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, force=False)
                self.assertEqual(kept["number"], 42)
                self.assertIn("timed out", kept["error"])
                with self.assertRaises(pull_request.PullRequestError):
                    self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, force=True)

            def no_pr_run(args, **kwargs):
                if args[:3] == ["git", "--no-pager", "remote"]:
                    return _completed(stdout="origin\n")
                return _completed(stderr="no pull requests found for branch \"feat/pr-sidebar\"", returncode=1)

            with mock.patch.object(pull_request.subprocess, "run", side_effect=no_pr_run):
                self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env))
                self.assertIsNone(self.observer.cached_summary("feat/pr-sidebar"))

    def test_poll_intervals(self):
        self.assertIsNone(self.observer.poll_interval("feat/pr-sidebar", detail_open=False))
        self.assertIsNone(self.observer.poll_interval("feat/pr-sidebar", detail_open=True))

        def run_with(payload):
            def fake_run(args, **kwargs):
                if args[:3] == ["git", "--no-pager", "remote"]:
                    return _completed(stdout="origin\n")
                if args[:3] == ["gh", "pr", "view"]:
                    return _completed(stdout=json.dumps(payload))
                return _completed(stdout=json.dumps({"data": {}}))
            return fake_run

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"):
            pending_pr = _sample_pr_json(statusCheckRollup=[
                {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": ""}
            ])
            with mock.patch.object(pull_request.subprocess, "run", side_effect=run_with(pending_pr)):
                self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env)
            self.assertEqual(self.observer.poll_interval("feat/pr-sidebar"), 20.0)

            settled_pr = _sample_pr_json(statusCheckRollup=[
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ])
            with mock.patch.object(pull_request.subprocess, "run", side_effect=run_with(settled_pr)):
                self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env)
            self.assertEqual(self.observer.poll_interval("feat/pr-sidebar", detail_open=False), 45.0)
            self.assertEqual(self.observer.poll_interval("feat/pr-sidebar", detail_open=True), 20.0)

            merged_pr = _sample_pr_json(state="MERGED")
            with mock.patch.object(pull_request.subprocess, "run", side_effect=run_with(merged_pr)):
                self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env)
            self.assertIsNone(self.observer.poll_interval("feat/pr-sidebar", detail_open=False))
            self.assertIsNone(self.observer.poll_interval("feat/pr-sidebar", detail_open=True))

    def test_resolve_url_and_security_validation(self):
        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(_sample_pr_json()))
            return _completed(stdout=json.dumps(_sample_graphql_threads()))

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, include_details=True)

        self.assertEqual(
            self.observer.resolve_url("feat/pr-sidebar", {}),
            "https://github.com/octo/rex-sidebar/pull/42",
        )
        self.assertEqual(
            self.observer.resolve_url("feat/pr-sidebar", {"target": "check", "id": "check-0"}),
            "https://github.com/octo/rex-sidebar/actions/runs/1",
        )
        self.assertEqual(
            self.observer.resolve_url("feat/pr-sidebar", {"target": "thread", "id": "PRRT_open"}),
            "https://github.com/octo/rex-sidebar/pull/42#discussion_r2",
        )
        self.assertEqual(
            self.observer.resolve_url("feat/pr-sidebar", {"target": "comment", "id": "conv-0"}),
            "https://github.com/octo/rex-sidebar/pull/42#issuecomment-1",
        )

        # Reject unsafe URLs
        for bad_url in ("http://example.com/pr/1", "javascript:alert(1)", "https://example.com/a b", "https:///nohost"):
            with self.subTest(bad_url=bad_url), self.assertRaises(pull_request.PullRequestError):
                pull_request._validate_https_url(bad_url)

    def test_build_prompt_intents(self):
        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(_sample_pr_json()))
            return _completed(stdout=json.dumps(_sample_graphql_threads()))

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, include_details=True)

        p1 = self.observer.build_prompt("feat/pr-sidebar", {"intent": "fix-checks"})
        self.assertIn("PR #42", p1)
        self.assertIn("unit-tests", p1)

        p2 = self.observer.build_prompt("feat/pr-sidebar", {"intent": "resolve-conflicts"})
        self.assertIn("PR #42", p2)
        self.assertIn("main", p2)

        p3 = self.observer.build_prompt("feat/pr-sidebar", {"intent": "address-thread", "id": "PRRT_open"})
        self.assertIn("workspace/worker.py:425", p3)
        self.assertIn("@alice", p3)

        p4 = self.observer.build_prompt("feat/pr-sidebar", {"intent": "address-all-comments"})
        self.assertIn("workspace/worker.py:425", p4)
        self.assertIn("Please fix the edge case.", p4)

        with self.assertRaises(pull_request.PullRequestError):
            self.observer.build_prompt("feat/pr-sidebar", {"intent": "unknown"})

    def test_detail_size_is_bounded_under_256kib(self):
        huge_body = "x" * (128 * 1024)
        huge_comments = [
            {
                "author": {"login": "bot"},
                "body": "y" * (16 * 1024),
                "createdAt": f"2026-12-18T02:{i:02d}:00Z",
                "url": f"https://github.com/octo/rex-sidebar/pull/42#issuecomment-{i}",
            }
            for i in range(60)
        ]
        payload = _sample_pr_json(body=huge_body, comments=huge_comments)

        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"]:
                return _completed(stdout="origin\n")
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(payload))
            return _completed(stdout=json.dumps({"data": {}}))

        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            detail = self.observer.fetch("/repo", "feat/pr-sidebar", "abc", self.env, include_details=True)
        serialized = json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLess(len(serialized), 256 * 1024)
        self.assertLessEqual(len(detail["body"].encode("utf-8")), 32 * 1024)

    def test_multi_repo_fetch_all_ordering_dedup_remote_matching_and_prompt(self):
        pr_primary = _sample_pr_json(
            number=10,
            title="Primary PR",
            url="https://github.com/org/main-repo/pull/10",
            headRefName="feat/primary",
            state="OPEN",
            updatedAt="2026-12-18T02:00:00Z",
        )
        pr_tracked_merged = _sample_pr_json(
            number=77,
            title="Merged Hook PR",
            url="https://github.com/org/b2b_agent/pull/77",
            headRefName="feat/old",
            state="MERGED",
            updatedAt="2026-12-18T01:00:00Z",
        )
        pr_tracked_open_local = _sample_pr_json(
            number=78,
            title="Open Local Repo PR",
            url="https://github.com/org/b2b_agent/pull/78",
            headRefName="feat/new",
            state="OPEN",
            updatedAt="2026-12-18T02:30:00Z",
        )
        pr_tracked_open = _sample_pr_json(
            number=88,
            title="Open GHE PR",
            url="https://git.corp.example.com/team/service/pull/88",
            headRefName="feat/service",
            state="OPEN",
            updatedAt="2026-12-18T03:00:00Z",
        )
        pr_child = _sample_pr_json(
            number=5,
            title="Child Feature PR",
            url="https://github.com/org/child-feat/pull/5",
            headRefName="feat/child",
            state="OPEN",
            updatedAt="2026-12-18T02:10:00Z",
        )

        def fake_run(args, **kwargs):
            cwd = kwargs.get("cwd") or ""
            if args[:3] == ["git", "--no-pager", "remote"] and "-v" not in args:
                return _completed(stdout="origin\n")
            if args[:4] == ["git", "--no-pager", "remote", "-v"]:
                if cwd.endswith("/b2b_agent"):
                    return _completed(stdout="origin\tgit@github.com:org/b2b_agent.git (fetch)\n")
                return _completed(stdout="")
            if args[:3] == ["git", "--no-pager", "symbolic-ref"]:
                if cwd.endswith("/child-main"):
                    return _completed(stdout="main\n")
                if cwd.endswith("/child-feat"):
                    return _completed(stdout="feat/child\n")
                if cwd.endswith("/b2b_agent"):
                    return _completed(stdout="other-branch\n")
                return _completed(stdout="feat/primary\n")
            if args[:3] == ["gh", "pr", "view"]:
                if "https://github.com/org/b2b_agent/pull/77" in args:
                    return _completed(stdout=json.dumps(pr_tracked_merged))
                if "https://github.com/org/b2b_agent/pull/78" in args:
                    return _completed(stdout=json.dumps(pr_tracked_open_local))
                if "https://git.corp.example.com/team/service/pull/88" in args:
                    return _completed(stdout=json.dumps(pr_tracked_open))
                if "https://github.com/org/main-repo/pull/10" in args:
                    raise AssertionError("Primary PR URL should be deduplicated")
                if cwd.endswith("/main-repo"):
                    return _completed(stdout=json.dumps(pr_primary))
                if cwd.endswith("/child-feat"):
                    return _completed(stdout=json.dumps(pr_child))
                if cwd.endswith("/child-main"):
                    raise AssertionError("Child repo on main branch must not be polled")
                return _completed(stderr="no pull requests found", returncode=1)
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps({"data": {}}))
            raise AssertionError(f"unexpected command: {args} cwd={cwd}")

        targets = {
            "primary_root": "/ws/main-repo",
            "primary_branch": "feat/primary",
            "repo_roots": ["/ws/b2b_agent"],
            "child_roots": ["/ws/child-main", "/ws/child-feat"],
            "pr_urls": [
                "https://github.com/org/main-repo/pull/10",
                "https://github.com/org/b2b_agent/pull/77",
                "https://github.com/org/b2b_agent/pull/78",
                "https://git.corp.example.com/team/service/pull/88",
            ],
            "workspace_cwd": "/ws",
        }
        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            details = self.observer.fetch_all(targets, self.env, active_key="org/b2b_agent#78", include_details=True)

        # Merged PR #77 is omitted; order: primary -> open tracked -> child feature
        self.assertEqual([d["key"] for d in details], [
            "org/main-repo#10",
            "org/b2b_agent#78",
            "git.corp.example.com/team/service#88",
            "org/child-feat#5",
        ])
        self.assertEqual([s["key"] for s in self.observer.cached_summaries()], [
            "org/main-repo#10",
            "org/b2b_agent#78",
            "git.corp.example.com/team/service#88",
            "org/child-feat#5",
        ])
        # b2b_agent#78 matched checkoutRoot via git remote -v even though branch switched!
        b2b = self.observer.cached_detail_by_key("org/b2b_agent#78")
        self.assertEqual(b2b["repo"], "b2b_agent")
        self.assertEqual(b2b["repoFullName"], "org/b2b_agent")
        self.assertTrue(b2b["checkoutRoot"].endswith("/b2b_agent"))

        # resolve_url and build_prompt support prKey and include repoFullName + local checkout
        self.assertEqual(
            self.observer.resolve_url("", {"prKey": "git.corp.example.com/team/service#88"}),
            "https://git.corp.example.com/team/service/pull/88",
        )
        prompt = self.observer.build_prompt("org/b2b_agent#78", {"intent": "fix-checks"}, workspace_cwd="/ws")
        self.assertIn("org/b2b_agent PR #78", prompt)
        self.assertIn("(local checkout:", prompt)

    def test_git_push_and_gh_pr_one_shot_probe_watermark(self):
        gh_calls = []
        pr_response = {"value": None}

        def fake_run(args, **kwargs):
            if args[:3] == ["git", "--no-pager", "remote"] and "-v" not in args:
                return _completed(stdout="origin\n")
            if args[:3] == ["git", "--no-pager", "symbolic-ref"]:
                return _completed(stdout="feat/push-test\n")
            if args[:3] == ["gh", "pr", "view"]:
                gh_calls.append(args)
                if pr_response["value"] is None:
                    return _completed(stderr="no pull requests found", returncode=1)
                return _completed(stdout=json.dumps(pr_response["value"]))
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps({"data": {}}))
            raise AssertionError(f"unexpected command: {args}")

        targets = {
            "session_token": "sess-1",
            "pr_urls": [],
            "probe_repos": ["/ws/repo-a"],
            "repo_modes": {"/ws/repo-a": "git_push"},
            "wake_at": 100.0,
            "workspace_cwd": "/ws",
        }
        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            # 1. git_push with no PR probes once and does not bind; subsequent poll does not re-probe
            self.assertEqual(self.observer.fetch_all(targets, self.env), [])
            self.assertEqual(len(gh_calls), 1)
            self.assertIsNone(self.observer.poll_interval())

            gh_calls.clear()
            self.assertEqual(self.observer.fetch_all(targets, self.env), [])
            self.assertEqual(len(gh_calls), 0)

            # 2. git_push with merged PR at new wake_at does NOT bind
            pr_response["value"] = _sample_pr_json(
                number=11, state="MERGED", headRefName="feat/push-test",
                url="https://github.com/org/repo-a/pull/11",
            )
            targets["wake_at"] = 105.0
            self.assertEqual(self.observer.fetch_all(targets, self.env), [])
            self.assertEqual(len(gh_calls), 1)
            self.assertIsNone(self.observer.poll_interval())

            # 3. git_push with OPEN PR binds it (single gh pr view, no duplicate in Step 3)
            gh_calls.clear()
            pr_response["value"] = _sample_pr_json(
                number=12, state="OPEN", headRefName="feat/push-test",
                url="https://github.com/org/repo-a/pull/12",
                statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            targets["wake_at"] = 110.0
            details = self.observer.fetch_all(targets, self.env)
            self.assertEqual(len(gh_calls), 1)
            self.assertEqual([d["key"] for d in details], ["org/repo-a#12"])
            self.assertEqual(self.observer.poll_interval(), 45.0)

    def test_progressive_backoff_and_error_backoff(self):
        pr_state = {
            "payload": _sample_pr_json(
                number=42, state="OPEN",
                url="https://github.com/octo/rex-sidebar/pull/42",
                statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": ""}],
            ),
            "fail": False,
        }

        def fake_run(args, **kwargs):
            if args[:3] == ["gh", "pr", "view"]:
                if pr_state["fail"]:
                    return _completed(stderr="HTTP 502 Bad Gateway", returncode=1)
                return _completed(stdout=json.dumps(pr_state["payload"]))
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps({"data": {}}))
            return _completed(stdout="")

        targets = {
            "session_token": "sess-backoff",
            "pr_urls": ["https://github.com/octo/rex-sidebar/pull/42"],
            "probe_repos": [],
            "repo_modes": {},
            "wake_at": 10.0,
            "workspace_cwd": "/ws",
        }
        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            # Pending checks -> 20.0s
            self.observer.fetch_all(targets, self.env)
            self.assertEqual(self.observer.poll_interval(), 20.0)

            # Settled checks (changed fingerprint) -> 45.0s
            pr_state["payload"] = _sample_pr_json(
                number=42, state="OPEN",
                url="https://github.com/octo/rex-sidebar/pull/42",
                statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            self.observer.fetch_all(targets, self.env)
            self.assertEqual(self.observer.poll_interval(), 45.0)

            # Unchanged polls back off: 67.5 -> 101.2 -> 151.9 -> 180.0 -> 180.0
            expected = [67.5, 101.2, 151.9, 180.0, 180.0]
            for want in expected:
                self.observer.fetch_all(targets, self.env)
                self.assertEqual(self.observer.poll_interval(), want)

            # Hook wake / reset_backoff resets interval back to 45.0
            self.observer.reset_backoff()
            self.assertEqual(self.observer.poll_interval(), 45.0)

            # Transient errors back off: 60 -> 120 -> 240 -> 300 -> 300
            pr_state["fail"] = True
            for want in (60.0, 120.0, 240.0, 300.0, 300.0):
                self.observer.fetch_all(targets, self.env)
                self.assertEqual(self.observer.poll_interval(), want)

            # Recovery resets error streak
            pr_state["fail"] = False
            pr_state["payload"] = _sample_pr_json(
                number=42, state="OPEN", updatedAt="2026-12-18T03:00:00Z",
                url="https://github.com/octo/rex-sidebar/pull/42",
                statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            self.observer.fetch_all(targets, self.env)
            self.assertEqual(self.observer.poll_interval(), 45.0)

    def test_multi_pr_merge_freeze_and_session_reset(self):
        pr42 = _sample_pr_json(
            number=42, state="MERGED", title="Merged PR",
            url="https://github.com/org/alpha/pull/42",
            statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        )
        pr88 = _sample_pr_json(
            number=88, state="OPEN", title="Open PR",
            url="https://github.com/org/beta/pull/88",
            statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        )
        polled_urls = []

        def fake_run(args, **kwargs):
            if args[:3] == ["gh", "pr", "view"]:
                url = args[3]
                polled_urls.append(url)
                if url.endswith("/42"):
                    return _completed(stdout=json.dumps(pr42))
                if url.endswith("/88"):
                    return _completed(stdout=json.dumps(pr88))
                return _completed(stderr="no pull requests found", returncode=1)
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps({"data": {}}))
            return _completed(stdout="")

        targets = {
            "session_token": "sess-A",
            "pr_urls": [
                "https://github.com/org/alpha/pull/42",
                "https://github.com/org/beta/pull/88",
            ],
            "probe_repos": [],
            "repo_modes": {},
            "wake_at": 10.0,
            "workspace_cwd": "/ws",
        }
        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            # Initial fetch checks both #42 and #88, hides merged #42 by default, shows open #88
            details = self.observer.fetch_all(targets, self.env)
            self.assertEqual([d["key"] for d in details], ["org/beta#88"])
            self.assertEqual([s["key"] for s in self.observer.cached_summaries()], ["org/beta#88"])
            # When show_merged is enabled, open #88 comes first and frozen merged #42 appears after it
            with_merged = self.observer.cached_summaries(include_merged=True)
            self.assertEqual([(s["key"], s["state"]) for s in with_merged], [
                ("org/beta#88", "open"),
                ("org/alpha#42", "merged"),
            ])
            self.assertEqual(self.observer.cached_detail_by_key("org/alpha#42")["state"], "merged")
            self.assertEqual(len(polled_urls), 2)
            self.assertEqual(self.observer.poll_interval(), 45.0)

            # Background poll skips merged #42 (remembered in _merged_pr_urls), still polls open #88
            polled_urls.clear()
            details = self.observer.fetch_all(targets, self.env, force=False)
            self.assertEqual(polled_urls, ["https://github.com/org/beta/pull/88"])
            self.assertEqual([d["key"] for d in details], ["org/beta#88"])

            # Force poll also never re-fetches already-merged #42
            polled_urls.clear()
            self.observer.fetch_all(targets, self.env, force=True)
            self.assertEqual(polled_urls, ["https://github.com/org/beta/pull/88"])

            # Once #88 also merges, it is removed from summaries and poll_interval returns None
            pr88["state"] = "MERGED"
            self.assertEqual(self.observer.fetch_all(targets, self.env, force=False), [])
            self.assertEqual(self.observer.cached_summaries(), [])
            self.assertIsNone(self.observer.poll_interval(detail_open=False))
            self.assertIsNone(self.observer.poll_interval(detail_open=True))

            # New session_token resets bound PRs completely
            new_targets = {
                "session_token": "sess-B",
                "pr_urls": [],
                "probe_repos": [],
                "repo_modes": {},
                "wake_at": 20.0,
                "workspace_cwd": "/ws",
            }
            self.assertEqual(self.observer.fetch_all(new_targets, self.env), [])
            self.assertEqual(self.observer.cached_summaries(), [])

    def test_author_ownership_filters_out_other_users_prs_and_caches_ignored(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            gh_dir = Path(tmp)
            (gh_dir / "hosts.yml").write_text(
                "github.com:\n"
                "    git_protocol: https\n"
                "    users:\n"
                "        HanryYu:\n"
                "            oauth_token: gho_redacted\n"
                "    user: HanryYu\n"
                "git.corp.example.com:\n"
                "    users:\n"
                "        henry-corp:\n"
                "            oauth_token: gho_corp\n",
                encoding="utf-8",
            )
            env = {"PATH": "/usr/bin:/bin", "GH_CONFIG_DIR": str(gh_dir)}

            own_pr = _sample_pr_json(
                number=100, title="My own PR", author={"login": "hanryyu"},
                url="https://github.com/beejmaxx/awesome-rex/pull/100",
                statusCheckRollup=[{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            )
            other_pr = _sample_pr_json(
                number=99, title="Someone else PR", author={"login": "yuyongyan29-dev"},
                url="https://github.com/beejmaxx/awesome-rex/pull/99",
            )
            corp_own_pr = _sample_pr_json(
                number=7, title="Corp PR", author={"login": "henry-corp"},
                url="https://git.corp.example.com/team/app/pull/7",
            )

            fetched_urls = []

            def fake_run(args, **kwargs):
                if args[:3] == ["git", "--no-pager", "remote"]:
                    return _completed(stdout="origin\n")
                if args[:3] == ["gh", "pr", "view"]:
                    if len(args) > 3 and args[3].startswith("https://"):
                        url = args[3]
                        fetched_urls.append(url)
                        if url.endswith("/100"):
                            return _completed(stdout=json.dumps(own_pr))
                        if url.endswith("/99"):
                            return _completed(stdout=json.dumps(other_pr))
                        if url.endswith("/7"):
                            return _completed(stdout=json.dumps(corp_own_pr))
                    return _completed(stdout=json.dumps(other_pr))
                if args[:3] == ["gh", "api", "graphql"]:
                    return _completed(stdout=json.dumps({"data": {}}))
                return _completed(stdout="")

            targets = {
                "session_token": "sess-own",
                "pr_urls": [
                    "https://github.com/beejmaxx/awesome-rex/pull/99",
                    "https://github.com/beejmaxx/awesome-rex/pull/100",
                    "https://git.corp.example.com/team/app/pull/7",
                ],
                "probe_repos": [],
                "repo_modes": {},
                "wake_at": 10.0,
                "workspace_cwd": "/ws",
            }
            with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
                 mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
                # fetch() rejects someone else's PR on checkout branch
                self.assertIsNone(self.observer.fetch("/repo", "feat/pr-sidebar", "abc", env))

                # fetch_all() keeps only HanryYu & henry-corp PRs, drops #99
                details = self.observer.fetch_all(targets, env)
                self.assertEqual([d["key"] for d in details], [
                    "beejmaxx/awesome-rex#100",
                    "git.corp.example.com/team/app#7",
                ])

                # Subsequent poll must NOT re-fetch rejected foreign PR #99
                fetched_urls.clear()
                self.observer.fetch_all(targets, env)
                self.assertNotIn("https://github.com/beejmaxx/awesome-rex/pull/99", fetched_urls)
                self.assertIn("https://github.com/beejmaxx/awesome-rex/pull/100", fetched_urls)

    def test_deleted_worktree_cwd_falls_back_for_bound_urls_and_skips_missing_probe_repo(self):
        deleted_dir = "/tmp/rex-sidebar-definitely-missing-worktree-a05a"
        pr42 = _sample_pr_json(
            number=42, title="Worktree PR",
            url="https://github.com/octo/rex-sidebar/pull/42",
        )
        seen_cwds = []

        def fake_run(args, **kwargs):
            cwd = kwargs.get("cwd")
            seen_cwds.append((args[:3], cwd))
            if cwd == deleted_dir:
                raise FileNotFoundError(2, "No such file or directory", deleted_dir)
            if args[:3] == ["gh", "pr", "view"]:
                return _completed(stdout=json.dumps(pr42))
            if args[:3] == ["gh", "api", "graphql"]:
                return _completed(stdout=json.dumps({"data": {}}))
            return _completed(stdout="")

        targets = {
            "session_token": "sess-deleted-wt",
            "pr_urls": ["https://github.com/octo/rex-sidebar/pull/42"],
            "probe_repos": [deleted_dir],
            "repo_modes": {deleted_dir: "gh_pr"},
            "wake_at": 10.0,
            "workspace_cwd": deleted_dir,
        }
        with mock.patch.object(pull_request.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pull_request.subprocess, "run", side_effect=fake_run):
            details = self.observer.fetch_all(targets, self.env, force=True)
        self.assertEqual([d["key"] for d in details], ["octo/rex-sidebar#42"])
        self.assertEqual(details[0]["error"], "")
        self.assertTrue(any(cmd == ["gh", "pr", "view"] and cwd != deleted_dir for cmd, cwd in seen_cwds))


if __name__ == "__main__":
    unittest.main()
