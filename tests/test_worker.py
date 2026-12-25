"""Private transport/project behavior, without Rex UI or model requests.

The parent runs these tests only after integrating the Lua cutover.
"""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import selectors
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

HERE = Path(__file__).resolve().parents[1] / "workspace"
sys.path.insert(0, str(HERE))
try:
    SPEC = importlib.util.spec_from_file_location("rex_workspace_worker", HERE / "worker.py")
    worker = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(worker)
finally:
    sys.path.pop(0)


def private_write(path, value):
    raw = json.dumps(value).encode() if not isinstance(value, bytes) else value
    with open(path, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)


class Fixture(unittest.TestCase):
    def setUp(self):
        # Keep AF_UNIX paths below Darwin's sun_path limit.
        temporary = tempfile.TemporaryDirectory(prefix="rww-", dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.scan = self.base / "scan"
        self.scan.mkdir(mode=0o700)
        self.repo = self.base / "repo"
        self.repo.mkdir(mode=0o700)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(REX_WORKSPACE_SCAN_DIR=str(self.scan), REX_WORKSPACE_STATE_DIR=str(self.base / "state"),
                           XDG_CONFIG_HOME=str(self.base / "config"), OMP_CONFIG_SYNC="0", PYTHONDONTWRITEBYTECODE="1",
                           GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Worker test",
                           GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_NAME="Worker test",
                           GIT_COMMITTER_EMAIL="test@example.invalid")
        patch = mock.patch.dict(os.environ, environment, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.source = self.make_source()
        self.root = self.source[0]
        self.events = []
        self.watcher = worker.Watcher(HERE, emit=self.events.append)
        self.addCleanup(self.watcher.close)

    def make_source(self, anchor="anchor", cwd=None, agents=None, parent=None):
        root = (parent or self.scan) / ("rsv-%s-%s-%s" % (os.getuid(), os.getpid(), worker.digest(anchor)[:10]))
        root.mkdir(mode=0o700)
        source = {"v": 3, "pid": os.getpid(), "session": "session", "anchor": anchor, "sessionId": "main-session",
                  "sessionFile": str(self.base / "main.jsonl"), "ompExecutable": sys.executable,
                  "taskId": "current-task",
                  "main": {"state": "working", "intent": "", "cwd": str(cwd or self.repo), "startedAt": 1},
                  "agents": agents or [], "closed": False, "display": {"action": "show", "seq": 1, "width": 25}}
        private_write(root / "root.json", source)
        return root, source

    def save(self, source=None, root=None):
        private_write((root or self.root) / "root.json", source or self.source[1])


    def pump(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.watcher.project_tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("asynchronous project result timed out")

    def observe(self):
        self.watcher.scan()
        self.watcher.command({"type": "observe", "root": str(self.root)})
        slot = self.watcher.roots[str(self.root)]["project"]
        patch = mock.patch.object(slot.project, "_servers", return_value=([], []))
        patch.start()
        self.addCleanup(patch.stop)
        self.pump(lambda: bool(slot.snapshot))
        return slot

    def action(self, request):
        start = len(self.events)
        self.watcher.command({"type": "project", "root": str(self.root), "request": request})
        self.pump(lambda: any(event["type"] == "response" for event in self.events[start:]))
        return next(event["event"] for event in self.events[start:] if event["type"] == "response")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def repository(self, cwd=None):
        cwd = cwd or self.repo
        self.git("init", "--initial-branch=topic", cwd=cwd)
        (cwd / "tracked").write_text("baseline\n")
        self.git("add", "tracked", cwd=cwd)
        self.git("commit", "-m", "initial", cwd=cwd)


class PreferencesTests(Fixture):
    def test_upgrade_preserves_prior_choices_and_enables_only_the_new_providers(self):
        path = self.watcher.state / worker.PREFERENCES_NAME
        previous = {"v": 1, "autoShow": ["agy", "pi"], "editor": "zed", "entries": ["changes"]}
        private_write(path, previous)
        upgraded = worker.read_preferences(self.watcher.state, ensure_file=True)
        self.assertEqual(upgraded, {
            "v": 7, "autoShow": ["claude", "opencode", "pi", "agy"],
            "editor": "zed", "entries": ["changes", "history", "pr"], "historyLimit": "30",
            "defaultExpanded": list(worker.DEFAULT_EXPANDED), "uiMode": "native",
            "showMergedPrs": False,
        })
        self.assertEqual(worker.read_json(path), upgraded)
        muted = dict(upgraded, autoShow=["opencode", "pi", "agy"])
        private_write(path, muted)
        self.assertEqual(worker.read_preferences(self.watcher.state), muted)

    def test_upgrade_v2_to_v3_adds_pr_entry_without_resetting_user_choices(self):
        path = self.watcher.state / worker.PREFERENCES_NAME
        previous = {"v": 2, "autoShow": ["claude"], "editor": "cursor", "entries": ["editor", "changes", "tasks"]}
        private_write(path, previous)
        upgraded = worker.read_preferences(self.watcher.state, ensure_file=True)
        self.assertEqual(upgraded, {
            "v": 7,
            "autoShow": ["claude"],
            "editor": "cursor",
            "entries": ["editor", "changes", "history", "pr", "tasks"],
            "historyLimit": "30",
            "defaultExpanded": list(worker.DEFAULT_EXPANDED),
            "uiMode": "native",
            "showMergedPrs": False,
        })
        self.assertEqual(worker.read_json(path), upgraded)
        disabled_pr = dict(upgraded, entries=["editor", "changes", "tasks"])
        private_write(path, disabled_pr)
        self.assertEqual(worker.read_preferences(self.watcher.state), disabled_pr)

    def test_v4_gains_history_limit_30_and_the_choice_can_change(self):
        path = self.watcher.state / worker.PREFERENCES_NAME
        previous = {"v": 4, "autoShow": ["claude"], "editor": "ghostty", "entries": ["history"]}
        private_write(path, previous)
        upgraded = worker.read_preferences(self.watcher.state, ensure_file=True)
        self.assertEqual(upgraded["v"], 7)
        self.assertEqual(upgraded["showMergedPrs"], False)
        self.assertEqual(upgraded["editor"], "app:Ghostty")
        self.assertEqual(upgraded["historyLimit"], "30")
        self.assertEqual(upgraded["uiMode"], "native")
        self.assertEqual(upgraded["defaultExpanded"], list(worker.DEFAULT_EXPANDED))
        self.assertEqual(upgraded["entries"], ["history"])
        updated = worker.update_preference(self.watcher.state, "set-history-limit", "60")
        self.assertEqual(updated["historyLimit"], "60")
        self.assertEqual(worker.read_json(path)["historyLimit"], "60")
        with self.assertRaises(ValueError):
            worker.update_preference(self.watcher.state, "set-history-limit", "45")

        # UI mode, defaultExpanded, and custom app/cmd editors
        updated = worker.update_preference(self.watcher.state, "set-ui-mode", "tui")
        self.assertEqual(updated["uiMode"], "tui")
        updated = worker.update_preference(self.watcher.state, "set-expanded", ["history", "pr"])
        self.assertEqual(updated["defaultExpanded"], ["pr", "history"])
        updated = worker.update_preference(self.watcher.state, "toggle-expanded", "history")
        updated = worker.update_preference(self.watcher.state, "toggle-show-merged-prs", "showMergedPrs")
        self.assertTrue(updated["showMergedPrs"])
        updated = worker.update_preference(self.watcher.state, "toggle-show-merged-prs", "showMergedPrs")
        self.assertFalse(updated["showMergedPrs"])
        self.assertEqual(updated["defaultExpanded"], ["pr"])
        updated = worker.update_preference(self.watcher.state, "set-editor", "app:Grok Build")
        self.assertEqual(updated["editor"], "app:Grok Build")
        updated = worker.update_preference(self.watcher.state, "set-editor", "cmd:nvim-qt")
        self.assertEqual(updated["editor"], "cmd:nvim-qt")
        with self.assertRaises(ValueError):
            worker.update_preference(self.watcher.state, "set-editor", "cmd:rm -rf /")
        with self.assertRaises(ValueError):
            worker.update_preference(self.watcher.state, "set-ui-mode", "unknown")


class SecurityTests(Fixture):
    def test_generic_providers_keep_real_script_execution_logs_and_changes(self):
        self.repository()
        (self.repo / "tracked").write_text("generic change\n")
        for provider in ("omp-cli", "codex", "agy", "claude", "opencode"):
            with self.subTest(provider=provider):
                root, source = self.make_source(provider)
                source["provider"] = provider
                source.pop("ompExecutable")
                source.pop("sessionFile")
                self.save(source, root)
                _, source = worker.validate_source(root)
                slot = worker.ProjectSlot(source, root, 1)
                self.addCleanup(slot.project.close)
                self.assertIn("+generic change", slot.project.diff())
                release = self.base / (provider + "-release")
                code = ("import pathlib,time\nprint(%r, flush=True)\np=pathlib.Path(%r)\n"
                        "while not p.exists(): time.sleep(0.01)\n") % (provider, str(release))
                command = "exec " + shlex.quote(sys.executable) + " -c " + shlex.quote(code)
                revision = slot.project.script_snapshot()["project"]["revision"]
                selected = slot.project.set_scripts([{"name": "Run", "command": command}], revision)
                script_id = selected["scripts"][0]["id"]
                slot.project.run_script(script_id)
                run = slot.project.open_task(script_id)
                try:
                    self.pump(lambda: provider in slot.project.task_snapshot(run)["text"])
                    snapshot = slot.project.task_snapshot(run)
                    self.assertEqual(snapshot["state"], "running")
                    self.assertEqual(snapshot["cwd"], str(self.repo))
                    self.assertTrue(Path(snapshot["logFile"]).is_relative_to(root))
                    self.assertEqual(stat.S_IMODE(Path(snapshot["logFile"]).stat().st_mode), 0o600)
                finally:
                    release.touch()
                    run["child"].wait(timeout=5)
                self.assertEqual(slot.project.task_snapshot(run)["exitCode"], 0)

    def test_generic_providers_require_no_omp_runtime_and_reject_native_features(self):
        for provider in ("omp-cli", "codex", "agy"):
            with self.subTest(provider=provider):
                root, source = self.make_source(provider)
                source["provider"] = provider
                source.pop("ompExecutable")
                source.pop("sessionFile")
                self.save(source, root)
                _, accepted = worker.validate_source(root)
                self.assertEqual(accepted["provider"], provider)
                slot = worker.ProjectSlot(accepted, root, 1)
                try:
                    self.assertIsNone(slot.project.omp_executable)
                    with mock.patch.object(slot.project, "_run") as run:
                        self.assertEqual(slot.project._supervisor_rows(), ([], None))
                        run.assert_not_called()
                finally:
                    slot.project.close()
                source["capabilities"] = {"scriptCuration": True}
                self.save(source, root)
                with self.assertRaises(ValueError):
                    worker.validate_source(root)
                source["capabilities"] = {}
                source["agents"] = [{"id": "foreign"}]
                self.save(source, root)
                with self.assertRaises(ValueError):
                    worker.validate_source(root)

    def test_omp_action_routes_stock_source_without_crossing_provider_or_anchor(self):
        source = self.source[1]
        source["provider"] = "omp-cli"
        source.pop("ompExecutable")
        source.pop("sessionFile")
        self.save()
        self.watcher.scan()
        message = {"type": "request", "session": "session", "anchor": "anchor",
                   "provider": "omp", "view": "panel", "request": {"type": "show"}}
        self.watcher.target_request(message, None)
        self.assertEqual(self.events[-1]["root"], str(self.root))
        for field, value in (("provider", "codex"), ("anchor", "foreign")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.watcher.target_request(dict(message, **{field: value}), None)

    def test_installation_paths_are_isolated_and_explicit_state_wins(self):
        module = self.base / "installation" / "workspace"
        own_state = self.base / "installation" / "state"
        with mock.patch.dict(os.environ, {}, clear=True):
            watcher = worker.Watcher(module, emit=self.events.append)
            try:
                self.assertEqual(watcher.scan_dir, module.parent / "sources")
                self.assertEqual(watcher.state, own_state)
            finally:
                watcher.close()
        explicit = self.base / "explicit-state"
        self.assertEqual(worker.state_directory(module, override=explicit), explicit)

    def test_legacy_and_identity_mismatch_ignored_while_native_source_recovers(self):
        bad, source = self.make_source("legacy")
        source["v"] = 1
        self.save(source, bad)
        legacy, source = self.make_source("standalone")
        source["v"] = 2
        self.save(source, legacy)
        other, source = self.make_source("wrong")
        source["anchor"] = "another"
        self.save(source, other)
        self.watcher.scan()
        self.assertEqual(list(self.watcher.roots), [str(self.root)])
        self.assertEqual(self.events[0]["type"], "source")
        self.assertIsNone(self.events[0]["layout"])

    def test_missing_or_nonexecutable_runtime_is_not_adopted(self):
        executable = self.base / "retired-runtime"
        self.source[1]["ompExecutable"] = str(executable)
        self.save()
        self.watcher.scan()
        self.assertNotIn(str(self.root), self.watcher.roots)
        executable.write_text("not executable")
        executable.chmod(0o600)
        self.watcher.scan()
        self.assertNotIn(str(self.root), self.watcher.roots)
        executable.unlink()
        executable.symlink_to(self.base / "missing-target")
        self.watcher.scan()
        self.assertNotIn(str(self.root), self.watcher.roots)

    def test_root_symlink_and_permissive_directory_rejected(self):
        alias = self.scan / ("rsv-%s-%s-%s" % (os.getuid(), os.getpid(), worker.digest("alias")[:10]))
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            worker.validate_source(alias)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            worker.validate_source(self.root)

    def test_source_symlink_fifo_and_permissions_rejected_without_blocking(self):
        path = self.root / "root.json"
        original = path.read_bytes()
        path.unlink()
        target = self.base / "source"
        private_write(target, original)
        path.symlink_to(target)
        with self.assertRaises(OSError):
            worker.validate_source(self.root)
        path.unlink()
        os.mkfifo(path, 0o600)
        before = time.monotonic()
        with self.assertRaises(ValueError):
            worker.validate_source(self.root)
        self.assertLess(time.monotonic() - before, 0.5)
        path.unlink()
        private_write(path, original)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            worker.validate_source(self.root)

    def test_hardlinked_and_oversized_json_rejected(self):
        extra = self.root / "hardlink"
        os.link(self.root / "root.json", extra)
        with self.assertRaises(ValueError):
            worker.validate_source(self.root)
        extra.unlink()
        private_write(self.root / "root.json", b" " * (worker.FRAME_LIMIT + 1))
        with self.assertRaises(ValueError):
            worker.validate_source(self.root)

    def test_agent_from_a_different_task_is_rejected(self):
        self.source[1]["agents"] = [{
            "key": "agent:3", "id": "agent", "generation": 3,
            "sessionFile": str(self.base / "child.jsonl"), "taskId": "previous-task",
            "parentToolCallId": "call",
        }]
        self.save()
        with self.assertRaisesRegex(ValueError, "task ownership"):
            worker.validate_source(self.root)

    def test_native_omp_without_a_transcript_still_offers_project_controls(self):
        del self.source[1]["sessionFile"]
        self.source[1]["capabilities"] = {"scriptCuration": True}
        self.save()
        self.watcher.scan()
        self.assertEqual(self.events[-1]["source"]["capabilities"], {"scriptCuration": True})
        self.assertTrue((self.root / "control.sock").exists())
        self.source[1]["sessionFile"] = "relative-transcript.jsonl"
        self.save()
        self.watcher.scan()
        self.assertEqual(self.events[-1]["type"], "gone")


    def test_curation_mailbox_binds_live_source_and_is_private_exclusive_atomic(self):
        self.source[1]["capabilities"] = {"scriptCuration": True}
        self.save()
        self.watcher.scan()
        # Bind to the current native task even before the next observer scan.
        self.source[1]["taskId"] = "latest-task"
        self.save()
        with mock.patch.object(worker.subprocess, "Popen", side_effect=AssertionError("must not execute")):
            self.watcher.command({"type": "curate-scripts", "root": str(self.root)})
        path = self.root / "curation-request.json"
        request = worker.read_json(path)
        self.assertEqual(request, {"v": 1, "type": "curate-scripts", "id": request["id"],
                                  "pid": os.getpid(), "sessionId": "main-session", "anchor": "anchor",
                                  "cwd": str(self.repo), "taskId": "latest-task"})
        self.assertEqual(str(uuid.UUID(request["id"])), request["id"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.stat().st_nlink, 1)
        self.assertEqual(list(self.root.glob(".publish-*")), [])
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.watcher.command({"type": "curate-scripts", "root": str(self.root)})
        self.assertEqual(path.read_bytes(), original)

    def test_curation_rejects_old_closed_pending_and_changed_sources(self):
        self.watcher.scan()
        command = {"type": "curate-scripts", "root": str(self.root)}
        with self.assertRaisesRegex(ValueError, "new OMP session"):
            self.watcher.command(command)
        self.source[1]["capabilities"] = {"scriptCuration": True}
        for phase in ("queued", "running"):
            self.source[1]["scriptCuration"] = {"id": "existing", "phase": phase}
            self.save()
            with self.assertRaisesRegex(ValueError, "already pending"):
                self.watcher.command(command)
        self.source[1]["scriptCuration"] = {"id": "existing", "phase": "done"}
        self.source[1]["closed"] = True
        self.save()
        with self.assertRaisesRegex(ValueError, "ended"):
            self.watcher.command(command)
        self.source[1]["closed"] = False
        self.source[1]["sessionId"] = "replacement"
        self.save()
        with self.assertRaisesRegex(ValueError, "source changed"):
            self.watcher.command(command)
        self.assertFalse((self.root / "curation-request.json").exists())

    def test_curation_rejects_unsafe_roots_sources_and_existing_mailbox_targets(self):
        self.source[1]["capabilities"] = {"scriptCuration": True}
        self.save()
        outside = self.base / "outside-curation"
        private_write(outside, b"unchanged")
        mailbox = self.root / "curation-request.json"
        mailbox.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "already exists"):
            worker.request_script_curation(self.root)
        self.assertEqual(outside.read_bytes(), b"unchanged")
        mailbox.unlink()
        private_write(mailbox, {})
        mailbox.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "already exists"):
            worker.request_script_curation(self.root)
        self.assertEqual(stat.S_IMODE(mailbox.stat().st_mode), 0o644)
        mailbox.unlink()
        alias = self.base / self.root.name
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            worker.request_script_curation(alias)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            worker.request_script_curation(self.root)
        self.root.chmod(0o700)
        (self.root / "root.json").chmod(0o644)
        with self.assertRaises(ValueError):
            worker.request_script_curation(self.root)
        self.assertFalse(mailbox.exists())

    def test_curation_atomic_publication_does_not_overwrite_a_racing_request(self):
        self.source[1]["capabilities"] = {"scriptCuration": True}
        self.save()
        mailbox = self.root / "curation-request.json"
        link = worker.os.link
        def competing_link(source, destination, **kwargs):
            private_write(mailbox, {"id": "winner"})
            return link(source, destination, **kwargs)
        with mock.patch.object(worker.os, "link", side_effect=competing_link):
            with self.assertRaises(FileExistsError):
                worker.request_script_curation(self.root)
        self.assertEqual(worker.read_json(mailbox), {"id": "winner"})
        self.assertEqual(list(self.root.glob(".publish-*")), [])

    def test_publish_names_private_atomic_replacement_and_unknown_root(self):
        self.watcher.scan()
        outside = self.base / "outside"
        private_write(outside, b"untouched")
        (self.root / "view.json").symlink_to(outside)
        self.watcher.command({"type": "publish", "root": str(self.root), "name": "view.json", "data": {"v": 1}})
        self.assertEqual(outside.read_bytes(), b"untouched")
        self.assertFalse((self.root / "view.json").is_symlink())
        self.assertEqual(stat.S_IMODE((self.root / "view.json").stat().st_mode), 0o600)
        for name in ("../other", "root.json", "control.sock", "../curation-request.json", "nested/curation-request.json"):
            with self.assertRaises(ValueError):
                self.watcher.command({"type": "publish", "root": str(self.root), "name": name, "data": {}})
        with self.assertRaises(ValueError):
            self.watcher.command({"type": "publish", "root": str(self.base), "name": "view.json", "data": {}})

    def test_root_lock_competition_precedes_socket_creation_and_releases_on_gone_forget(self):
        fd = worker.lock_file(self.root, "workspace.lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.watcher.scan()
            self.assertNotIn(str(self.root), self.watcher.roots)
            self.assertFalse((self.root / "control.sock").exists())
        finally:
            os.close(fd)
        self.watcher.scan()
        self.assertIn(str(self.root), self.watcher.roots)
        self.assertEqual(stat.S_IMODE((self.root / "workspace.lock").stat().st_mode), 0o600)
        contender = worker.lock_file(self.root, "workspace.lock")
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.watcher.command({"type": "forget", "root": str(self.root)})
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.source[1]["closed"] = True
            self.save()
            self.watcher.scan()
            self.watcher.command({"type": "forget", "root": str(self.root)})
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)

    def test_gone_retains_final_publish_permission_until_forget(self):
        self.watcher.scan()
        self.source[1]["closed"] = True
        self.save()
        self.watcher.scan()
        self.assertEqual(self.events[-1]["type"], "gone")
        self.assertFalse((self.root / "control.sock").exists())
        self.watcher.command({"type": "publish", "root": str(self.root), "name": "workspace.json", "data": {"hidden": True}})
        self.assertTrue(worker.read_json(self.root / "workspace.json")["hidden"])
        self.watcher.command({"type": "forget", "root": str(self.root)})
        with self.assertRaises(ValueError):
            self.watcher.command({"type": "publish", "root": str(self.root), "name": "view.json", "data": {}})

    def test_live_foreign_socket_never_unlinked(self):
        self.watcher.scan()
        path = self.root / "control.sock"
        inode = path.stat().st_ino
        other = worker.Watcher(HERE, emit=lambda value: None)
        self.addCleanup(other.close)
        other.scan()
        self.assertNotIn(str(self.root), other.roots)
        self.assertEqual(path.stat().st_ino, inode)

    def test_global_request_routes_only_explicit_identity_or_persisted_owned_block(self):
        self.watcher.scan()
        layout = {"v": 2, "controller": "lua", "ompPid": os.getpid(), "session": "session", "anchor": "anchor",
                  "sessionId": "main-session", "panel": "panel", "detail": "detail", "preview": "preview"}
        private_write(self.root / "workspace.json", layout)
        for block in ("anchor", "panel", "detail", "preview"):
            self.watcher.target_request({"type": "request", "session": "session", "anchor": block,
                                         "view": "panel", "request": {"type": "show"}}, None)
            self.assertEqual(self.events[-1]["root"], str(self.root))
        for session, block in (("wrong", "panel"), ("session", "focused-guess")):
            with self.assertRaises(ValueError):
                self.watcher.target_request({"type": "request", "session": session, "anchor": block,
                                             "view": "panel", "request": {"type": "hide"}}, None)
        layout["sessionId"] = "stale"
        private_write(self.root / "workspace.json", layout)
        with self.assertRaises(ValueError):
            self.watcher.target_request({"type": "request", "session": "session", "anchor": "panel",
                                         "view": "panel", "request": {"type": "show"}}, None)

    def test_startup_recovery_includes_private_layout(self):
        private_write(self.root / "workspace.json", {"v": 2, "controller": "lua", "panel": "previous"})
        self.watcher.scan()
        self.assertEqual(self.events[0]["layout"]["panel"], "previous")


class AdoptionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.legacy = self.base / "legacy"
        self.legacy.mkdir(mode=0o700)
        patch = mock.patch.object(worker, "LEGACY_SOURCE_PARENT", self.legacy)
        patch.start()
        self.addCleanup(patch.stop)

    def legacy_source(self, anchor="legacy", provider="omp"):
        root, source = self.make_source(anchor, parent=self.legacy)
        if provider != "omp":
            source["provider"] = provider
            source["agentDir"] = str(self.base / "agents")
            self.save(source, root)
        return root, source

    def adopt(self, *roots):
        return worker.main(["adopt", "--module", str(HERE), "--state-dir", str(self.watcher.state),
                            "--scan-dir", str(self.scan), *(str(root) for root in roots)])

    def test_only_explicit_native_roots_merge_with_prefix_sources_and_persist(self):
        native, _ = self.legacy_source()
        codex, _ = self.legacy_source("legacy-codex", "codex")
        ignored, _ = self.legacy_source("not-opted-in")
        self.watcher.scan()
        self.assertEqual(set(self.watcher.roots), {str(self.root)})
        self.assertEqual(self.adopt(native), 0)
        self.assertEqual(self.adopt(codex, native), 0)
        manifest = self.watcher.state / worker.ADOPTED_ROOTS_NAME
        self.assertEqual(worker.read_json(manifest), {"v": 1, "roots": sorted((str(native), str(codex)))})
        self.assertEqual(stat.S_IMODE(manifest.stat().st_mode), 0o600)
        self.assertEqual(manifest.stat().st_nlink, 1)
        self.assertEqual(list(manifest.parent.glob(".adopt-*")), [])
        iterdir = Path.iterdir
        with mock.patch.object(Path, "iterdir", autospec=True, side_effect=iterdir) as listing:
            self.watcher.scan()
        self.assertEqual([call.args[0] for call in listing.call_args_list], [self.scan])
        self.assertEqual(set(self.watcher.roots), {str(self.root), str(native), str(codex)})
        self.assertNotIn(str(ignored), self.watcher.roots)
        self.watcher.scan({ignored})
        self.assertNotIn(str(ignored), self.watcher.roots)

    def test_restart_reloads_allowlist_and_the_same_native_workspace_layout(self):
        root, _ = self.legacy_source()
        layout = {"v": 2, "controller": "lua", "panel": "previous", "width": 31, "hidden": True}
        private_write(root / "workspace.json", layout)
        self.assertEqual(self.adopt(root), 0)
        for _ in range(2):
            events = []
            watcher = worker.Watcher(HERE, emit=events.append)
            try:
                watcher.scan()
                event = next(event for event in events if event.get("root") == str(root))
                self.assertEqual(event["layout"], layout)
                self.assertTrue((root / "control.sock").exists())
            finally:
                watcher.close()
            self.assertFalse((root / "control.sock").exists())
            self.assertEqual(worker.read_json(root / "workspace.json"), layout)

    def test_external_root_json_events_refresh_incrementally_and_rearm(self):
        root, source = self.legacy_source()
        ignored, _ = self.legacy_source("not-opted-in")
        self.assertEqual(self.adopt(root), 0)
        self.watcher.scan()
        source["display"]["seq"] += 1
        worker.atomic_json(root, "root.json", source)
        with mock.patch.object(self.watcher.events, "drain", return_value={root / "root.json"}):
            with mock.patch.object(self.watcher, "scan", wraps=self.watcher.scan) as scan:
                with mock.patch.object(self.watcher.events, "sync") as sync:
                    self.watcher.file_events()
        scan.assert_called_once_with({root})
        self.assertEqual(self.events[-1]["source"]["display"]["seq"], source["display"]["seq"])
        self.assertIn(root / "root.json", sync.call_args.args[0])
        self.assertNotIn(ignored, sync.call_args.args[0])

    def test_adopt_records_only_and_obeys_the_existing_workspace_lock(self):
        root, source = self.legacy_source()
        lock = worker.lock_file(root, "workspace.lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(worker, "connect_request", side_effect=AssertionError("no daemon adoption")):
                with mock.patch.object(worker.subprocess, "Popen", side_effect=AssertionError("must not start")):
                    self.assertEqual(self.adopt(root), 0)
            self.watcher.scan()
            self.assertNotIn(str(root), self.watcher.roots)
            self.assertFalse((root / "control.sock").exists())
        finally:
            os.close(lock)
        self.watcher.scan()
        self.assertTrue(self.watcher.roots[str(root)]["active"])
        contender = worker.Watcher(HERE, emit=lambda event: None, state_dir=self.base / "other-state")
        try:
            private_write(contender.state / worker.ADOPTED_ROOTS_NAME, {"v": 1, "roots": [str(root)]})
            contender.scan()
            self.assertNotIn(str(root), contender.roots)
        finally:
            contender.close()
        source["closed"] = True
        self.save(source, root)
        self.watcher.scan({root})
        self.assertFalse(self.watcher.roots[str(root)]["active"])
        self.assertFalse((root / "control.sock").exists())
        self.assertEqual(self.events[-1], {"type": "gone", "root": str(root)})

    def test_dead_sources_are_not_adopted_or_mounted_after_restart(self):
        root, _ = self.legacy_source()
        self.assertEqual(self.adopt(root), 0)
        with mock.patch.object(worker, "alive", return_value=False):
            with self.assertRaisesRegex(ValueError, "ended"):
                worker.adopt(HERE, self.watcher.state, self.scan, [root])
            self.watcher.scan()
        self.assertNotIn(str(root), self.watcher.roots)
        self.assertFalse((root / "control.sock").exists())

    def test_adopt_rejects_legacy_versions_standalone_and_closed_snapshots_atomically(self):
        good, _ = self.legacy_source()
        root, original = self.legacy_source("invalid")
        invalid = [dict(original, v=version) for version in (1, 2)]
        invalid.extend(dict(original, provider=provider) for provider in ("omp-cli", "agy"))
        invalid.extend((dict(original, provider="codex", nativeExecutable=sys.executable),
                        dict(original, provider="codex"),
                        dict(original, closed=True),
                        dict(original, anchor="wrong")))
        for source in invalid:
            with self.subTest(source=source):
                self.save(source, root)
                with self.assertRaises(ValueError):
                    worker.adopt(HERE, self.watcher.state, self.scan, [good, root])
                self.assertFalse((self.watcher.state / worker.ADOPTED_ROOTS_NAME).exists())
        self.assertFalse((good / "control.sock").exists())

    def test_adopt_requires_canonical_private_direct_roots_and_absolute_options(self):
        root, _ = self.legacy_source()
        alias = self.legacy / "alias"
        alias.symlink_to(root, target_is_directory=True)
        parent_alias = self.base / "legacy-alias"
        parent_alias.symlink_to(self.legacy, target_is_directory=True)
        nested = self.legacy / "nested"
        nested.mkdir(mode=0o700)
        nested_root, _ = self.make_source("nested", parent=nested)
        for invalid in (root.name, alias, parent_alias / root.name, nested_root, self.root):
            with self.subTest(root=invalid), self.assertRaises((OSError, ValueError)):
                worker.adopt(HERE, self.watcher.state, self.scan, [invalid])
        for index in range(3):
            values = [HERE, self.watcher.state, self.scan]
            values[index] = "relative"
            with self.subTest(option=index), self.assertRaisesRegex(ValueError, "absolute"):
                worker.adopt(*values, [root])
        root.chmod(0o755)
        with self.assertRaises(ValueError):
            worker.adopt(HERE, self.watcher.state, self.scan, [root])
        root.chmod(0o700)
        lstat = Path.lstat
        def foreign_owner(path, **kwargs):
            if path == root:
                return mock.Mock(st_mode=stat.S_IFDIR | 0o700, st_uid=os.getuid() + 1)
            return lstat(path, **kwargs)
        with mock.patch.object(Path, "lstat", autospec=True, side_effect=foreign_owner):
            with self.assertRaisesRegex(ValueError, "owned"):
                worker.adopt(HERE, self.watcher.state, self.scan, [root])
        (root / "root.json").chmod(0o644)
        with self.assertRaises(ValueError):
            worker.adopt(HERE, self.watcher.state, self.scan, [root])

    def test_bad_allowlisted_roots_do_not_register_or_poison_matching(self):
        duplicate, _ = self.legacy_source("anchor")
        invalid, source = self.legacy_source("invalid", "codex")
        source["nativeExecutable"] = sys.executable
        self.save(source, invalid)
        self.assertEqual(self.adopt(duplicate), 0)
        private_write(self.watcher.state / worker.ADOPTED_ROOTS_NAME,
                      {"v": 1, "roots": [str(duplicate), str(invalid), str(self.scan), "relative", None]})
        self.watcher.scan()
        self.assertNotIn(str(invalid), self.watcher.roots)
        self.assertIn(str(duplicate), self.watcher.roots)
        private_write(duplicate / "root.json", {"v": 2})
        self.watcher.target_request({"type": "request", "session": "session", "anchor": "anchor",
                                     "view": "panel", "request": {"type": "show"}}, None)
        self.assertEqual(self.events[-1]["root"], str(self.root))
        self.assertEqual(self.events[-1]["type"], "request")

    def test_state_manifest_events_trigger_immediate_scan_and_pending_native_promotion(self):
        pending_root = worker.register_pending_native(
            HERE, self.watcher.state, self.scan, "session", "delayed-anchor", os.getpid())
        self.watcher.scan()
        self.assertIn(pending_root, self.watcher.pending_native)
        self.assertNotIn(str(pending_root), self.watcher.roots)
        with mock.patch.object(self.watcher.events, "sync") as sync:
            self.watcher.sync_events()
        self.assertIn(self.watcher.state, sync.call_args.args[0])

        # Bridge writes root.json later (e.g., after -r session picker).
        created, _ = self.legacy_source("delayed-anchor")
        self.assertEqual(created, pending_root)
        self.watcher.check_pending_native()
        self.assertIn(str(pending_root), self.watcher.roots)
        self.assertIn(pending_root, worker.read_adopted_roots(self.watcher.state))
        self.assertNotIn(pending_root, self.watcher.pending_native)
        self.assertTrue(any(event.get("type") == "source" and event.get("root") == str(pending_root)
                            and event.get("preserve_window") is True for event in self.events))

        # Updating adopted-roots.json wakes watcher via state directory event without waiting for 4s poll.
        direct, _ = self.legacy_source("immediate-adopted")
        self.assertEqual(self.adopt(direct), 0)
        with mock.patch.object(self.watcher.events, "drain", return_value={self.watcher.state}), \
                mock.patch.object(self.watcher.events, "sync"):
            self.watcher.file_events()
        self.assertIn(str(direct), self.watcher.roots)

    def test_pending_native_rejects_mismatched_identity_and_scan_conflicts(self):
        bad_root = worker.register_pending_native(
            HERE, self.watcher.state, self.scan, "other-session", "mismatch-anchor", os.getpid())
        created, _ = self.legacy_source("mismatch-anchor")
        self.assertEqual(created, bad_root)
        self.watcher.scan()
        self.assertNotIn(str(bad_root), self.watcher.roots)
        self.assertNotIn(bad_root, worker.read_adopted_roots(self.watcher.state))
        self.assertNotIn(bad_root, self.watcher.pending_native)

        # Anchor already has a managed scan_dir source ("anchor" from setUp).
        conflict_root = worker.register_pending_native(
            HERE, self.watcher.state, self.scan, "session", "anchor", os.getpid())
        self.legacy_source("anchor")
        self.watcher.scan()
        self.assertNotIn(str(conflict_root), self.watcher.roots)
        self.assertNotIn(conflict_root, worker.read_adopted_roots(self.watcher.state))
        self.assertNotIn(conflict_root, self.watcher.pending_native)


class ProjectWorkerTests(Fixture):
    def test_model_config_home_keeps_curated_commands_visible_to_a_different_observer_environment(self):
        model_config = self.base / "model-config"
        self.source[1]["configHome"] = str(model_config)
        self.save()
        saved = subprocess.run(
            [sys.executable, str(HERE / "worker.py"), "scripts", "--cwd", str(self.repo), "set", "--revision", "0"],
            input=json.dumps({"scripts": [{"name": "Build", "command": "printf build"}]}).encode(),
            env=dict(os.environ, XDG_CONFIG_HOME=str(model_config)), capture_output=True)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        slot = self.observe()
        self.assertEqual([row["label"] for row in slot.snapshot["scripts"]], ["Build"])
        self.assertEqual(slot.snapshot["scriptProject"]["config"], json.loads(saved.stdout)["project"]["config"])

    def test_large_real_diff_explicitly_marks_display_truncation(self):
        self.repository()
        (self.repo / "tracked").write_text("x" * 140000 + "\nUNSEEN-TAIL\n")
        slot = self.observe()
        complete = slot.project.diff()
        self.assertGreater(len(complete), 120000)
        response = self.action({"type": "diff"})
        self.assertEqual(response["type"], "diff")
        self.assertTrue(response["text"].startswith(complete[:120000]))
        self.assertTrue(response["text"][120000:].strip())
        self.assertNotIn("UNSEEN-TAIL", response["text"])

    def test_real_diff_and_staged_only_commit_are_visible_async_responses(self):
        self.repository()
        (self.repo / "tracked").write_text("staged\n")
        self.git("add", "tracked")
        (self.repo / "tracked").write_text("working\n")
        slot = self.observe()
        self.assertTrue(slot.snapshot["git"])
        self.assertEqual(slot.snapshot["branch"], "topic")
        self.assertEqual(slot.snapshot["changes"]["staged"], 1)
        response = self.action({"type": "diff"})
        self.assertEqual(response["type"], "diff")
        self.assertIn("+working", response["text"])
        response = self.action({"type": "commit", "message": "explicit message"})
        self.assertNotIn("error", response)
        slot.project.invalidate_git()
        slot.refresh_at = 0
        self.pump(lambda: slot.snapshot.get("history") and slot.snapshot["history"][0]["subject"] == "explicit message")
        shown = self.action({"type": "show-commit", "id": slot.snapshot["history"][0]["id"]})
        self.assertEqual(shown["type"], "diff")
        self.assertIn("explicit message", shown["title"])
        self.assertIn("+staged", shown["text"])
        with self.assertRaises(ValueError):
            self.watcher.command({"type": "project", "root": str(self.root), "request": {"type": "show-commit", "id": "a" * 40}})
        self.assertEqual(self.git("show", "HEAD:tracked"), b"staged\n")
        self.assertEqual((self.repo / "tracked").read_text(), "working\n")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), b"explicit message")

    def test_curated_script_execution_is_explicit_validated_and_survives_forget(self):
        slot = self.observe()
        marker = self.repo / "ran"
        command = "printf explicit > ran"
        revision = slot.project.script_snapshot()["project"]["revision"]
        slot.project.set_scripts([{"name": "Write", "command": command}], revision)
        self.assertFalse(marker.exists())
        slot.refresh_at = 0
        self.pump(lambda: bool(slot.snapshot.get("scripts")))
        identity = slot.snapshot["scripts"][0]["id"]
        with self.assertRaises(ValueError):
            self.watcher.command({"type": "project", "root": str(self.root), "request": {"type": "run-script", "id": "forged"}})
        self.assertNotIn("error", self.action({"type": "run-script", "id": identity}))
        self.pump(marker.exists)
        self.assertEqual(marker.read_text(), "explicit")
        self.watcher.command({"type": "forget", "root": str(self.root)})
        self.watcher.project_tick()
        self.assertEqual(marker.read_text(), "explicit")
        self.assertTrue(slot.project.config.exists())
        self.assertFalse((self.repo / "package.json").exists())

    def test_invalid_project_action_returns_error_without_worker_failure(self):
        self.observe()
        response = self.action({"type": "commit", "message": ""})
        self.assertTrue(response["error"])
        self.watcher.command({"type": "publish", "root": str(self.root), "name": "view.json", "data": {"alive": True}})
        self.assertTrue(worker.read_json(self.root / "view.json")["alive"])

    def test_blocked_real_git_hook_does_not_block_transport_and_stale_generation_is_discarded(self):
        self.repository()
        (self.repo / "tracked").write_text("next\n")
        self.git("add", "tracked")
        entered, release = self.base / "entered", self.base / "release"
        self.addCleanup(lambda: release.touch())
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\n: > %s\nwhile [ ! -f %s ]; do sleep 0.02; done\n" %
                        (shlex.quote(str(entered)), shlex.quote(str(release))))
        hook.chmod(0o700)
        old = self.observe()
        self.events.clear()
        self.watcher.command({"type": "project", "root": str(self.root), "request": {"type": "commit", "message": "old generation"}})
        self.pump(entered.exists)
        before = time.monotonic()
        self.watcher.command({"type": "publish", "root": str(self.root), "name": "view.json", "data": {"responsive": True}})
        replacement = self.base / "other-repo"
        replacement.mkdir(mode=0o700)
        self.source[1]["main"]["cwd"] = str(replacement)
        self.source[1]["sessionId"] = "new-session"
        self.save()
        self.watcher.scan()
        self.watcher.command({"type": "observe", "root": str(self.root)})
        new = self.watcher.roots[str(self.root)]["project"]
        with mock.patch.object(new.project, "_servers", return_value=([], [])):
            self.pump(lambda: bool(new.snapshot))
        self.assertLess(time.monotonic() - before, 3)
        self.assertNotEqual(old.generation, new.generation)
        release.touch()
        self.pump(lambda: not self.watcher.retired)
        self.assertFalse(any(event["type"] == "response" and "old generation" in event["event"].get("text", "") for event in self.events))
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), b"old generation")

    @unittest.skipUnless(shutil.which("lsof"), "real listener discovery requires lsof")
    def test_real_script_listener_is_reported_and_observer_close_does_not_kill_it(self):
        self.watcher.scan()
        self.watcher.command({"type": "observe", "root": str(self.root)})
        slot = self.watcher.roots[str(self.root)]["project"]
        marker = self.repo / "listener.json"
        code = ("import os,socket,time,json; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
                "open('listener.json','w').write(json.dumps([os.getpid(),s.getsockname()[1]])); time.sleep(30)")
        with mock.patch.object(slot.project, "_supervisor_rows", return_value=([], None)):
            self.pump(lambda: bool(slot.snapshot))
            command = "exec " + shlex.quote(sys.executable) + " -c " + shlex.quote(code)
            revision = slot.project.script_snapshot()["project"]["revision"]
            slot.project.set_scripts([{"name": "Listener", "command": command}], revision)
            slot.refresh_at = 0
            self.pump(lambda: bool(slot.snapshot.get("scripts")))
            identity = slot.snapshot["scripts"][0]["id"]
            self.action({"type": "run-script", "id": identity})
            children = list(slot.project._children)
            self.addCleanup(lambda: [(child.terminate(), child.wait(timeout=3)) for child in children if child.poll() is None])
            self.pump(marker.exists)
            pid, port = json.loads(marker.read_text())
            slot.refresh_at = 0
            self.pump(lambda: any(row["port"] == port and row["pid"] == pid for row in slot.snapshot.get("servers", [])))
            row = next(row for row in slot.snapshot["servers"] if row["port"] == port)
            self.assertEqual(row["status"], "listening")
            self.assertEqual(row["url"], "http://127.0.0.1:%s" % port)
            self.watcher.command({"type": "forget", "root": str(self.root)})
            self.watcher.project_tick()
            os.kill(pid, 0)
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass


class Daemon:
    def __init__(self, case):
        self.process = subprocess.Popen([sys.executable, str(HERE / "worker.py"), "watch", "--module", str(HERE)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=dict(os.environ))
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = bytearray()
        self.events = []
        case.addCleanup(self.close)
        self.ready = self.next("ready")

    def send(self, value):
        self.process.stdin.write(worker.encode(value))
        self.process.stdin.flush()

    def next(self, kind, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for index, event in enumerate(self.events):
                if event["type"] == kind:
                    return self.events.pop(index)
            for key, _ in self.selector.select(0.05):
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    raise AssertionError("daemon exited: " + self.process.stderr.read().decode())
                self.buffer.extend(data)
                while b"\n" in self.buffer:
                    line, _, rest = self.buffer.partition(b"\n")
                    self.buffer = bytearray(rest)
                    self.events.append(json.loads(line))
        raise AssertionError("daemon event timeout: " + kind)

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.selector.close()
        self.process.stdout.close()
        self.process.stderr.close()


class CliTests(Fixture):
    def test_request_uses_explicit_installation_socket_not_inherited_state(self):
        explicit = self.base / "explicit-state"
        worker.private_directory(explicit, create=True)
        with mock.patch.object(worker, "connect_request", return_value={"ok": True}) as connect:
            with mock.patch.object(sys, "stdin") as stdin:
                stdin.buffer.read.return_value = b'{"type":"show"}'
                code = worker.main(["request", "--module", str(HERE), "--state-dir", str(explicit),
                                    "--session", "session", "--anchor", "anchor",
                                    "--provider", "agy", "--view", "panel"])
        self.assertEqual(code, 0)
        self.assertEqual(connect.call_args.args[0], explicit / "control.sock")
        self.assertEqual(connect.call_args.args[1]["provider"], "agy")

    def cli(self, *args, input=None):
        return subprocess.run([sys.executable, str(HERE / "worker.py"), *args], input=input,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)

    def test_script_guide_is_available_without_a_checkout(self):
        guide = self.cli("scripts", "guide")
        self.assertEqual(guide.returncode, 0, guide.stderr)
        self.assertIn(b"discover", guide.stdout)
        self.assertIn(b"set --revision REVISION", guide.stdout)
        self.assertIn(b"Do not run any selected command", guide.stdout)
        self.assertFalse((self.base / "config").exists())
        missing_root = self.cli("scripts", "discover")
        self.assertEqual(missing_root.returncode, 2)
        self.assertIn(b"require --cwd", missing_root.stderr)

    def test_script_cli_lists_curated_only_and_discovers_without_execution(self):
        marker = self.repo / "not-executed"
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"build": "touch " + str(marker)}}))
        listed = self.cli("scripts", "--cwd", str(self.repo), "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        empty = json.loads(listed.stdout)
        self.assertEqual(empty["scripts"], [])
        self.assertIn("revision", empty["project"])
        discovered = self.cli("scripts", "--cwd", str(self.repo), "discover")
        self.assertEqual(discovered.returncode, 0, discovered.stderr)
        candidates = json.loads(discovered.stdout)
        self.assertEqual(candidates["scripts"], [])
        self.assertTrue(any(row["label"] == "build" for row in candidates["candidates"]))
        self.assertIn("errors", candidates)
        self.assertFalse(marker.exists())

    def test_script_cli_set_reads_json_and_rejects_stale_or_invalid_revision(self):
        (self.repo / "tools").mkdir()
        listed = self.cli("scripts", "--cwd", str(self.repo), "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        revision = json.loads(listed.stdout)["project"]["revision"]
        rows = [{"name": "Build", "command": "printf selected", "cwd": "tools"}]
        saved = self.cli("scripts", "--cwd", str(self.repo), "set", "--revision", str(revision),
                         input=json.dumps({"scripts": rows}).encode())
        self.assertEqual(saved.returncode, 0, saved.stderr)
        snapshot = json.loads(saved.stdout)
        self.assertEqual([row["label"] for row in snapshot["scripts"]], ["Build"])
        self.assertEqual(snapshot["scripts"][0]["cwd"], "tools")
        self.assertEqual(snapshot["scripts"][0]["executionCwd"], str(self.repo / "tools"))
        self.assertGreater(snapshot["project"]["revision"], revision)
        stale = self.cli("scripts", "--cwd", str(self.repo), "set", "--revision", str(revision),
                         input=b'{"scripts":[]}')
        self.assertNotEqual(stale.returncode, 0)
        current = snapshot["project"]["revision"]
        for invalid in ("-1", "not-an-integer"):
            result = self.cli("scripts", "--cwd", str(self.repo), "set", "--revision", invalid,
                              input=b'{"scripts":[]}')
            self.assertNotEqual(result.returncode, 0)
        result = self.cli("scripts", "--cwd", str(self.repo), "list")
        self.assertEqual(json.loads(result.stdout)["project"]["revision"], current)
        self.assertEqual(len(json.loads(result.stdout)["scripts"]), 1)
        cleared = self.cli("scripts", "--cwd", str(self.repo), "set", "--revision", str(current),
                           input=b'{"scripts":[]}')
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(json.loads(cleared.stdout)["scripts"], [])

    def test_script_cli_rejects_bad_json_rows_and_removed_add_command(self):
        listed = self.cli("scripts", "--cwd", str(self.repo), "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        revision = str(json.loads(listed.stdout)["project"]["revision"])
        for payload in (b"not-json", b"[]", b"{}", b'{"scripts":{}}', b'{"scripts":[],"extra":true}',
                        b'{"scripts":[{"name":"Build","command":"true","cwd":"../outside"}]}',
                        b'{"scripts":[{"name":"Build","command":false}]}',
                        b'{"scripts":[{"name":"Build","command":"true"},{"name":"Build","command":"false"}]}',
                        b"x" * (worker.FRAME_LIMIT + 1)):
            result = self.cli("scripts", "--cwd", str(self.repo), "set", "--revision", revision, input=payload)
            self.assertNotEqual(result.returncode, 0, payload[:100])
        removed = self.cli("scripts", "--cwd", str(self.repo), "add", "--name", "Build", "--command", "true")
        self.assertNotEqual(removed.returncode, 0)
        result = self.cli("scripts", "--cwd", str(self.repo), "list")
        self.assertEqual(json.loads(result.stdout)["scripts"], [])

    def test_malformed_and_oversized_stdin_do_not_poison_following_commands(self):
        daemon = Daemon(self)
        daemon.next("source")
        daemon.process.stdin.write(b"not-json\n" + b"x" * (worker.FRAME_LIMIT + 1) + b"\n")
        daemon.process.stdin.flush()
        daemon.send({"type": "publish", "root": str(self.root), "name": "view.json", "data": {"recovered": True}})
        event = daemon.next("response")
        self.assertTrue(event["event"]["error"])
        deadline = time.monotonic() + 3
        while not (self.root / "view.json").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(worker.read_json(self.root / "view.json")["recovered"])

    def test_ready_singleton_duplicate_exits_without_ready_and_leaves_owner_alive(self):
        daemon = Daemon(self)
        self.assertEqual(daemon.next("source")["root"], str(self.root))
        result = self.cli("watch", "--module", str(HERE))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIsNone(daemon.process.poll())
        state = worker.state_directory(HERE)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((state / "watch.lock").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((state / "control.sock").stat().st_mode), 0o600)

    def test_request_ack_routes_root_and_global_session_without_waiting_for_ui(self):
        daemon = Daemon(self)
        daemon.next("source")
        result = self.cli("request", "--root", str(self.root), "--view", "panel", input=b'{"type":"select","key":"agent:1"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        event = daemon.next("request")
        self.assertEqual(event["request"]["key"], "agent:1")  # Worker deliberately makes no selection decision.
        result = self.cli("request", "--session", "session", "--anchor", "anchor", "--view", "panel", input=b'{"type":"hide"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(daemon.next("request")["request"]["type"], "hide")
        result = self.cli("request", "--session", "session", "--anchor", "unknown", "--view", "panel", input=b'{"type":"show"}')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"no unique workspace", result.stderr)

    def test_stop_requests_shutdown_allows_final_publish_then_waits_for_release(self):
        daemon = Daemon(self)
        daemon.next("source")
        stop = subprocess.Popen([sys.executable, str(HERE / "worker.py"), "stop", "--module", str(HERE)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: stop.communicate(timeout=8))
        daemon.next("shutdown")
        self.assertIsNone(stop.poll())
        daemon.send({"type": "publish", "root": str(self.root), "name": "workspace.json", "data": {"hidden": True}})
        daemon.send({"type": "stop"})
        stdout, stderr = stop.communicate(timeout=8)
        self.assertEqual(stop.returncode, 0, stderr)
        self.assertTrue(worker.read_json(self.root / "workspace.json")["hidden"])
        self.assertEqual(daemon.process.wait(timeout=5), 0)
        self.assertFalse((self.root / "control.sock").exists())
        self.assertFalse((worker.state_directory(HERE) / "control.sock").exists())
        self.assertTrue(worker.alive(os.getpid()))

    def test_stdin_eof_releases_transport_without_marking_source_closed(self):
        daemon = Daemon(self)
        daemon.next("source")
        daemon.process.stdin.close()
        self.assertEqual(daemon.process.wait(timeout=5), 0)
        self.assertFalse(worker.read_json(self.root / "root.json")["closed"])
        self.assertFalse((self.root / "control.sock").exists())

    def test_stop_absent_is_noop_and_unsafe_state_is_not_chmodded(self):
        # Fixture owns another state directory; this CLI has never started.
        state = self.base / "not-started"
        with mock.patch.dict(os.environ, REX_WORKSPACE_STATE_DIR=str(state)):
            self.assertEqual(self.cli("stop", "--module", str(HERE)).returncode, 0)
            self.assertFalse(state.exists())
            state.mkdir()
            state.chmod(0o755)
            result = self.cli("stop", "--module", str(HERE))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o755)

    def test_start_preserves_private_singleton_lifecycle(self):
        # A tiny host-process fixture stands in for Rex's Lua process lifecycle,
        # but launches the real worker and completes the real shutdown handshake.
        executable = self.base / "rex-host"
        executable.write_text("#!%s\n" % sys.executable +
            "import json,subprocess,sys\n" +
            "p=subprocess.Popen([sys.executable,%r,'watch','--module',%r],stdin=subprocess.PIPE,stdout=subprocess.PIPE)\n" % (str(HERE / "worker.py"), str(HERE)) +
            "for line in p.stdout:\n" +
            " event=json.loads(line)\n" +
            " if event.get('type')=='shutdown':\n" +
            "  p.stdin.write(b'{\\\"type\\\":\\\"stop\\\"}\\n'); p.stdin.flush()\n" +
            "p.wait()\n")
        executable.chmod(0o700)
        self.addCleanup(lambda: self.cli("stop", "--module", str(HERE)))
        result = self.cli("start", "--module", str(HERE), "--rex", str(executable))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE((worker.state_directory(HERE) / "watcher.log").stat().st_mode), 0o600)
        self.assertEqual(self.cli("start", "--module", str(HERE), "--rex", "/definitely/missing").returncode, 0)
        self.assertEqual(self.cli("stop", "--module", str(HERE)).returncode, 0)

    def test_managed_panes_sanitize_and_persist_privately(self):
        state = worker.state_directory(HERE)
        self.assertEqual(worker.read_managed_panes(state), [])
        entries = [
            {"session": "s2", "anchor": "a2", "pid": 200, "panel": "p2", "widthOverride": 24, "extra": "ignored"},
            {"session": "s1", "anchor": "a1", "pid": 100, "panel": "p1", "detail": "d1", "customLabel": True, "windowLabel": "Pinned"},
            {"session": "s1", "anchor": "a1", "pid": 101, "panel": "p1-new", "terminal": "t1"},
            {"session": "s3", "anchor": "a3"},  # No managed state fields -> dropped
            {"session": "", "anchor": "bad", "panel": "p-bad"},
            "not-a-dict",
        ]
        written = worker.write_managed_panes(state, entries)
        self.assertEqual(written, [
            {"session": "s1", "anchor": "a1", "pid": 101, "panel": "p1-new", "terminal": "t1"},
            {"session": "s2", "anchor": "a2", "pid": 200, "panel": "p2", "widthOverride": 24},
        ])
        path = state / worker.MANAGED_PANES_NAME
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(worker.read_managed_panes(state), written)

    def test_watcher_persists_managed_panes_across_restart_and_shutdown(self):
        daemon = Daemon(self)
        self.assertEqual(daemon.ready["managed"], [])
        daemon.next("source")
        saved_entry = {"session": "session-1", "anchor": "anchor-1", "pid": 123, "panel": "panel-1", "widthOverride": 25}
        daemon.send({"type": "managed", "entries": [saved_entry]})
        stop = subprocess.Popen([sys.executable, str(HERE / "worker.py"), "stop", "--module", str(HERE)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: stop.communicate(timeout=8))
        daemon.next("shutdown")
        # Managed ledger updates remain accepted during shutdown (e.g. if block.close fails on disconnect).
        final_entry = dict(saved_entry, panel="panel-unclosed")
        daemon.send({"type": "managed", "entries": [final_entry]})
        daemon.send({"type": "stop"})
        stdout, stderr = stop.communicate(timeout=8)
        self.assertEqual(stop.returncode, 0, stderr)
        self.assertEqual(daemon.process.wait(timeout=5), 0)

        restarted = Daemon(self)
        self.assertEqual(restarted.ready["managed"], [final_entry])
        restarted.send({"type": "stop"})
        self.assertEqual(restarted.process.wait(timeout=5), 0)


class PullRequestWorkerTests(Fixture):
    def _sample_detail(self):
        summary = {
            "number": 42,
            "title": "Add PR sidebar",
            "state": "open",
            "url": "https://github.com/octo/rex-sidebar/pull/42",
            "headRefName": "topic",
            "baseRefName": "main",
            "headRefOid": "a1b2c3d",
            "author": "henry",
            "additions": 10,
            "deletions": 2,
            "changedFiles": 1,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "CHANGES_REQUESTED",
            "checks": {"state": "failing", "total": 1, "passed": 0, "failed": 1, "pending": 0, "skipped": 0},
            "comments": {"total": 1, "threadsTotal": 1, "unresolved": 1, "resolved": 0},
            "updatedAt": "2026-12-18T02:30:00Z",
        }
        detail = dict(summary, loading=False, fetchedAt="02:30:00", error="", body="Details", labels=[],
                      reviewers=[], checkItems=[{
                          "id": "check-0", "name": "ci", "workflow": "CI", "state": "fail",
                          "statusText": "Failure", "description": "", "url": "https://github.com/octo/rex-sidebar/actions/runs/1",
                      }], threads=[{
                          "id": "T1", "path": "tracked", "line": 1, "startLine": None,
                          "isResolved": False, "isOutdated": False, "diffHunk": "",
                          "url": "https://github.com/octo/rex-sidebar/pull/42#discussion_r1",
                          "comments": [{"id": "C1", "author": "alice", "time": "2026-12-18T02:00:00Z",
                                        "body": "Fix typo", "url": "https://github.com/octo/rex-sidebar/pull/42#discussion_r1"}],
                      }], conversation=[])
        return summary, detail

    def test_pr_json_publish_allowed(self):
        self.assertIn("pr.json", worker.PUBLISH_NAMES)
        worker.atomic_json(self.root, "pr.json", {"v": 1, "pr": {"number": 42}})
        self.assertEqual(worker.read_json(self.root / "pr.json")["pr"]["number"], 42)

    def test_pr_actions_open_close_refresh_url_and_draft(self):
        self.repository()
        summary, detail = self._sample_detail()
        slot = self.observe()
        self.pump(lambda: slot.pr_future is None)
        # Seed observer cache directly to verify zero-latency open-pr and action routing
        with slot.project._pr._lock:
            slot.project._pr._cache["topic"] = {"summary": summary, "detail": detail}

        with mock.patch.object(slot.project, "poll_pull_request", return_value=detail) as poll_mock:
            # Invalid token rejected
            with self.assertRaises(ValueError):
                self.watcher.command({"type": "project", "root": str(self.root),
                                      "request": {"type": "open-pr", "prToken": 0}})

            start = len(self.events)
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "open-pr", "prToken": 7}})
            first = next(e["event"] for e in self.events[start:] if e["type"] == "response")
            self.assertEqual(first["type"], "pr")
            self.assertEqual(first["prToken"], 7)
            self.assertEqual(first["pr"]["number"], 42)
            self.pump(lambda: slot.pr_future is None)
            self.assertTrue(poll_mock.called)

            # refresh-pr forces fetch and emits updated pr event while open
            start = len(self.events)
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "refresh-pr"}})
            self.pump(lambda: any(e["type"] == "response" and e["event"].get("type") == "pr"
                                  for e in self.events[start:]))

            # close-pr clears token
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "close-pr", "prToken": 7}})
            self.assertIsNone(slot.pr_token)

        # draft-pr emits draft-input
        event = self.action({"type": "draft-pr", "intent": "address-thread", "id": "T1"})
        self.assertEqual(event["type"], "draft-input")
        self.assertIn("PR #42", event["text"])
        self.assertIn("tracked:1", event["text"])
        self.assertIn("Review PR prompt", event["notice"])

        # open-pr-url invokes system opener with validated https URL
        with mock.patch.object(worker.subprocess, "Popen") as popen_mock:
            event = self.action({"type": "open-pr-url", "target": "check", "id": "check-0"})
            self.assertEqual(event["type"], "notice")
            self.assertFalse(event.get("error", False))
            popen_mock.assert_called_once()
            self.assertEqual(popen_mock.call_args[0][0][1], "https://github.com/octo/rex-sidebar/actions/runs/1")

    def test_multi_repo_select_pr_non_git_workspace_and_wake_triggers(self):
        # Non-git workspace with two cached PRs
        summary_a, detail_a = self._sample_detail()
        summary_a = dict(summary_a, key="org/alpha#42", repo="alpha", repoFullName="org/alpha", checkoutRoot="/ws/alpha")
        detail_a = dict(detail_a, key="org/alpha#42", repo="alpha", repoFullName="org/alpha", checkoutRoot="/ws/alpha")
        summary_b = dict(summary_a, key="org/beta#88", repo="beta", repoFullName="org/beta", checkoutRoot="/ws/beta",
                         number=88, title="Beta PR", url="https://github.com/org/beta/pull/88")
        detail_b = dict(detail_a, key="org/beta#88", repo="beta", repoFullName="org/beta", checkoutRoot="/ws/beta",
                        number=88, title="Beta PR", url="https://github.com/org/beta/pull/88")

        slot = self.observe()
        self.pump(lambda: slot.pr_future is None)
        self.assertFalse(slot.snapshot["git"])

        with slot.project._pr._lock:
            slot.project._pr._by_key = {
                "org/alpha#42": {"summary": summary_a, "detail": detail_a},
                "org/beta#88": {"summary": summary_b, "detail": detail_b},
            }
            slot.project._pr._ordered_keys = ["org/alpha#42", "org/beta#88"]

        with mock.patch.object(slot.project, "has_pr_targets", return_value=True), \
             mock.patch.object(slot.project, "poll_pull_request", return_value=detail_b):
            # open-pr works in non-git workspace and accepts optional id
            start = len(self.events)
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "open-pr", "prToken": 3, "id": "org/beta#88"}})
            first = next(e["event"] for e in self.events[start:] if e["type"] == "response")
            self.assertEqual(first["type"], "pr")
            self.assertEqual(first["activeKey"], "org/beta#88")
            self.assertEqual([p["key"] for p in first["prs"]], ["org/alpha#42", "org/beta#88"])
            self.pump(lambda: slot.pr_future is None)

            # select-pr switches activeKey immediately
            start = len(self.events)
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "select-pr", "id": "org/alpha#42"}})
            switched = next(e["event"] for e in self.events[start:] if e["type"] == "response")
            self.assertEqual(switched["type"], "pr")
            self.assertEqual(switched["activeKey"], "org/alpha#42")
            self.assertEqual(switched["pr"]["number"], 42)
            self.pump(lambda: slot.pr_future is None)

        # draft-pr uses slot.pr_key even when git is False
        event = self.action({"type": "draft-pr", "intent": "fix-checks", "prKey": "org/beta#88"})
        self.assertEqual(event["type"], "draft-input")
        self.assertIn("org/beta PR #88", event["text"])
        self.assertIn("(local checkout: /ws/beta)", event["text"])

        # file_events on refs/remotes does NOT blindly schedule PR wake
        slot.pr_wake_due_at = None
        remotes_path = Path(slot.project.cwd) / ".git" / "refs" / "remotes"
        slot.watch_paths.add(remotes_path)
        with mock.patch.object(self.watcher.events, "drain", return_value={remotes_path}), \
             mock.patch.object(self.watcher, "sync_events"):
            self.watcher.file_events()
        self.assertIsNone(slot.pr_wake_due_at)

    def test_no_hook_prs_means_zero_polling_on_startup_edits_commits_and_idle(self):
        self.repository()
        self.watcher.scan()
        self.watcher.command({"type": "observe", "root": str(self.root)})
        slot = self.watcher.roots[str(self.root)]["project"]
        srv_patch = mock.patch.object(slot.project, "_servers", return_value=([], []))
        srv_patch.start()
        self.addCleanup(srv_patch.stop)

        with mock.patch.object(slot.project, "poll_pull_request") as poll_mock:
            # 1. Initial refresh completes with 0 PR polls and no timer
            self.pump(lambda: bool(slot.snapshot) and slot.future is None)
            self.assertEqual(poll_mock.call_count, 0)
            self.assertIsNone(slot.pr_next_poll_at)
            self.assertIsNone(slot.pr_wake_due_at)

            # 2. File edit + commit + file_events -> still 0 PR polls
            (self.repo / "tracked").write_text("edited line\n", encoding="utf-8")
            self.git("add", "tracked")
            self.git("commit", "-m", "edit")
            with mock.patch.object(self.watcher.events, "drain", return_value={self.repo / ".git" / "HEAD"}), \
                 mock.patch.object(self.watcher, "sync_events"):
                self.watcher.file_events()
            slot.refresh_soon(0)
            self.pump(lambda: slot.future is None and slot.pr_future is None)
            self.assertEqual(poll_mock.call_count, 0)
            self.assertIsNone(slot.pr_next_poll_at)

            # 3. Advance time +1000s and tick repeatedly -> still 0 PR polls
            fake_now = time.monotonic() + 1000.0
            with mock.patch.object(worker.time, "monotonic", return_value=fake_now):
                for _ in range(5):
                    self.watcher.project_tick()
            self.pump(lambda: slot.future is None and slot.pr_future is None)
            self.assertEqual(poll_mock.call_count, 0)
            self.assertIsNone(slot.pr_next_poll_at)

    def test_hook_burst_throttling_coalesces_into_single_poll(self):
        self.repository()
        _, detail = self._sample_detail()
        slot = self.observe()
        self.pump(lambda: bool(slot.snapshot) and slot.future is None)

        hook_file = slot.project._hook_pr_state_path()
        self.assertIsNotNone(hook_file)
        hook_file.parent.mkdir(parents=True, exist_ok=True)
        slot.watch_paths.add(hook_file)

        base_t = 5000.0
        with mock.patch.object(slot.project, "poll_pull_request", return_value=detail) as poll_mock:
            # 4 rapid hook wake events within 0.5s
            for idx in range(4):
                t = base_t + idx * 0.15
                hook_file.write_text(json.dumps({
                    "v": 1,
                    "sessionId": "sess-burst",
                    "trackedPrs": ["https://github.com/octo/rex-sidebar/pull/42"],
                    "prWakeAt": 100.0 + idx,
                }))
                with mock.patch.object(worker.time, "monotonic", return_value=t), \
                     mock.patch.object(self.watcher.events, "drain", return_value={hook_file}), \
                     mock.patch.object(self.watcher, "sync_events"):
                    self.watcher.file_events()
                    self.watcher.project_tick()

            # Before PR_HOOK_DEBOUNCE elapses after last event, 0 polls launched
            self.assertEqual(poll_mock.call_count, 0)
            self.assertIsNotNone(slot.pr_wake_due_at)

            # After PR_HOOK_DEBOUNCE elapses, exactly 1 poll fires
            with mock.patch.object(worker.time, "monotonic", return_value=base_t + 0.45 + worker.PR_HOOK_DEBOUNCE + 0.1):
                self.watcher.project_tick()
            self.pump(lambda: slot.pr_future is None)
            self.assertEqual(poll_mock.call_count, 1)

    def test_git_push_no_pr_stops_polling_and_active_timer_teardown(self):
        self.repository()
        slot = self.observe()
        self.pump(lambda: bool(slot.snapshot) and slot.future is None)

        hook_file = slot.project._hook_pr_state_path()
        hook_file.parent.mkdir(parents=True, exist_ok=True)
        slot.watch_paths.add(hook_file)

        # 1. git_push hook with no open PR -> probes once, pr_next_poll_at becomes None
        hook_file.write_text(json.dumps({
            "v": 1,
            "sessionId": "sess-teardown",
            "trackedRepos": [str(self.repo)],
            "prRepoModes": {str(self.repo): "git_push"},
            "prWakeAt": 200.0,
        }))
        base_t = 6000.0
        with mock.patch.object(slot.project, "poll_pull_request", return_value=None) as poll_mock:
            with mock.patch.object(worker.time, "monotonic", return_value=base_t), \
                 mock.patch.object(self.watcher.events, "drain", return_value={hook_file}), \
                 mock.patch.object(self.watcher, "sync_events"):
                self.watcher.file_events()
            with mock.patch.object(worker.time, "monotonic", return_value=base_t + worker.PR_HOOK_DEBOUNCE + 0.1):
                self.watcher.project_tick()
            self.pump(lambda: slot.pr_future is None)
            self.assertEqual(poll_mock.call_count, 1)
            self.assertIsNone(slot.pr_next_poll_at)

            # Advancing +1000s causes 0 further polls
            with mock.patch.object(worker.time, "monotonic", return_value=base_t + 1000.0):
                self.watcher.project_tick()
            self.assertEqual(poll_mock.call_count, 1)

        # 2. Bind two open PRs, open detail overlay (pr_token=5), verify timer is active
        summary_a, detail_a = self._sample_detail()
        summary_a = dict(summary_a, key="org/alpha#42", state="open")
        detail_a = dict(detail_a, key="org/alpha#42", state="open")
        summary_b = dict(summary_a, key="org/beta#88", number=88, state="open",
                         url="https://github.com/org/beta/pull/88")
        detail_b = dict(detail_a, key="org/beta#88", number=88, state="open",
                        url="https://github.com/org/beta/pull/88")

        with slot.project._pr._lock:
            slot.project._pr._by_key = {
                "org/alpha#42": {"summary": summary_a, "detail": detail_a},
                "org/beta#88": {"summary": summary_b, "detail": detail_b},
            }
            slot.project._pr._ordered_keys = ["org/alpha#42", "org/beta#88"]

        with mock.patch.object(slot.project, "poll_pull_request", return_value=detail_a):
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "open-pr", "prToken": 5, "id": "org/alpha#42"}})
            self.pump(lambda: slot.pr_future is None)
        self.assertEqual(slot.pr_token, 5)
        self.assertIsNotNone(slot.pr_next_poll_at)

        # 3. Both PRs merge -> after poll completes, pr_next_poll_at is actively removed (None) EVEN WITH pr_token open!
        def mark_all_merged(*args, **kwargs):
            with slot.project._pr._lock:
                for entry in slot.project._pr._by_key.values():
                    entry["summary"]["state"] = "merged"
                    entry["detail"]["state"] = "merged"
            return dict(detail_a, state="merged")

        with mock.patch.object(slot.project, "poll_pull_request", side_effect=mark_all_merged):
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "refresh-pr"}})
            self.pump(lambda: slot.pr_future is None)
        self.assertEqual(slot.pr_token, 5)
        self.assertIsNone(slot.pr_next_poll_at)

        # 4. Re-open one PR -> timer becomes active; suspend actively tears down all PR timers
        with slot.project._pr._lock:
            slot.project._pr._by_key["org/beta#88"]["summary"]["state"] = "open"
            slot.project._pr._by_key["org/beta#88"]["detail"]["state"] = "open"
        with mock.patch.object(slot.project, "poll_pull_request", return_value=detail_b):
            self.watcher.command({"type": "project", "root": str(self.root),
                                  "request": {"type": "refresh-pr"}})
            self.pump(lambda: slot.pr_future is None)
        self.assertIsNotNone(slot.pr_next_poll_at)

        self.watcher.command({"type": "suspend", "root": str(self.root)})
        self.assertFalse(slot.visible)
        self.assertIsNone(slot.pr_next_poll_at)
        self.assertIsNone(slot.pr_wake_due_at)
        self.assertFalse(slot.pr_pending_wake)

    def test_async_stdout_queues_past_pipe_capacity_without_blocking(self):
        r_fd, w_fd = os.pipe()
        self.addCleanup(os.close, r_fd)
        self.addCleanup(os.close, w_fd)
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)

        watcher = worker.Watcher(HERE)
        self.addCleanup(watcher.close)
        watcher.stdout_fd = w_fd

        # Emit >256 KiB without reading from r_fd to exceed macOS 64 KiB pipe buffer.
        payloads = [{"type": "pr", "index": idx, "body": "x" * 16384} for idx in range(20)]
        for event in payloads:
            watcher.emit(event)

        self.assertGreater(len(watcher.stdout_buffer), 0)
        self.assertTrue(watcher.stdout_registered)
        self.assertFalse(watcher.stopping)

        received = bytearray()
        deadline = time.monotonic() + 5
        while watcher.stdout_buffer or time.monotonic() < deadline:
            try:
                chunk = os.read(r_fd, 65536)
                if chunk:
                    received.extend(chunk)
            except BlockingIOError:
                pass
            watcher._flush_stdout()
            if not watcher.stdout_buffer:
                # Drain any remaining bytes already written to the kernel pipe.
                while True:
                    try:
                        chunk = os.read(r_fd, 65536)
                        if not chunk:
                            break
                        received.extend(chunk)
                    except BlockingIOError:
                        break
                break

        self.assertEqual(len(watcher.stdout_buffer), 0)
        self.assertFalse(watcher.stdout_registered)
        decoded = [json.loads(line) for line in received.decode("utf-8").splitlines() if line]
        self.assertEqual(decoded, payloads)

    def test_target_request_resolves_project_terminal_block_from_workspace_layout(self):
        self.watcher.scan()
        source = self.source[1]
        private_write(self.root / "workspace.json", {
            "v": 2,
            "controller": "lua",
            "ompPid": source["pid"],
            "session": source["session"],
            "anchor": source["anchor"],
            "sessionId": source["sessionId"],
            "panel": "block:panel-1",
            "terminal": "block:term-1",
        })
        start = len(self.events)
        self.watcher.target_request({
            "type": "request",
            "view": "panel",
            "session": source["session"],
            "anchor": "block:term-1",
            "request": {"type": "toggle"},
        }, None)
        self.assertTrue(any(
            event.get("type") == "request"
            and event.get("root") == str(self.root)
            and event.get("request") == {"type": "toggle"}
            for event in self.events[start:]
        ))

    def test_focus_command_priority_queue_and_dead_root_view_closure(self):
        slot = self.observe()
        # Focus false -> true immediately triggers refresh_soon(0) and marks event_woken.
        self.watcher.command({"type": "focus", "root": str(self.root), "active": False})
        self.assertFalse(slot.active)
        slot.refresh_at = time.monotonic() + 100
        self.watcher.command({"type": "focus", "root": str(self.root), "active": True})
        self.assertTrue(slot.active)
        self.assertTrue(slot.event_woken)
        self.assertLessEqual(slot.refresh_at, time.monotonic() + 0.1)

        # Interactive actions jump ahead of queued background refresh/task-tail.
        slot.pending.clear()
        slot.enqueue("refresh")
        slot.enqueue("diff")
        self.assertEqual([item[0] for item in slot.pending], ["diff", "refresh"])

        # Dead source root has its view.json marked closed=True so orphaned TUI panels exit.
        dead_root = self.scan / f"rsv-{os.getuid()}-99999999-{worker.digest('dead-anchor')[:10]}"
        dead_root.mkdir(mode=0o700)
        private_write(dead_root / "view.json", {"v": 1, "closed": False, "project": {}})
        with mock.patch.object(worker, "alive", side_effect=lambda pid: pid != 99999999):
            self.watcher.scan()
        self.assertTrue(worker.read_json(dead_root / "view.json")["closed"])

    def test_fs_mutating_post_tool_hooks_wake_state_files(self):
        import agy_tasks
        import agent_hooks

        agy_state = {"v": 1, "conversationId": "11111111-1111-4111-8111-111111111111", "tasks": {}}
        changed = agy_tasks.apply_event(agy_state, "PostToolUse", {
            "conversationId": "11111111-1111-4111-8111-111111111111",
            "artifactDirectoryPath": str(self.base),
            "cwd": str(self.repo),
            "toolCall": {"id": "e1", "name": "edit_file", "args": {"Path": str(self.repo / "a.py")}},
        }, now=500.0)
        self.assertTrue(changed)
        self.assertEqual(agy_state.get("fsWakeAt"), 500.0)

        hook_state = {"v": 1, "provider": "claude", "sessionId": "s1", "cwd": str(self.repo), "tasks": {}}
        self.assertTrue(agent_hooks.apply_event(hook_state, "claude", "PostToolUse", {
            "session_id": "s1", "tool_name": "Edit", "tool_use_id": "ed1",
            "tool_input": {"file_path": str(self.repo / "a.py")},
        }, now=510.0))
        self.assertEqual(hook_state.get("fsWakeAt"), 510.0)

    def test_prefs_and_inspect_cli_helpers(self):
        import io as pyio
        from contextlib import redirect_stdout

        state_dir = self.watcher.state
        buf = pyio.StringIO()
        with redirect_stdout(buf):
            code = worker.main(["prefs", "--module", str(HERE), "--state-dir", str(state_dir)])
        self.assertEqual(code, 0)
        initial = json.loads(buf.getvalue())
        self.assertEqual(initial["preferences"]["editor"], "auto")
        self.assertEqual(initial["agents"], list(worker.AGENTS))
        self.assertEqual(initial["entries"], list(worker.ENTRIES))
        self.assertIsInstance(initial["editors"], list)

        # Batch-set autoShow (including empty list) and entries via prefs --set
        for payload, expected_key, expected_val in (
            ({"type": "set-editor", "id": "cursor"}, "editor", "cursor"),
            ({"type": "set-auto", "ids": ["agy", "claude"]}, "autoShow", ["claude", "agy"]),
            ({"type": "set-auto", "ids": []}, "autoShow", []),
            ({"type": "set-entries", "ids": ["pr", "editor"]}, "entries", ["editor", "pr"]),
        ):
            out = pyio.StringIO()
            fake_stdin = mock.Mock()
            fake_stdin.buffer = pyio.BytesIO(json.dumps(payload).encode("utf-8"))
            with mock.patch.object(worker.sys, "stdin", fake_stdin), redirect_stdout(out):
                rc = worker.main(["prefs", "--module", str(HERE), "--state-dir", str(state_dir), "--set"])
            self.assertEqual(rc, 0)
            updated = json.loads(out.getvalue())["preferences"]
            self.assertEqual(updated[expected_key], expected_val)

        # inspect returns found=false for unmatched pane
        out_missing = pyio.StringIO()
        with redirect_stdout(out_missing):
            rc = worker.main([
                "inspect", "--module", str(HERE), "--state-dir", str(state_dir),
                "--scan-dir", str(self.scan), "--session", "other", "--anchor", "block:none",
            ])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(out_missing.getvalue())["found"])

        # inspect resolves active workspace via anchor OR managed panel block
        source = self.source[1]
        private_write(self.root / "workspace.json", {
            "v": 2, "controller": "lua", "ompPid": source["pid"],
            "session": source["session"], "anchor": source["anchor"],
            "sessionId": source["sessionId"], "panel": "block:panel-9",
            "hidden": False, "widthOverride": 28,
        })
        private_write(self.root / "view.json", {
            "v": 1,
            "project": {
                "cwd": str(self.repo), "branch": "feat/ui", "git": True,
                "changes": {"files": 2, "staged": 1},
                "editor": {"id": "cursor", "label": "Cursor", "available": True},
                "editors": [{"id": "cursor", "label": "Cursor", "category": "editor", "available": True}],
                "scripts": [{"id": "dev", "label": "Dev", "command": "npm run dev", "interactive": True}],
            },
            "scriptPanes": [],
        })
        out_found = pyio.StringIO()
        with redirect_stdout(out_found):
            rc = worker.main([
                "inspect", "--module", str(HERE), "--state-dir", str(state_dir),
                "--scan-dir", str(self.scan), "--session", source["session"], "--anchor", "block:panel-9",
            ])
        self.assertEqual(rc, 0)
        inspected = json.loads(out_found.getvalue())
        self.assertTrue(inspected["found"])
        self.assertTrue(inspected["panelOpen"])
        self.assertEqual(inspected["width"], 28)
        self.assertEqual(inspected["staged"], 1)
        self.assertEqual(inspected["scripts"][0]["id"], "dev")

    def test_background_script_detail_exposes_stop_and_restart(self):
        slot = self.observe()
        slot.project.set_scripts([
            {"name": "Sleep", "command": "python3 -c 'import time; print(\"ready\", flush=True); time.sleep(30)'", "cwd": "."},
        ], 0)
        slot.snapshot = slot.project.refresh("auto")
        script_id = slot.snapshot["scripts"][0]["id"]
        slot.project.run_script(script_id)
        try:
            run = slot.project.open_task(script_id)
            snap = slot.project.task_snapshot(run)
            self.assertEqual(snap["kind"], "script")
            self.assertTrue(snap["stoppable"])
            self.assertTrue(snap["restartable"])
            self.assertEqual(snap["state"], "running")

            # Restart replaces the running PID with a fresh running process.
            old_pid = snap["pid"]
            restarted = slot.project.restart_script_task(script_id)
            snap2 = slot.project.task_snapshot(restarted)
            self.assertNotEqual(snap2["pid"], old_pid)
            self.assertEqual(snap2["state"], "running")

            # Stop terminates the script cleanly, and open_task still opens its detail view after exit.
            msg = slot.project.stop_task(script_id, force=False)
            self.assertIn("已发送停止信号", msg)
            restarted["child"].wait(timeout=3)
            after_stop = slot.project.task_snapshot(slot.project.open_task(script_id))
            self.assertFalse(after_stop["stoppable"])
            self.assertTrue(after_stop["restartable"])
            self.assertNotEqual(after_stop["state"], "running")
        finally:
            try:
                slot.project.stop_script_task(script_id, force=True)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
