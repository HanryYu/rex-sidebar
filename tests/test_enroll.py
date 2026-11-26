"""Raw-pane enrollment never launches, replaces or guesses an agent process."""

import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "workspace"
sys.path.insert(0, str(MODULE))
import enroll
import worker

SESSION = "session:11111111-1111-4111-8111-111111111111"
ANCHOR = "block:22222222-2222-4222-8222-222222222222"
WINDOW = "window:33333333-3333-4333-8333-333333333333"


class Enrollment(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.scan = self.directory / "sources"
        self.state = self.directory / "state"
        self.scan.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        self.binary = self.directory / "codex"
        self.binary.write_text("not executed")
        self.binary.chmod(0o700)
        self.owner = {"pid": os.getpid(), "user_id": os.getuid(), "path": str(self.binary),
                      "cwd": str(self.directory), "name": "codex"}
        self.info = {"session_id": SESSION, "block": {"block_id": ANCHOR, "window_id": WINDOW,
                     "creator_name": "com.superlogical.terminal", "placement": "placed"}}
        self.environment = {"PATH": str(self.directory) + ":relative:/usr/bin", "XDG_CONFIG_HOME": str(self.directory / "config")}

    def process(self, owner=None):
        return {"last_exit": None, "foreground": self.owner if owner is None else owner,
                "child": {"pid": 123, "path": "/bin/zsh"}, "ancestors": [{"pid": 456, "path": "/bin/sh"}]}

    def inspect(self, process=None, info=None):
        return mock.patch.object(enroll, "rex_call", side_effect=[
            self.info if info is None else info, self.process() if process is None else process])

    def register(self, **kwargs):
        return enroll.enroll(MODULE, "/usr/bin/rex", self.state, self.scan, SESSION, ANCHOR, self.environment, **kwargs)

    def test_native_providers_publish_private_exact_pid_generic_sources(self):
        for name, provider in (("codex", "codex"), ("agy", "agy"), ("omp", "omp-cli")):
            with self.subTest(name=name):
                binary = self.directory / name
                binary.write_text("not executed")
                binary.chmod(0o700)
                owner = dict(self.owner, path=str(binary))
                with self.inspect(self.process(owner)):
                    window, actual, detected = enroll.foreground("rex", SESSION, ANCHOR, self.environment)
                self.assertEqual((window, detected, actual["pid"]), (WINDOW, provider, os.getpid()))
                scan = self.directory / (name + "-sources")
                scan.mkdir(mode=0o700)
                root = enroll.publish(scan, SESSION, ANCHOR, actual, detected, self.environment)
                source = worker.read_json(root / "root.json")
                self.assertEqual(root.name, f"rsv-{os.getuid()}-{os.getpid()}-{hashlib.sha256(ANCHOR.encode()).hexdigest()[:10]}")
                self.assertEqual(source["pid"], os.getpid())
                self.assertEqual((source["session"], source["anchor"]), (SESSION, ANCHOR))
                self.assertEqual(source["provider"], provider)
                self.assertEqual(source["agents"], [])
                self.assertNotIn("capabilities", source)
                self.assertEqual(source["main"]["cwd"], str(self.directory))
                self.assertEqual(source["commandPath"], str(self.directory) + ":/usr/bin")
                self.assertEqual(source["configHome"], self.environment["XDG_CONFIG_HOME"])
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((root / "root.json").stat().st_mode), 0o600)
                worker.validate_source(root)

    def test_shell_random_pid_and_foreign_owner_are_rejected(self):
        for change in ({"path": "/bin/sh", "name": "codex", "argv0": "codex"},
                       {"pid": 0}, {"pid": True}, {"user_id": os.getuid() + 1},
                       {"path": "codex"}, {"path": "/missing/codex"}):
            with self.subTest(change=change), self.inspect(self.process(dict(self.owner, **change))):
                with self.assertRaises(ValueError):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        with self.inspect({"last_exit": None, "child": self.owner, "ancestors": [self.owner]}):
            with self.assertRaisesRegex(ValueError, "no running foreground"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)
        self.assertEqual(list(self.scan.iterdir()), [])

    def test_wrong_session_anchor_and_window_cannot_enroll(self):
        for change in ("session", "anchor", "window", "placement"):
            info = copy.deepcopy(self.info)
            if change == "session":
                info["session_id"] = "another-session"
            else:
                key = {"anchor": "block_id", "window": "window_id", "placement": "placement"}[change]
                info["block"][key] = "another-value"
            with self.subTest(change=change), self.inspect(info=info):
                with self.assertRaisesRegex(ValueError, "ownership changed"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_legacy_agy_requires_exact_account_script_and_python(self):
        python = Path(sys.executable).resolve()
        for path in (Path.home() / ".local/bin/agy", Path.home() / ".gemini/antigravity-cli/omp-theme.py"):
            with self.subTest(path=path), self.inspect(self.process(dict(self.owner, path=str(python), script=str(path)))):
                self.assertEqual(enroll.foreground("rex", SESSION, ANCHOR, self.environment)[2], "agy")
        for binary, script in (("/bin/sh", str(Path.home() / ".local/bin/agy")),
                               (str(python), str(self.directory / "omp-theme.py")),
                               (str(python), "/Users/another/.local/bin/agy"),
                               (str(python), "~/.local/bin/agy")):
            with self.subTest(binary=binary, script=script), self.inspect(self.process(dict(self.owner, path=binary, script=script))):
                with self.assertRaisesRegex(ValueError, "not a recognized"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_interpreted_cli_uses_executed_script_not_process_label(self):
        node = self.directory / "bun"
        node.write_text("not executed")
        node.chmod(0o700)
        for script, provider in (("/native/bin/codex.js", "codex"),
                                 ("/native/packages/coding-agent/src/cli.ts", "omp-cli")):
            with self.inspect(self.process(dict(self.owner, path=str(node), script=script))):
                self.assertEqual(enroll.foreground("rex", SESSION, ANCHOR, self.environment)[2], provider)
        with self.inspect(self.process(dict(self.owner, path=str(node), argv0="codex"))):
            with self.assertRaisesRegex(ValueError, "not a recognized"):
                enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_missing_cwd_is_not_replaced_with_an_unrelated_directory(self):
        for cwd in (None, "relative", "/missing/project", str(self.binary)):
            with self.subTest(cwd=cwd), self.inspect(self.process(dict(self.owner, cwd=cwd))):
                with self.assertRaisesRegex(ValueError, "cwd is unavailable"):
                    enroll.foreground("rex", SESSION, ANCHOR, self.environment)

    def test_native_or_in_progress_root_is_never_overwritten(self):
        root = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "codex", self.environment)
        content = (root / "root.json").read_bytes()
        self.assertIsNone(enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "agy", self.environment))
        self.assertEqual((root / "root.json").read_bytes(), content)
        second_scan = self.directory / "second-sources"
        second_scan.mkdir(mode=0o700)
        (second_scan / root.name).mkdir(mode=0o700)
        self.assertIsNone(enroll.publish(second_scan, SESSION, ANCHOR, self.owner, "agy", self.environment))
        third_scan = self.directory / "third-sources"
        third_scan.mkdir(mode=0o700)
        external = self.directory / "native-tmp"
        external.mkdir(mode=0o700)
        (external / root.name).mkdir(mode=0o700)
        with mock.patch.object(enroll, "LEGACY_SOURCE_PARENT", external):
            self.assertIsNone(enroll.publish(third_scan, SESSION, ANCHOR, self.owner, "omp-cli", self.environment))
        self.assertEqual(list(third_scan.iterdir()), [])

    def test_registration_retries_only_discovery_and_never_execs_agent(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=[ValueError(enroll.NO_WORKSPACE), None]) as show, \
                mock.patch.object(enroll.time, "sleep"), mock.patch.object(enroll.os, "execve") as execute:
            self.register()
        self.assertEqual(show.call_count, 2)
        execute.assert_not_called()
        self.assertEqual(len(list(self.scan.glob("rsv-*/root.json"))), 1)

    def test_existing_source_routes_to_watcher_without_republication(self):
        root = enroll.publish(self.scan, SESSION, ANCHOR, self.owner, "codex", self.environment)
        content = (root / "root.json").read_bytes()
        with mock.patch.object(enroll, "foreground", return_value=(WINDOW, self.owner, "codex")), \
                mock.patch.object(enroll, "publish") as publish, mock.patch.object(enroll, "show") as show:
            self.register()
        publish.assert_not_called()
        show.assert_called_once()
        self.assertEqual((root / "root.json").read_bytes(), content)

    def test_multiple_sources_and_changing_foreground_do_not_publish(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "matching_sources", return_value=[Path("one"), Path("two")]), \
                mock.patch.object(enroll, "publish") as publish, mock.patch.object(enroll, "show") as show:
            with self.assertRaisesRegex(ValueError, "multiple workspace"):
                self.register()
        publish.assert_not_called()
        show.assert_not_called()
        with mock.patch.object(enroll, "foreground", side_effect=[identity, (WINDOW, dict(self.owner, pid=999), "codex")]), \
                mock.patch.object(enroll, "publish") as publish:
            with self.assertRaisesRegex(ValueError, "foreground owner changed"):
                self.register()
        publish.assert_not_called()

    def test_watcher_failure_preserves_detail_and_discovery_timeout_explains_retry(self):
        identity = (WINDOW, self.owner, "codex")
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=ValueError("unsafe control socket")) as show:
            with self.assertRaisesRegex(ValueError, "^unsafe control socket$"):
                self.register()
        show.assert_called_once()
        with mock.patch.object(enroll, "foreground", return_value=identity), \
                mock.patch.object(enroll, "show", side_effect=ValueError(enroll.NO_WORKSPACE)), \
                mock.patch.object(enroll.time, "monotonic", side_effect=[0, 7]):
            with self.assertRaisesRegex(ValueError, "pending watcher discovery; retry Show Sidebar"):
                self.register()

    def test_rex_inspection_has_exact_scope_and_no_inherited_client_selection(self):
        environment = dict(self.environment, REX_SESSION="foreign", REX_CLIENT="foreign")
        with mock.patch.object(enroll.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run:
            enroll.rex_call("rex", environment, "block", "inspect", "-s", SESSION, ANCHOR, "--json")
        self.assertEqual(run.call_args.args[0][-5:], ["inspect", "-s", SESSION, ANCHOR, "--json"])
        self.assertNotIn("REX_SESSION", run.call_args.kwargs["env"])
        self.assertNotIn("REX_CLIENT", run.call_args.kwargs["env"])
        self.assertNotIn("shell", run.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
